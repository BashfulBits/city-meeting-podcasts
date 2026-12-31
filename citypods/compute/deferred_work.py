"""Finish an item in the background while the claim loop gets the next one ready (review/80 §3).

The claim loop is serial: claim, run, commit. A TPU worker hands an item's device phase and upload
to a finisher thread and returns, so claims, budget and record keeping happen while the chip works.
The record is queued on the claim thread, and only after the background work succeeded: the record,
not the stored object, still marks an item done.

Mix in ahead of ``BackgroundRecords``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any

from citypods.compute.external_worker import (
    MAX_CONSECUTIVE_STORAGE_FAILURES,
    ClaimDeferred,
    _is_rate_limited_error,
    _is_storage_infrastructure_error,
    redact_subprocess_text,
)
from citypods.ops import work_leases
from citypods.ops.workqueue import WorkItem


@dataclass
class Deferred:
    """An item whose device phase, host phase or upload is running in the background."""

    item: WorkItem
    commit: Callable[[Any], None]  # called on the claim thread with the job's result
    nbytes: int = 0  # decoded audio this item still holds
    seconds: float = 0.0  # its own work time, without waiting for the chip
    future: Future | None = None


class DeferredWork:
    def _init_deferred(self, *, depth: int, budget_bytes: int) -> None:
        self._finish_depth = max(1, depth)
        self._finish_budget = budget_bytes
        self._finisher: ThreadPoolExecutor | None = None
        self._deferred: list[Deferred] = []
        self._draining = False
        # Outcomes of deferred items, which the claim loop already counted as completed.
        self._deferred_failed = 0  # terminal failures (lease released failed)
        self._deferred_requeued = 0  # handed back (lease abandoned; a later run retries)
        self._deferred_storage_streak = 0
        self._abort_reason = ""
        # The chip runs one recording's device phase at a time, on whichever finisher thread holds
        # this lock, so claims, budget and record keeping never stand between two recordings.
        self._chip = threading.Lock()
        self._chip_free_since: float | None = None
        self._chip_gaps: list[float] = []
        self.timings["chip_s"] = 0.0
        self.timings["deferred_wait_s"] = 0.0

    def _prefetch_held_elsewhere(self) -> int:
        return sum(d.nbytes for d in self._deferred)

    def _unfinished(self) -> set[tuple[str, str]]:
        return {(d.item.source_key, d.item.episode_uid) for d in self._deferred}

    def _prefetch_stopped(self) -> bool:
        return bool(self._abort_reason) or super()._prefetch_stopped()

    def run(self):
        try:
            summary = super().run()  # its end-of-run flush has already drained every deferred item
            # The claim loop counted each deferred item completed when it was handed over; move the
            # ones whose background work failed to where the synchronous path would put them.
            lost = self._deferred_failed + self._deferred_requeued
            summary.completed = max(0, summary.completed - lost)
            summary.failed += self._deferred_failed
            summary.deferred += self._deferred_requeued
            summary.gpu_seconds = self._claim_seconds  # with the work that ended in the last flush
            if self._abort_reason and not summary.aborted:
                summary.aborted = self._abort_reason
            return summary
        finally:
            self.close()

    def close(self) -> None:
        self._drain_deferred(block=True)
        finisher, self._finisher = self._finisher, None
        if finisher is not None:
            finisher.shutdown(wait=True)
        self._drop_prefetch()
        print(
            f"[{self.config.backend}-worker] host-wait wait_s={self.timings['wait_s']:.1f} "
            f"deferred_wait_s={self.timings['deferred_wait_s']:.1f} "
            f"commit_wait_s={self.timings['commit_wait_s']:.1f} "
            f"chip_s={self.timings['chip_s']:.1f} chip_idle_s={sum(self._chip_gaps):.1f} "
            f"chip_idle_max_s={max(self._chip_gaps, default=0.0):.1f} "
            f"run_s={time.monotonic() - self._run_started:.1f}",
            flush=True,
        )
        self._close_prefetch()

    def _on_chip(self, work: Callable[[], Any]) -> tuple[Any, float]:
        """One recording's device phase, retried once. Returns its result and seconds."""
        with self._chip:
            started = time.monotonic()
            if self._chip_free_since is not None:
                self._chip_gaps.append(started - self._chip_free_since)
            try:
                try:
                    result = work()
                except Exception as exc:  # noqa: BLE001 - the second attempt's error is reported
                    print(
                        f"[{self.config.backend}-worker] retrying the device phase: "
                        f"{type(exc).__name__}: {redact_subprocess_text(str(exc))}",
                        flush=True,
                    )
                    result = work()
            finally:
                self._chip_free_since = time.monotonic()
                self.timings["chip_s"] += self._chip_free_since - started
            return result, self._chip_free_since - started

    def _submit_deferred(
        self,
        item: WorkItem,
        job: Callable[[Deferred], Any],
        commit: Callable[[Any], None],
        *,
        nbytes: int,
    ) -> None:
        """Run ``job`` in the background and ``commit(its result)`` later on this thread."""
        if self._finisher is None:
            self._finisher = ThreadPoolExecutor(
                max_workers=self._finish_depth, thread_name_prefix="citypods-finish"
            )
        # Backpressure: at most ``finish_depth`` items, and at most the finish budget of decoded
        # audio, are held by background work; one is always let through.
        while self._deferred and (
            len(self._deferred) >= self._finish_depth
            or self._prefetch_held_elsewhere() + nbytes > self._finish_budget
        ):
            started = time.monotonic()
            wait([d.future for d in self._deferred], return_when=FIRST_COMPLETED)
            self.timings["deferred_wait_s"] += time.monotonic() - started
            self._drain_deferred(block=False)
        deferred = Deferred(item, commit, nbytes=nbytes)
        deferred.future = self._finisher.submit(job, deferred)
        self._deferred.append(deferred)

    def _drain_deferred(self, *, block: bool) -> None:
        """Queue the record of every finished deferred item (all of them when ``block``)."""
        if self._draining or not self._deferred:
            return
        self._draining = True
        try:
            for d in list(self._deferred):
                if not (block or d.future.done()):
                    continue
                self._deferred.remove(d)
                try:
                    self._commit_deferred(d)
                except Exception as exc:  # noqa: BLE001 - not the fault of the item being claimed
                    # Its lease expires and a later run adopts what it stored.
                    self._deferred_requeued += 1
                    print(
                        f"[{self.config.backend}-worker] could not finish "
                        f"{d.item.source_key}/{d.item.episode_uid}: "
                        f"{type(exc).__name__}: {redact_subprocess_text(str(exc))}",
                        flush=True,
                    )
        finally:
            self._draining = False

    def _commit_deferred(self, d: Deferred) -> None:
        try:
            result = d.future.result()
        except Exception as exc:  # noqa: BLE001 - classified below, as the claim loop would have
            self._deferred_failure(d.item, exc, seconds=d.seconds)
            return
        self._deferred_storage_streak = 0
        self._correct_claim(d.item, seconds=d.seconds)
        d.commit(result)

    def _deferred_rejected(self, item: WorkItem, exc: ClaimDeferred) -> None:
        """Hook: record why the item's own output was refused, before it is handed back."""

    def _deferred_failure(
        self, item: WorkItem, exc: BaseException, *, seconds: float = 0.0
    ) -> None:
        """Account for a background failure the way the synchronous path would have.

        The claim loop already counted this item completed and moved on, so the outcome is applied
        here: a storage failure hands the claim back for a later run (``abandon``) and counts toward
        the consecutive-storage-failure abort; a refused output (``ClaimDeferred``) is handed back
        too; anything else marks the item terminally failed at this recipe (``release`` failed), as
        ``_run_claim_loop`` does.  ``run`` then moves the item from ``completed`` to ``deferred`` or
        ``failed`` in the summary."""
        rejected = isinstance(exc, ClaimDeferred)
        # A model download that is refused for now is not the recording's fault either.
        storage = not rejected and (
            _is_storage_infrastructure_error(exc) or _is_rate_limited_error(exc)
        )
        requeue = rejected or storage
        self._correct_claim(item, seconds=seconds, outcome="deferred" if requeue else "failed")
        print(
            f"[{self.config.backend}-worker] deferred "
            f"{item.source_key}/{item.episode_uid} {'requeued' if requeue else 'failed'}: "
            f"{type(exc).__name__}: {redact_subprocess_text(str(exc))}",
            flush=True,
        )
        owner = self._claim_owner_by_uid.pop((item.source_key, item.episode_uid), None)
        if requeue:
            self._deferred_requeued += 1
        else:
            self._deferred_failed += 1
        if storage:
            self._deferred_storage_streak += 1
            if self._deferred_storage_streak >= MAX_CONSECUTIVE_STORAGE_FAILURES:
                self._abort_reason = f"{self._deferred_storage_streak} consecutive storage failures"
                print(
                    f"[{self.config.backend}-worker] stopping: {self._abort_reason}; the episodes "
                    "were returned to the queue, not marked failed",
                    flush=True,
                )
        else:
            self._deferred_storage_streak = 0
        if rejected:
            self._deferred_rejected(item, exc)
        if not owner:
            return
        lease = (self.storage, self._lease_sk(item.source_key), item.episode_uid)
        try:
            if requeue:
                work_leases.abandon(*lease, owner=owner, update_index=True)
            else:
                work_leases.release(
                    *lease, owner=owner, state="failed", update_index=True, suppress=True
                )
        except Exception as lease_exc:  # noqa: BLE001 - the lease expires by itself
            print(
                f"[{self.config.backend}-worker] lease of {item.source_key}/{item.episode_uid} "
                f"left to expire: {type(lease_exc).__name__}: "
                f"{redact_subprocess_text(str(lease_exc))}",
                flush=True,
            )

    def _flush_pending_transcripts(
        self, *, ref_uid: str | None = None, raise_on_transient: bool = True
    ) -> None:
        # The end-of-run flush (no ref_uid) must include every deferred item; a mid-run batch flush
        # (called from queueing a record) must not block on them.
        self._drain_deferred(block=ref_uid is None)
        super()._flush_pending_transcripts(ref_uid=ref_uid, raise_on_transient=raise_on_transient)
