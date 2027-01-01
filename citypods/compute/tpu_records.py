"""Record handling for the TPU workers: nothing here may keep the chip waiting (review/80).

A TPU worker works newest first across every city, and the record files total several GB. This mixin

* builds the queue in a separate process and keeps only the queued records, as compact bytes
  decoded one at a time, instead of parsing whole files for every recording;
* commits finished records in batches from a separate process (:mod:`.record_commit`);
* sends telemetry and settles the budget and the leases once per batch, in the background.

Parsing in another process matters: ``json.loads`` of a large file holds Python's global lock for
seconds, and the thread feeding the chip stops with everything else.

A record not yet committed when a VM is preempted costs nothing but its lease: its artifacts are
stored, so a later run adopts them.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Iterator, MutableMapping
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from citypods.compute import record_commit, tpu_runs
from citypods.compute.budget import settle_reservations
from citypods.compute.external_worker import CompletedClaim
from citypods.models import City, Episode
from citypods.ops.workqueue import WorkItem, rebuild_manifest_from_state
from citypods.records import episode_to_record, load_records
from citypods.statesync import TransientStateSyncError, record_updates_enabled

_RECORD_FILES = "sources/*/episodes.json"
# With update files a commit uploads only the changed records, so it can run often.
COMMIT_RECORDS = 256
COMMIT_SECONDS = 20 * 60.0
# Without them it uploads the whole file of every source it touches, and Google bills the upload:
# in practice once, at the end of the run.
WHOLE_FILE_COMMIT_RECORDS = 1024
WHOLE_FILE_COMMIT_SECONDS = 3 * 3600.0
_SETTLE_THREADS = 16
_RESERVE_ATTEMPTS = 60
DEADLINE_ENV = "CITYPODS_TPU_DEADLINE"
# The same stop for a worker with a job time limit instead of a VM lifetime (a GitHub runner).
WORKER_DEADLINE_ENV = "CITYPODS_WORKER_DEADLINE"
DEADLINE_MARGIN = timedelta(minutes=10)
# Below this the records are parsed in this process: starting another one would take longer.
_SEPARATE_PROCESS_BYTES = 50 * 1024 * 1024


def _pack(record: dict) -> bytes:
    return json.dumps(record, separators=(",", ":")).encode()


class SpooledRecords(MutableMapping[str, bytes]):
    """Packed records kept one file each, for a host whose memory the model needs."""

    def __init__(self, directory: Path):
        self._directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self._uids: dict[str, None] = {}  # file names are hashes, so the keys are kept here

    def _path(self, uid: str) -> Path:
        # A uid is provider text, so it never becomes part of a path itself.
        return self._directory / hashlib.sha256(uid.encode()).hexdigest()

    def __getitem__(self, uid: str) -> bytes:
        try:
            return self._path(uid).read_bytes()
        except FileNotFoundError:
            raise KeyError(uid) from None

    def __setitem__(self, uid: str, packed: bytes) -> None:
        self._path(uid).write_bytes(packed)
        self._uids[uid] = None

    def __delitem__(self, uid: str) -> None:
        del self._uids[uid]  # KeyError for one it does not hold
        self._path(uid).unlink()

    def __iter__(self) -> Iterator[str]:
        return iter(self._uids)

    def __len__(self) -> int:
        return len(self._uids)


def _hold(packed: dict[str, bytes], spool: Path | None, source_key: str) -> MutableMapping:
    if spool is None:
        return packed
    held = SpooledRecords(spool / source_key)
    held.update(packed)
    return held


def read_queue(
    cities: list[City],
    site_config: dict,
    state_dir: Path,
    work_class: str,
    spool: Path | None = None,
) -> tuple[list[WorkItem], dict[str, MutableMapping]]:
    """The manifest and the packed records of its *work_class* items. Runs in its own process.

    With *spool* the records are written there and only their location is returned."""
    items = rebuild_manifest_from_state(
        cities,
        site_config=site_config,
        state_dir=state_dir,
        keep=lambda item: item.work_class.startswith(work_class),
    )
    wanted: dict[str, set[str]] = {}
    for item in items:
        wanted.setdefault(item.source_key, set()).add(item.episode_uid)
    packed = {}
    for source_key, uids in wanted.items():
        records = load_records(state_dir, source_key)
        wanted_records = {uid: _pack(rec) for uid, rec in records.items() if uid in uids}
        packed[source_key] = _hold(wanted_records, spool, source_key)
    return items, packed


class PackedRecords:
    """``{uid: record}`` of one source, held as JSON bytes and decoded when read."""

    def __init__(self, packed: MutableMapping[str, bytes]):
        self._packed = packed

    def get(self, uid: str, default: Any = None) -> Any:
        packed = self._packed.get(uid)
        return default if packed is None else json.loads(packed)

    def __getitem__(self, uid: str) -> dict:
        return json.loads(self._packed[uid])

    def __setitem__(self, uid: str, record: dict) -> None:
        self._packed[uid] = _pack(record)

    def __contains__(self, uid: str) -> bool:
        return uid in self._packed

    def __len__(self) -> int:
        return len(self._packed)


class BackgroundRecords:
    """Mix in ahead of ``ExternalTranscribeWorker``."""

    def _init_records(self) -> None:
        self._packed: dict[str, PackedRecords] = {}
        self._packed_lock = threading.Lock()
        self._items: list[WorkItem] | None = None
        self._recorded: set[tuple[str, str]] = set()  # finished here, whatever the files say
        self._commit: tuple[record_commit.Commit, dict[str, dict]] | None = None
        self._telemetry: list[dict[str, Any]] = []
        self._claims: dict[tuple[str, str], CompletedClaim] = {}
        self._rates: dict[str, float] = {}
        self._run_started = time.monotonic()
        self._claim_seconds = 0.0
        self._unsettled_leases: list[tuple[str, str]] = []  # the background thread's to add to
        self._background: ThreadPoolExecutor | None = None
        self.timings["commit_wait_s"] = 0.0

    # --- reading -----------------------------------------------------------------------------

    def _record_spool(self) -> Path | None:
        """A directory to keep packed records in, or None to hold them in memory."""
        return None

    def _manifest(self) -> list[WorkItem]:
        # The restored files do not change during a run, so one reading serves every pass.
        if self._items is None:
            size = sum(p.stat().st_size for p in Path(self.state_dir).glob(_RECORD_FILES))
            if size < _SEPARATE_PROCESS_BYTES:
                self._items = super()._manifest()
            else:
                started = time.monotonic()
                with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
                    self._items, packed = pool.submit(
                        read_queue,
                        list(self.cities),
                        self.site_config,
                        Path(self.state_dir),
                        self.config.work_class,
                        self._record_spool(),
                    ).result()
                self._packed = {sk: PackedRecords(uids) for sk, uids in packed.items()}
                print(
                    f"[{self.config.backend}-worker] queue items={len(self._items)} "
                    f"read_s={time.monotonic() - started:.1f}",
                    flush=True,
                )
        return [
            item
            for item in self._items
            if (item.source_key, item.episode_uid) not in self._recorded
        ]

    def _load_source_records(self, source_key: str) -> PackedRecords:
        with self._packed_lock:
            packed = self._packed.get(source_key)
            if packed is None:
                records = load_records(self.state_dir, source_key)
                held = {uid: _pack(rec) for uid, rec in records.items()}
                packed = PackedRecords(_hold(held, self._record_spool(), source_key))
                self._packed[source_key] = packed
            return packed

    def _selection_episode_for(self, item: WorkItem) -> tuple[City, Episode]:
        city, ep, _records = self._episode_for(item)
        return city, ep

    def _prefetch_stopped(self) -> bool:
        """Stop claiming in time to commit everything before the VM or job ends."""
        deadline = os.environ.get(DEADLINE_ENV) or os.environ.get(WORKER_DEADLINE_ENV)
        near = bool(deadline) and (
            datetime.now(UTC) >= datetime.fromisoformat(deadline) - DEADLINE_MARGIN
        )
        return near or super()._prefetch_stopped()

    # --- committing --------------------------------------------------------------------------

    def _queue_transcript_record(
        self, item: WorkItem, ep: Episode, records: Any, *, ref_uid: str
    ) -> None:
        del ref_uid
        record = episode_to_record(ep)
        records[item.episode_uid] = record
        self._pending_transcript_records.setdefault(item.source_key, {})[item.episode_uid] = record
        self._recorded.add((item.source_key, item.episode_uid))
        if self._pending_transcript_since is None:
            self._pending_transcript_since = time.monotonic()
        self._commit_if_due()

    def _push_owned_transcript_record(
        self, item: WorkItem, ep: Episode, records: Any, *, ref_uid: str
    ) -> None:
        # A quarantine or a retry delay: it joins the batch instead of rewriting the file alone.
        self._queue_transcript_record(item, ep, records, ref_uid=ref_uid)

    def _commit_if_due(self) -> None:
        if self._commit is not None:
            if not self._commit[0].done():
                return  # keep collecting; the next batch is simply larger
            if self._finish_commit():
                self._settle_committed()
        count = sum(len(uids) for uids in self._pending_transcript_records.values())
        since = self._pending_transcript_since
        max_records, max_seconds = (
            (COMMIT_RECORDS, COMMIT_SECONDS)
            if record_updates_enabled()
            else (WHOLE_FILE_COMMIT_RECORDS, WHOLE_FILE_COMMIT_SECONDS)
        )
        if count >= max_records or (
            count and since is not None and time.monotonic() - since >= max_seconds
        ):
            try:
                self._start_commit()
            except OSError as exc:  # the batch is kept, and the next record tries again
                print(
                    f"[{self.config.backend}-worker] could not start a record commit: {exc}",
                    flush=True,
                )

    def _start_commit(self) -> None:
        batch = self._pending_transcript_records
        # Launched first: if that fails, the records stay in the batch for the next attempt.
        self._commit = (self._launch_commit(batch), batch)
        self._pending_transcript_records = {}
        self._pending_transcript_since = None
        self._send_telemetry()

    def _launch_commit(self, batch: dict[str, dict]) -> record_commit.Commit:
        return record_commit.start(
            batch,
            lane=self._record_lane,
            base_cache_dir=Path(self.state_dir),
            site_config=self.site_config,
        )

    def _finish_commit(self) -> bool:
        """Collect the running commit. Records of a failed one go back into the batch."""
        assert self._commit is not None
        (commit, batch), self._commit = self._commit, None
        ok = commit.result()
        if ok:
            self._pending_lease_settles.extend(
                (sk, uid) for sk, uids in batch.items() for uid in uids
            )
        else:
            for source_key, uids in batch.items():
                held = self._pending_transcript_records.setdefault(source_key, {})
                for uid, record in uids.items():
                    held.setdefault(uid, record)
            self._pending_transcript_since = time.monotonic()
        count = sum(len(uids) for uids in batch.values())
        print(
            f"[{self.config.backend}-worker] record-commit sources={len(batch)} records={count} "
            f"ok={ok}",
            flush=True,
        )
        return ok

    def _flush_pending_transcripts(
        self, *, ref_uid: str | None = None, raise_on_transient: bool = True
    ) -> None:
        """End of the run: wait for the running commit, then store everything left."""
        started = time.monotonic()
        if self._commit is not None:
            self._finish_commit()
        ok = True
        if self._pending_transcript_records:
            self._start_commit()
            ok = self._finish_commit()
        self._send_telemetry()
        background, self._background = self._background, None
        if background is not None:
            background.shutdown(wait=True)
        self.timings["commit_wait_s"] += time.monotonic() - started
        if not ok and raise_on_transient:
            where = f" for {ref_uid}" if ref_uid else ""
            raise TransientStateSyncError(f"failed to commit batched records{where}")

    def _runtime_seconds_per_audio_second(
        self, item: WorkItem, metadata: dict[str, Any] | None = None
    ) -> float:
        """The learned rate, read once per run: the shared worker reads the ledger several times
        per recording for it."""
        key = self._runtime_estimate_key(item, metadata)
        if key not in self._rates:
            self._rates[key] = super()._runtime_seconds_per_audio_second(item, metadata)
        return self._rates[key]

    # --- telemetry and settlement ------------------------------------------------------------

    def _persist_telemetry(self, sample: dict[str, Any]) -> bool:
        self._telemetry.append(sample)
        return True

    def _unfinished(self) -> set[tuple[str, str]]:
        """Items the claim loop has let go of whose work still runs."""
        return set()

    def _send_telemetry(self) -> None:
        from citypods.compute.worker_telemetry import append_worker_telemetry

        unfinished = self._unfinished()  # their time and outcome are not known yet
        samples, held = [], []
        for sample in self._telemetry:
            key = (sample["source_key"], sample["episode_uid"])
            (held if key in unfinished else samples).append(sample)
        self._telemetry = held
        if not samples:
            return

        def send() -> None:
            try:
                append_worker_telemetry(self.storage, *samples)
            except Exception as exc:  # noqa: BLE001 - telemetry must not break completed work
                print(f"[external-worker] telemetry warning: {exc}", flush=True)

        self._submit_background(send)

    def _submit_background(self, job) -> None:
        if self._background is None:
            self._background = ThreadPoolExecutor(1, thread_name_prefix="citypods-settle")
        self._background.submit(job)

    def _after_claim(self, claim: CompletedClaim) -> None:
        super()._after_claim(claim)
        self._claims[(claim.item.source_key, claim.item.episode_uid)] = claim
        self._claim_seconds += claim.actual_runtime_seconds

    def _correct_claim(
        self, item: WorkItem, *, seconds: float = 0.0, outcome: str | None = None
    ) -> None:
        """Correct a claim, and its report, whose work ran after the claim loop let go of it."""
        key = (item.source_key, item.episode_uid)
        claim = self._claims.get(key)
        if claim is not None:
            if seconds:
                self._claim_seconds += seconds - claim.actual_runtime_seconds
                claim.actual_runtime_seconds = seconds
            claim.outcome = outcome or claim.outcome
        for sample in reversed(self._telemetry):
            if (sample["source_key"], sample["episode_uid"]) == key:
                if seconds:
                    sample["elapsed_seconds"] = round(seconds, 3)
                sample["outcome"] = outcome or sample["outcome"]
                break

    def _settle_committed(self) -> None:
        """Settle the budget, then the leases, of the records just committed.

        Waiting for the end of the run, as the shared worker does, would hold every reservation of
        a run of hours, and lose its spending from the ledger when the VM is preempted. ``run``
        settles every claim again at the end, which does nothing for the ones settled here."""
        leases, self._pending_lease_settles = self._pending_lease_settles, []
        policy = self._budget_policy()
        spent = (time.monotonic() - self._run_started) * self._estimated_dollars_per_runtime_second(
            policy
        )
        settlements = []
        for key in leases:
            claim = self._claims.pop(key, None)
            if claim is None:
                continue
            settlements.append(
                {
                    "owner": claim.owner,
                    "actual": spent * claim.actual_runtime_seconds / max(self._claim_seconds, 1e-9),
                    "cycle": self._budget_cycle_key(policy),
                    "estimate_key": self._runtime_estimate_key(claim.item, claim.metadata),
                    "audio_seconds": self._audio_seconds(claim.item, claim.metadata),
                    "actual_runtime_seconds": claim.actual_runtime_seconds,
                    "estimated_runtime_seconds": claim.estimated_runtime_seconds,
                }
            )

        def settle() -> None:
            try:
                settle_reservations(self.storage, self.config.backend, settlements)
            except Exception as exc:  # noqa: BLE001 - the end of the run settles these again
                print(f"[{self.config.backend}-worker] budget settle failed: {exc}", flush=True)
                self._unsettled_leases.extend(leases)
                return
            self._report_charged(sum(row["actual"] for row in settlements))
            self._release_leases(leases)

        self._submit_background(settle)

    def _reserve_budget(self, owner: str, **request: Any) -> bool:
        # A refusal ends the run. Running out of attempts reads as one too, and eight are too few
        # while another VM settles a hundred claims one at a time. The chip has work meanwhile.
        return super()._reserve_budget(owner, max_attempts=_RESERVE_ATTEMPTS, **request)

    def _report_charged(self, dollars: float) -> None:
        """Tell the dispatcher's run log what the ledger now holds for this run, so that a
        preempted VM's hours are not counted twice."""
        run_id = os.environ.get("CITYPODS_TPU_RUN_ID")
        if not run_id:
            return

        def add(rows: dict[str, tpu_runs.TpuRun]) -> None:
            if run_id in rows:
                rows[run_id].running_dollars += dollars

        try:
            tpu_runs.mutate_runs(self.storage, add, now=datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 - an accounting detail must not stop the worker
            print(f"[{self.config.backend}-worker] run log update failed: {exc}", flush=True)

    def _settle_reservations(self, settlements: list[dict[str, Any]]) -> None:
        settle_reservations(self.storage, self.config.backend, settlements)

    def _settle_claims_done(self) -> None:
        # The background thread has ended by now (``_flush_pending_transcripts``).
        pending = self._pending_lease_settles + self._unsettled_leases
        self._pending_lease_settles, self._unsettled_leases = [], []
        self._release_leases(pending)

    def _release_leases(self, pairs: list[tuple[str, str]]) -> None:
        with ThreadPoolExecutor(_SETTLE_THREADS) as pool:
            list(pool.map(lambda pair: self._settle_claim_lease(*pair), pairs))
