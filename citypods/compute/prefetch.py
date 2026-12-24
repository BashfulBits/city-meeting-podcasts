"""Speculative, lease-free fetch and decode of upcoming work items (review/72 §14.2 items 4-5).

The claim loop is unchanged and strictly serial: claim, run, commit, settle.  All that runs ahead
is the fetch and decode of the next items in the loop's own order.  A prefetch is never a claim:
if the next item is lost to another worker or never reached, its file is discarded and nothing
was committed.  The lookahead is bounded by item count *and* by the decoded PCM it would hold,
because recordings range from 20 minutes to 12 hours and a count alone either starves the chip
behind a long meeting or exhausts memory on several of them.

A worker mixes :class:`PrefetchingWorker` in ahead of ``ExternalTranscribeWorker`` and supplies
``_prefetch_one`` and ``_prefetch_estimate``.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from citypods.ops.workqueue import WorkItem

DEFAULT_PREFETCH_DEPTH = 8
DEFAULT_PREFETCH_GB = 12.0
# float32 mono 16 kHz is 230 MB per audio-hour: 2.76 GB for a 12 h meeting.
PCM_BYTES_PER_SECOND = 16000 * 4
UNKNOWN_DURATION_SECONDS = 2 * 3600.0


@dataclass
class Prefetched:
    """Audio already on local disk (and, where the engine can, already decoded)."""

    path: Path
    prepared: Any = None

    def cleanup(self) -> None:
        self.path.unlink(missing_ok=True)


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        return max(0, int(raw)) if raw is not None else default
    except ValueError:
        return default


def env_gb_bytes(name: str, default: float) -> int:
    raw = os.environ.get(name)
    try:
        gb = float(raw) if raw is not None else default
    except ValueError:
        gb = default
    return int(max(0.0, gb) * 1024**3)


def env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class PrefetchingWorker:
    def _init_prefetch(self, *, depth: int, budget_bytes: int, out_of_order: bool, endgame: bool):
        self._prefetch_depth = depth
        self._prefetch_budget = budget_bytes
        self._out_of_order = out_of_order
        self._endgame = endgame
        self._prefetch_bytes: dict[tuple[str, str], int] = {}
        self._prefetch_lock = threading.Lock()
        self._prefetch_futures: dict[tuple[str, str], Future] = {}
        self._prefetch_plan: list[WorkItem] = []
        self._prefetch_dir: Path | None = None
        self._prefetch_pool: ThreadPoolExecutor | None = None
        self._prefetch_seq = 0
        self._yielded: tuple[str, str] | None = None
        # Seconds the claim thread (the chip's owner) spent blocked on the host side.
        self.timings = {"wait_s": 0.0}

    # --- hooks -------------------------------------------------------------------------------
    def _prefetch_one(self, item: WorkItem) -> Prefetched | None:
        raise NotImplementedError

    def _prefetch_estimate(self, item: WorkItem) -> int:
        raise NotImplementedError

    def _prefetch_held_elsewhere(self) -> int:
        """Decoded bytes held outside the prefetch window that count against its budget."""
        return 0

    def _prefetch_stopped(self) -> bool:
        return False

    def _prefetch_path(self) -> Path | None:
        """A fresh file name inside the prefetch directory (None once closed)."""
        if self._prefetch_dir is None:
            return None
        with self._prefetch_lock:
            self._prefetch_seq += 1
            return self._prefetch_dir / f"{self._prefetch_seq}.m4a"

    def _close_prefetch(self) -> None:
        self._drop_prefetch()
        pool, self._prefetch_pool = self._prefetch_pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        if self._prefetch_dir is not None:
            shutil.rmtree(self._prefetch_dir, ignore_errors=True)
            self._prefetch_dir = None

    # --- ordering and lookahead --------------------------------------------------------------
    def _ordered(self, items: list[WorkItem]):
        """The claim loop's iteration order, as a lazy iterator.

        In order by default.  With ``CITYPODS_DIARIZE_OUT_OF_ORDER`` it yields the first item (in
        plan order) among the prefetch window whose fetch/decode has finished, and blocks on the
        window only when none is ready, so one slow download or a long decode no longer idles the
        chip while later items are ready.  Nothing is claimed here; the loop claims whichever
        item it is handed, exactly as before."""
        ordered = super()._ordered(items)
        self._drop_prefetch()
        self._prefetch_plan = list(ordered)
        self._yielded = None
        self._prefetch_ahead()
        return self._iter_plan()

    def _iter_plan(self):
        while self._prefetch_plan and not self._prefetch_stopped():
            self._release_unrun()
            item = self._pick_next()
            self._prefetch_plan.remove(item)
            self._yielded = (item.source_key, item.episode_uid)
            self._prefetch_ahead()  # the window slides: queue the next fetches before the chip runs
            yield item
        self._release_unrun()

    def _pick_next(self) -> WorkItem:
        plan = self._prefetch_plan
        if not self._out_of_order or self._prefetch_depth <= 0:
            return plan[0]
        window = plan[: self._prefetch_depth]
        while True:
            with self._prefetch_lock:
                inflight = dict(self._prefetch_futures)
            cands = [
                (it, inflight[(it.source_key, it.episode_uid)])
                for it in window
                if (it.source_key, it.episode_uid) in inflight
            ]
            if not cands:
                return plan[0]
            ready = [it for it, fut in cands if fut.done()]
            if ready:
                if self._endgame and len(plan) <= self._prefetch_depth:
                    # End game: everything left is in the window.  Work the longest first so the
                    # item whose host phase and upload run after the last chip pass is a short one.
                    return max(ready, key=self._item_seconds)
                return ready[0]
            started = time.monotonic()
            wait([fut for _it, fut in cands], return_when=FIRST_COMPLETED)
            self.timings["wait_s"] += time.monotonic() - started

    def _item_seconds(self, item: WorkItem) -> float:
        try:
            return self._audio_seconds(item)
        except Exception:  # noqa: BLE001 - an ordering hint must never stop the run
            return 0.0

    def _release_unrun(self) -> None:
        """Drop the prefetch of the item last handed out if it never ran (its claim was lost)."""
        key, self._yielded = self._yielded, None
        if key is None:
            return
        with self._prefetch_lock:
            fut = self._prefetch_futures.pop(key, None)
            self._prefetch_bytes.pop(key, None)
        if fut is not None and not fut.cancel():
            try:
                res = fut.result()
            except Exception:  # noqa: BLE001 - discarded work
                return
            if res is not None:
                res.cleanup()

    def _drop_prefetch(self) -> None:
        with self._prefetch_lock:
            futures, self._prefetch_futures = self._prefetch_futures, {}
            self._prefetch_bytes = {}
        for fut in futures.values():
            if not fut.cancel():
                try:
                    res = fut.result()
                except Exception:  # noqa: BLE001 - discarded work
                    continue
                if res is not None:
                    res.cleanup()

    def _prefetch_ahead(self) -> None:
        """Make sure the first ``depth`` items still to run have their fetch in flight."""
        if self._prefetch_depth <= 0 or not self._prefetch_plan:
            return
        start = 0
        if self._prefetch_pool is None:
            self._prefetch_dir = Path(tempfile.mkdtemp(prefix="citypods-prefetch-"))
            self._prefetch_pool = ThreadPoolExecutor(
                max_workers=self._prefetch_depth, thread_name_prefix="citypods-prefetch"
            )
        for it in self._prefetch_plan[start : start + self._prefetch_depth]:
            key = (it.source_key, it.episode_uid)
            with self._prefetch_lock:
                if key in self._prefetch_futures:
                    continue
                est = self._prefetch_estimate(it)
                held = sum(self._prefetch_bytes.values()) + self._prefetch_held_elsewhere()
                # Stop at the first item that would not fit (in order, never skipping past a long
                # meeting to fetch later ones), but always let one item through so a single huge
                # recording is never starved by the budget.
                if self._prefetch_futures and held + est > self._prefetch_budget:
                    break
                self._prefetch_bytes[key] = est
                self._prefetch_futures[key] = self._prefetch_pool.submit(self._prefetch_one, it)

    def _take_prefetched(self, item: WorkItem) -> Prefetched | None:
        """The prefetched audio for ``item``, or None (the caller then fetches inline)."""
        with self._prefetch_lock:
            fut = self._prefetch_futures.pop((item.source_key, item.episode_uid), None)
            self._prefetch_bytes.pop((item.source_key, item.episode_uid), None)
        if fut is None:
            return None
        started = time.monotonic()
        try:
            return fut.result()
        except Exception:  # noqa: BLE001 - the inline path re-raises with full retry handling
            return None
        finally:
            self.timings["wait_s"] += time.monotonic() - started
