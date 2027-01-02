"""Download a Granicus HLS player stream through the Worker relay.

GitHub runners are refused ``archive-stream.granicus.com``; Cloudflare is not. The Worker joins
several segments per response, each prefixed with its length, so a cut-off response is never taken
for a whole one (review/74).
"""

from __future__ import annotations

import functools
import re
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import requests

from citypods.granicus_proxy import GranicusWorkerFallback
from citypods.http import (
    DEFAULT_TIMEOUT,
    GRANICUS_STREAM_HOST,
    StopRequested,
    make_session,
)
from citypods.security import SecurityError

# The shape the Worker accepts (``workers/granicus-media-proxy/src/stream.js``).
_STREAM_PATH_RE = re.compile(
    r"/OnDemand/_definst_/swagitVideo/(?P<tenant>[a-z0-9-]+)/"
    r"(?P<file>(?P=tenant)_(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.mp4)"
    r"/playlist\.m3u8"
)
# The Worker accepts 30, but its CPU time grows with each segment and the free plan allows 10 ms a
# request. Calls of 30 ran about 13 ms at the median and were cut off under sustained load.
_BATCH_SEGMENTS = 15
_MAX_SEGMENTS = 20_000  # about 35 hours of six-second segments
# A batch must fit the session's 64 MiB response cap. Some 640x480 streams exceed 2 MiB per
# segment, so bound the whole batch instead of assuming every segment is tiny, and halve the batch
# when a high-bitrate response still hits this cap.
_MAX_BATCH_BYTES = 60 * 1024 * 1024
_MAX_CHUNKLIST_BYTES = 2 * 1024 * 1024
_ATTEMPTS = 3
# A longer wait than this leaves the download for a later run.
_MAX_PACE_WAIT_S = 600


class StreamRelayError(RuntimeError):
    """The relay could not supply a whole copy of the stream."""


class StreamTooLargeError(StreamRelayError):
    """The stream is bigger than the media size cap."""


class _StreamBatchTooLargeError(StreamRelayError):
    """One segment batch exceeded the per-response byte cap and should be retried smaller."""


class _StreamCutoffError(StreamRelayError):
    """One segment batch was cut off mid-response and should be retried smaller."""


def relayable(stream_url: str) -> bool:
    """Whether the relay serves this stream; any other has to be read directly."""
    parts = urlsplit(stream_url)
    return (
        parts.hostname == GRANICUS_STREAM_HOST and _STREAM_PATH_RE.fullmatch(parts.path) is not None
    )


def _wait(seconds: float, stop: Callable[[], bool] | None) -> None:
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if stop is not None and stop():
            raise StopRequested("stopped while waiting on the stream relay")
        time.sleep(min(1.0, left))


def _get(
    session: requests.Session,
    url: str,
    headers: dict[str, str],
    stop: Callable[[], bool] | None,
    read: Callable[[requests.Response, Callable[[], bool] | None], bytes],
    *,
    label: str = "",
    halve_on_cutoff: bool = False,
) -> bytes:
    """GET and ``read`` one relay response, waiting out pacing and retrying a broken one."""
    suffix = f" ({label})" if label else ""
    failures = 0
    paced = 0
    while True:
        if stop is not None and stop():
            raise StopRequested("stopped during a stream relay download")
        try:
            with session.get(url, headers=headers, timeout=DEFAULT_TIMEOUT, stream=True) as resp:
                if resp.status_code == 429:
                    delay = int(resp.headers.get("retry-after") or 60)
                    delay = max(delay, 5)
                    paced += delay
                    if paced > _MAX_PACE_WAIT_S:
                        # Deferred, not failed: the request allowance is shared and busy.
                        raise StopRequested(f"stream relay paced for {paced}s")
                    _wait(delay, stop)
                    continue
                if resp.status_code != 200:
                    raise StreamRelayError(f"stream relay answered {resp.status_code}{suffix}")
                return read(resp, stop)
        except _StreamBatchTooLargeError:
            raise
        except _StreamCutoffError:
            if halve_on_cutoff:
                raise
            failures += 1
            if failures >= _ATTEMPTS:
                raise StreamRelayError(f"stream relay response was cut off{suffix}") from None
            _wait(2**failures, stop)
        except requests.exceptions.ChunkedEncodingError:
            if halve_on_cutoff:
                raise _StreamCutoffError(f"stream relay response was cut off{suffix}") from None
            failures += 1
            if failures >= _ATTEMPTS:
                raise StreamRelayError(f"ChunkedEncodingError{suffix}") from None
            _wait(2**failures, stop)
        except SecurityError as exc:
            raise _StreamBatchTooLargeError(f"stream relay sent too much{suffix}") from exc
        except (requests.RequestException, StreamRelayError) as exc:
            failures += 1
            if failures >= _ATTEMPTS:
                # A request error names the Worker's host, which stays out of the logs.
                if isinstance(exc, StreamRelayError):
                    reason = str(exc) if str(exc).endswith(suffix) else f"{exc}{suffix}"
                else:
                    reason = f"{type(exc).__name__}{suffix}"
                raise StreamRelayError(reason) from exc
            _wait(2**failures, stop)


