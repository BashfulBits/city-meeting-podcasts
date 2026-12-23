"""Fire-and-forget progress push (e.g. to a Cloudflare Worker or a GitHub dispatch endpoint).

emit() is a non-blocking deque append; one daemon thread batches events and POSTs gzip JSON with a
short timeout. A slow or dead endpoint can never stall the TPU worker: the buffer is bounded
(oldest events dropped) and every network error is counted, not raised.
"""

from __future__ import annotations

import collections
import gzip
import json
import threading
import time
import urllib.request


class Telemetry:
    def __init__(
        self,
        url: str | None,
        *,
        interval_s: float = 10.0,
        token: str | None = None,
        timeout_s: float = 3.0,
        max_buffer: int = 2000,
    ):
        self.url, self.interval, self.token, self.timeout = url, interval_s, token, timeout_s
        self.buf: collections.deque = collections.deque(maxlen=max_buffer)
        self.sent = self.failed = self.dropped = 0
        self.max_emit_us = 0.0
        self.post_s = 0.0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True, name="telemetry")
        if url:
            self._t.start()

    def emit(self, event: dict) -> None:
        t0 = time.perf_counter()
        if len(self.buf) == self.buf.maxlen:
            self.dropped += 1
        event["t"] = time.time()
        self.buf.append(event)
        self.max_emit_us = max(self.max_emit_us, (time.perf_counter() - t0) * 1e6)

    def _flush(self) -> None:
        batch = []
        while self.buf:
            batch.append(self.buf.popleft())
        if not batch or not self.url:
            return
        body = gzip.compress(json.dumps({"events": batch}).encode())
        req = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
                **({"authorization": f"Bearer {self.token}"} if self.token else {}),
            },
        )
        t0 = time.perf_counter()
        try:
            urllib.request.urlopen(req, timeout=self.timeout).read()
            self.sent += len(batch)
        except Exception:  # noqa: BLE001 - never raise into the worker
            self.failed += len(batch)
        self.post_s += time.perf_counter() - t0

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self._flush()

    def close(self) -> dict:
        self._stop.set()
        if self.url:
            self._flush()
        return {
            "sent": self.sent,
            "failed": self.failed,
            "dropped": self.dropped,
            "max_emit_us": round(self.max_emit_us, 1),
            "post_s": round(self.post_s, 2),
        }
