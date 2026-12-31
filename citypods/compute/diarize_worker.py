"""Pull worker for the ``transcript-diarize`` work class (review/76 §6.2).

The same claim/lease/budget/record framework as transcription (`ExternalTranscribeWorker`); only
the item runner, the lease namespace (``<source>@diarize``) and the record lane differ.  The runner
is *adopt-or-compute*: if the engine artifact for this (audio, recipe) is already in the private
store the item is committed without running a model; otherwise the audio is downloaded, the engine
runs, the sidecar and artifact are uploaded to the private bucket (sidecar first), and the record's
``diarization`` block is queued through the ``diarize-engine`` lane.  The record, not the artifact's
existence, is what marks the work done, so a worker killed between upload and commit is simply
re-claimed and adopts.

Voiceprints never touch the public bucket: the store is always the private one.
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from citypods.compute.external_worker import (
    MAX_CONSECUTIVE_STORAGE_FAILURES,
    ExternalTranscribeWorker,
    _download_audio_file,
    _is_rate_limited_error,
    _is_storage_infrastructure_error,
    redact_subprocess_text,
)
from citypods.compute.prefetch import (
    DEFAULT_PREFETCH_DEPTH,
    DEFAULT_PREFETCH_GB,
    PCM_BYTES_PER_SECOND,
    UNKNOWN_DURATION_SECONDS,
    Prefetched,
    PrefetchingWorker,
    env_flag,
    env_gb_bytes,
    env_int,
)
from citypods.compute.tpu_records import BackgroundRecords
from citypods.compute.worker_telemetry import ResourceTracker
from citypods.diarize_engine import build_engine_artifact, engine_block
from citypods.diarize_sidecar import embedding_version
from citypods.diarize_store import EngineStore
from citypods.ops import work_leases
from citypods.ops.workqueue import WorkItem
from citypods.stages import (
    _DIARIZE_ENGINES,
    DEFAULT_DIARIZE_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    DIARIZE_PIPELINE_VERSION,
    _diarize_engine_identity,
)

DIARIZE_WORK_CLASS = "transcript-diarize"

# Decoded audio held by items whose chip phase is done and whose host phase is still running.  Each
# such item keeps one device copy (HBM; a v5e has 16 GB, shared with the models and the item on the
# chip) and one host copy, so this is bounded separately from, and also counted in, the host budget.
DEFAULT_FINISH_GB = 6.0


@dataclass
class EngineResult:
    turns: list[dict[str, Any]]
    clusters: list[dict[str, Any]] | None = None
    sidecar: bytes | None = None


class DiarizeEngine(Protocol):
    """What a backend (CPU sherpa, TPU JAX, a Mac) supplies. Output depends on the audio only."""

    name: str  # one of ``citypods.stages._DIARIZE_ENGINES``

    def diarize(self, audio_path: Path, *, model: str, embedding_model: str) -> EngineResult: ...

    # Optional.  An engine with a host-side stage (PCM decode) that can run ahead of the device
    # defines ``prepare(audio_path) -> prepared`` and accepts ``diarize(..., prepared=prepared)``.


class SherpaEngine:
    """The production CPU engine: no sidecar (embeddings are not retained by sherpa)."""

    name = "sherpa-onnx"

    def diarize(self, audio_path: Path, *, model: str, embedding_model: str) -> EngineResult:
        from citypods.diarize import diarize

        out = diarize(audio_path, model, embedding_model=embedding_model, num_threads=1)
        return EngineResult(turns=[dict(t) for t in out.turns], clusters=list(out.clusters))


def engine_from_env() -> DiarizeEngine:
    """``CITYPODS_DIARIZE_ENGINE``: ``sherpa-onnx`` (default, CPU) or ``tpu-jax`` (scripts/tpu)."""
    import os

    name = os.environ.get("CITYPODS_DIARIZE_ENGINE", "sherpa-onnx")
    if name == "sherpa-onnx":
        return SherpaEngine()
    if name == "tpu-jax":
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "tpu"))
        from diar_engine import TpuEngine  # type: ignore[import-not-found]

        return TpuEngine()
    raise ValueError(f"unknown CITYPODS_DIARIZE_ENGINE {name!r}")


@dataclass
class _Deferred:
    """An item whose chip phase is done and whose host phase/upload is running in the background.

    Its record is queued (and its lease eventually settled) only after the future succeeds, so the
    record, not the object, still marks the work done (review/76 §2)."""

    item: WorkItem
    engine_name: str
    spec: str
    keys: Any
    future: Future | None = None
    nbytes: int = 0  # decoded PCM this item still holds (host copy and device copy each)
    seconds: float = 0.0  # its own work time, without waiting for the chip


def _finish_budget_bytes() -> int:
    return env_gb_bytes("CITYPODS_DIARIZE_FINISH_GB", DEFAULT_FINISH_GB)


class ExternalDiarizeWorker(BackgroundRecords, PrefetchingWorker, ExternalTranscribeWorker):
    _supported_work_classes = frozenset({DIARIZE_WORK_CLASS})
    _reserved_work_classes = frozenset()
    _record_lane = "diarize-engine"

    def __init__(self, *args: Any, engine: DiarizeEngine, private_storage: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        if engine.name not in _DIARIZE_ENGINES:
            raise ValueError(f"unknown diarize engine {engine.name!r}")
        if private_storage is None:
            raise RuntimeError("diarize worker requires the private store")
        self.engine = engine
        self.store = EngineStore(private_storage)
        # Overlap switches (review/72 §14.4), default on; set to 0 to fall back to the serial path.
        self._init_prefetch(
            depth=env_int("CITYPODS_DIARIZE_PREFETCH", DEFAULT_PREFETCH_DEPTH),
            budget_bytes=env_gb_bytes("CITYPODS_DIARIZE_PREFETCH_GB", DEFAULT_PREFETCH_GB),
            out_of_order=env_flag("CITYPODS_DIARIZE_OUT_OF_ORDER", True),
            endgame=env_flag("CITYPODS_DIARIZE_ENDGAME_LONGEST_FIRST", True),
        )
        self._async_upload = env_flag("CITYPODS_DIARIZE_ASYNC_UPLOAD", True)
        self._overlap_cluster = env_flag("CITYPODS_DIARIZE_OVERLAP_CLUSTER", True)
        self._finish_budget = _finish_budget_bytes()
        # Outcomes of deferred items, which the claim loop already counted as completed.
        self._deferred_failed = 0  # terminal failures (lease released failed)
        self._deferred_requeued = 0  # storage failures (lease abandoned; a later run retries)
        self._deferred_storage_streak = 0
        self._abort_reason = ""
        self._finish_depth = max(1, int(os.environ.get("CITYPODS_DIARIZE_FINISH_DEPTH", "4")))
        self._finisher: ThreadPoolExecutor | None = None
        self._deferred: list[_Deferred] = []
        self._draining = False
        self.timings["deferred_wait_s"] = 0.0
        self._init_records()
        # The chip runs one recording's device phase at a time, on whichever finisher thread holds
        # this lock, so claims, budget and record keeping never stand between two recordings.
        self._chip = threading.Lock()
        self._chip_free_since: float | None = None
        self._chip_gaps: list[float] = []
        self.timings["chip_s"] = 0.0

    def _prefetch_held_elsewhere(self) -> int:
        return sum(d.nbytes for d in self._deferred)

    def _prefetch_stopped(self) -> bool:
        return bool(self._abort_reason) or super()._prefetch_stopped()

    def run(self):
        try:
            summary = super().run()  # its end-of-run flush has already drained every deferred item
            # The claim loop counted each deferred item completed when the chip let go of it; move
            # the ones whose background work failed to where the synchronous path would put them.
            lost = self._deferred_failed + self._deferred_requeued
            summary.completed = max(0, summary.completed - lost)
            summary.failed += self._deferred_failed
            summary.deferred += self._deferred_requeued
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

    def _prefetch_estimate(self, item: WorkItem) -> int:
        """Decoded-PCM bytes held while this item waits (0 if the engine cannot decode)."""
        if not callable(getattr(self.engine, "prepare", None)):
            return 0
        try:
            seconds = self._audio_seconds(item)
        except Exception:  # noqa: BLE001 - an estimate must never stop the run
            seconds = 0.0
        return int((seconds or UNKNOWN_DURATION_SECONDS) * PCM_BYTES_PER_SECOND)

    def _prefetch_one(self, item: WorkItem) -> Prefetched | None:
        _city, ep, _records = self._episode_for(item)
        model, embedding_model = self._diar_models()
        uid = ep.uid or ep.guid
        if self._stored(ep, item, str(uid), model, embedding_model) is not None:
            return None  # the adoption path needs no audio
        path = self._prefetch_path()
        if not ep.hosted_audio_url or path is None:
            return None
        try:
            _download_audio_file(ep.hosted_audio_url, path)
            prepare = getattr(self.engine, "prepare", None)
            return Prefetched(path, prepare(path) if prepare else None)
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _stored(self, ep, item: WorkItem, uid: str, model: str, embedding_model: str):
        """(engine name, spec, keys) of an engine artifact already stored for this audio+recipe."""
        for name in (self.engine.name, *(e for e in _DIARIZE_ENGINES if e != self.engine.name)):
            spec, keys, _recipe = _diarize_engine_identity(
                ep, item.source_key, uid, model, embedding_model, name
            )
            if self.store.exists(keys):
                return name, spec, keys
        return None

    def _diar_models(self) -> tuple[str, str]:
        cfg = (self.site_config or {}).get("speakers") or {}
        return (
            str(cfg.get("model") or DEFAULT_DIARIZE_MODEL),
            str(cfg.get("embedding_model") or DEFAULT_EMBEDDING_MODEL),
        )

    def _run_item(self, item: WorkItem, tracker: ResourceTracker) -> bool:
        return self._run_diarize_item(item, tracker)

    @property
    def _splits(self) -> bool:
        """The engine can release the chip before its host phase, and overlap is on."""
        return (
            self._overlap_cluster
            and self._async_upload
            and hasattr(self.engine, "begin")
            and hasattr(self.engine, "prepare")
        )

    def _begin_on_chip(self, audio_path: Path, **kwargs: Any) -> tuple[Any, float]:
        """One recording's device phase, retried once. Returns the state and the seconds it took."""
        with self._chip:
            started = time.monotonic()
            if self._chip_free_since is not None:
                self._chip_gaps.append(started - self._chip_free_since)
            try:
                try:
                    state = self.engine.begin(audio_path, **kwargs)
                except Exception as exc:  # noqa: BLE001 - the second attempt's error is reported
                    print(
                        f"[{self.config.backend}-worker] retrying the device phase: "
                        f"{type(exc).__name__}: {redact_subprocess_text(str(exc))}",
                        flush=True,
                    )
                    state = self.engine.begin(audio_path, **kwargs)
            finally:
                self._chip_free_since = time.monotonic()
                self.timings["chip_s"] += self._chip_free_since - started
            return state, self._chip_free_since - started

    def _run_diarize_item(self, item: WorkItem, tracker: ResourceTracker) -> bool:
        """Returns True when the item was adopted (no model ran)."""
        self._drain_deferred(block=False)
        _city, ep, records = self._episode_for(item)
        uid = ep.uid or ep.guid
        model, embedding_model = self._diar_models()
        # Adopt whichever engine already produced this (audio, recipe); else compute with ours.
        found = self._stored(ep, item, str(uid), model, embedding_model)
        adopted = found is not None
        if found is None:
            if not ep.hosted_audio_url:
                raise RuntimeError(f"{item.source_key}/{item.episode_uid} has no hosted audio")
            spec, keys, recipe = _diarize_engine_identity(
                ep, item.source_key, str(uid), model, embedding_model, self.engine.name
            )
            pre = self._take_prefetched(item)
            self._prefetch_ahead()
            result = None
            kwargs: dict[str, Any] = {"model": model, "embedding_model": embedding_model}
            with tempfile.TemporaryDirectory() as td:
                try:
                    if pre is None:
                        audio_path = Path(td) / "audio.m4a"
                        _download_audio_file(ep.hosted_audio_url, audio_path)
                        tracker.record("after-audio-download")
                        prepared = None
                    else:
                        audio_path, prepared = pre.path, pre.prepared
                        tracker.record("after-audio-prefetch")
                    if self._splits:
                        # Decoded here, so a bad file is reported against this claim.
                        if prepared is None:
                            prepared = self.engine.prepare(audio_path)
                    elif prepared is not None:
                        kwargs["prepared"] = prepared
                    if not self._splits:
                        result = self.engine.diarize(audio_path, **kwargs)
                        tracker.record("after-diarize")
                finally:
                    if pre is not None:
                        pre.cleanup()
            if result is None:
                kwargs |= {"audio_path": audio_path, "prepared": prepared}
            if result is None or self._async_upload:
                # The rest runs in the background, and the record is queued (here, on this thread)
                # once it succeeds.
                self._submit_deferred(item, spec, keys, recipe, result, kwargs)
                return False
            obj = build_engine_artifact(result.turns, recipe=recipe, clusters=result.clusters)
            self.store.put(keys, obj, result.sidecar)
            tracker.record("after-artifact-upload")
            found = (self.engine.name, spec, keys)
            has_sidecar = result.sidecar is not None
        else:
            has_sidecar = bool(self.store.storage.exists(found[2].sidecar))
        name, spec, keys = found
        ep.diarization = self._engine_block(name, spec, keys, has_sidecar)
        self._queue_transcript_record(item, ep, records, ref_uid=str(uid))
        return adopted

    @staticmethod
    def _engine_block(name: str, spec: str, keys: Any, has_sidecar: bool) -> dict[str, Any]:
        return engine_block(
            keys,
            spec=spec,
            engine=name,
            pipeline_version=DIARIZE_PIPELINE_VERSION,
            embedding_ver=embedding_version(),
            at=datetime.now(UTC).isoformat(),
            has_sidecar=has_sidecar,
        )

    # --- deferred completion: finish on the host while the chip starts the next item ----------

    def _submit_deferred(
        self, item: WorkItem, spec: str, keys: Any, recipe: dict, result: Any, begin: dict[str, Any]
    ) -> None:
        if self._finisher is None:
            self._finisher = ThreadPoolExecutor(
                max_workers=self._finish_depth, thread_name_prefix="citypods-diarize-finish"
            )
        # Backpressure: at most ``finish_depth`` items, and at most the finish budget of decoded
        # audio (device and host copies), are held by background work; one is always let through.
        nbytes = self._prefetch_estimate(item)
        while self._deferred and (
            len(self._deferred) >= self._finish_depth
            or sum(d.nbytes for d in self._deferred) + nbytes > self._finish_budget
        ):
            started = time.monotonic()
            wait([d.future for d in self._deferred], return_when=FIRST_COMPLETED)
            self.timings["deferred_wait_s"] += time.monotonic() - started
            self._drain_deferred(block=False)

        deferred = _Deferred(item, self.engine.name, spec, keys, nbytes=nbytes)

        def job() -> bool:
            res = result
            if res is None:
                state, seconds = self._begin_on_chip(**begin)
                begin.clear()  # the decoded audio: ``state`` holds what is still needed
                started = time.monotonic()
                res = self.engine.finish(state)
                deferred.seconds = seconds + time.monotonic() - started
            obj = build_engine_artifact(res.turns, recipe=recipe, clusters=res.clusters)
            self.store.put(keys, obj, res.sidecar)
            return res.sidecar is not None

        deferred.future = self._finisher.submit(job)
        self._deferred.append(deferred)

    def _drain_deferred(self, *, block: bool) -> None:
        """Queue the record of every finished deferred item (all of them when ``block``)."""
        if self._draining or not self._deferred:
            return
        self._draining = True
        try:
            pending, self._deferred = self._deferred, []
            keep: list[_Deferred] = []
            for d in pending:
                if not (block or d.future.done()):
                    keep.append(d)
                    continue
                self._commit_deferred(d)
            self._deferred = keep + self._deferred
        finally:
            self._draining = False

    def _commit_deferred(self, d: _Deferred) -> None:
        item = d.item
        try:
            has_sidecar = d.future.result()
        except Exception as exc:  # noqa: BLE001 - classified below, as the claim loop would have
            self._deferred_failure(item, exc)
            return
        self._deferred_storage_streak = 0
        if d.seconds:
            self._set_claim_seconds(item, d.seconds)
        # Re-read the record: other items committed since this one was claimed, and writing back a
        # stale copy of the source's records would drop their blocks.
        _city, ep, records = self._episode_for(item)
        ep.diarization = self._engine_block(d.engine_name, d.spec, d.keys, has_sidecar)
        self._queue_transcript_record(item, ep, records, ref_uid=str(ep.uid or ep.guid))

    def _deferred_failure(self, item: WorkItem, exc: BaseException) -> None:
        """Account for a background failure the way the synchronous path would have.

        The claim loop already counted this item completed and moved on, so the outcome is applied
        here: a storage failure hands the claim back for a later run (``abandon``) and counts toward
        the consecutive-storage-failure abort; anything else marks the item terminally failed at
        this recipe (``release`` failed), as ``_run_claim_loop`` does.  ``run`` then moves the item
        from ``completed`` to ``deferred`` or ``failed`` in the summary."""
        # A model download that is refused for now is not the recording's fault either.
        storage = _is_storage_infrastructure_error(exc) or _is_rate_limited_error(exc)
        print(
            f"[{self.config.backend}-worker] deferred "
            f"{item.source_key}/{item.episode_uid} {'requeued' if storage else 'failed'}: "
            f"{type(exc).__name__}: {redact_subprocess_text(str(exc))}",
            flush=True,
        )
        owner = self._claim_owner_by_uid.pop((item.source_key, item.episode_uid), None)
        if storage:
            self._deferred_requeued += 1
            self._deferred_storage_streak += 1
            if self._deferred_storage_streak >= MAX_CONSECUTIVE_STORAGE_FAILURES:
                self._abort_reason = f"{self._deferred_storage_streak} consecutive storage failures"
                print(
                    f"[{self.config.backend}-worker] stopping: {self._abort_reason}; the episodes "
                    "were returned to the queue, not marked failed",
                    flush=True,
                )
        else:
            self._deferred_failed += 1
            self._deferred_storage_streak = 0
        if not owner:
            return
        if storage:
            work_leases.abandon(
                self.storage,
                self._lease_sk(item.source_key),
                item.episode_uid,
                owner=owner,
                update_index=True,
            )
        else:
            work_leases.release(
                self.storage,
                self._lease_sk(item.source_key),
                item.episode_uid,
                owner=owner,
                state="failed",
                update_index=True,
                suppress=True,
            )

    def _flush_pending_transcripts(
        self, *, ref_uid: str | None = None, raise_on_transient: bool = True
    ) -> None:
        # The end-of-run flush (no ref_uid) must include every deferred item; a mid-run batch flush
        # (called from queueing a record) must not block on them.
        self._drain_deferred(block=ref_uid is None)
        super()._flush_pending_transcripts(ref_uid=ref_uid, raise_on_transient=raise_on_transient)