def _playlist_segments(text: str) -> tuple[int, float]:
    """The segment count and total seconds of a finished chunklist with sequential names."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    names = [line for line in lines if not line.startswith("#")]
    seconds = [float(line[8:].split(",")[0]) for line in lines if line.startswith("#EXTINF:")]
    if (
        "#EXT-X-ENDLIST" not in lines
        or not 0 < len(names) <= _MAX_SEGMENTS
        or len(seconds) != len(names)
        or names != [f"media_{index}.ts" for index in range(len(names))]
    ):
        raise StreamRelayError("unexpected chunklist")
    return len(names), sum(seconds)


def _body(
    resp: requests.Response,
    stop: Callable[[], bool] | None,
    limit: int,
    *,
    too_large_exc: type[StreamRelayError] = StreamRelayError,
) -> bytearray:
    body = bytearray()
    for chunk in resp.iter_content(chunk_size=256 * 1024):
        if stop is not None and stop():
            raise StopRequested("stopped during a stream relay download")
        body += chunk
        if len(body) > limit:
            raise too_large_exc("stream relay sent too much")
    return body


def _chunklist_body(resp: requests.Response, stop: Callable[[], bool] | None) -> bytes:
    return bytes(_body(resp, stop, _MAX_CHUNKLIST_BYTES))


def _frames(resp: requests.Response, stop: Callable[[], bool] | None, count: int) -> bytes:
    """The bytes of exactly ``count`` length-prefixed segments."""
    body = _body(resp, stop, _MAX_BATCH_BYTES, too_large_exc=_StreamBatchTooLargeError)
    joined = bytearray()
    offset = 0
    for _ in range(count):
        length = int.from_bytes(body[offset : offset + 4], "big")
        segment = body[offset + 4 : offset + 4 + length]
        if not length or len(segment) != length:
            raise _StreamCutoffError("stream relay response was cut off")
        joined += segment
        offset += 4 + length
    if offset != len(body):
        raise StreamRelayError("stream relay sent extra bytes")
    return bytes(joined)


def download_stream(
    fallback: GranicusWorkerFallback,
    stream_url: str,
    dest: Path,
    *,
    max_bytes: int | None = None,
    stop: Callable[[], bool] | None = None,
) -> float:
    """Write every segment of ``stream_url`` to ``dest``; return the playlist's total seconds."""
    match = _STREAM_PATH_RE.fullmatch(urlsplit(stream_url).path)
    if match is None:
        raise StreamRelayError("not a relayable stream")
    base = f"{fallback.base_url}/v1/stream/{match['tenant']}/{match['file']}"
    headers = fallback.headers()
    with make_session(retries=False) as session:
        text = _get(session, f"{base}/chunklist", headers, stop, _chunklist_body, label="chunklist")
        count, seconds = _playlist_segments(text.decode("utf-8", errors="replace"))
        written = 0
        start = 0
        batch_size = _BATCH_SEGMENTS
        with dest.open("wb") as out:
            while start < count:
                size = min(batch_size, count - start)
                label = f"segments?from={start}&count={size}"
                try:
                    batch = _get(
                        session,
                        f"{base}/{label}",
                        headers,
                        stop,
                        functools.partial(_frames, count=size),
                        label=label,
                        halve_on_cutoff=size > 1,
                    )
                except (_StreamBatchTooLargeError, _StreamCutoffError) as exc:
                    if size <= 1:
                        raise StreamRelayError(f"{exc} ({label})") from exc
                    batch_size = max(1, size // 2)
                    continue
                written += len(batch)
                if max_bytes and written > max_bytes:
                    raise StreamTooLargeError("stream exceeds the media size cap")
                out.write(batch)
                start += size
    return seconds
