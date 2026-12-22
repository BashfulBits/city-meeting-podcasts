"""Pull worker for the ``transcript-diarize`` work class (review/73 §6.2).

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
import shutil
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
    _is_storage_infrastructure_error,
    redact_subprocess_text,
)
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

# How far ahead the worker fetches and decodes while the current item is on the chip (review/72
# §14.2 items 4-5).  The lookahead is bounded by item count *and* by the decoded PCM it would hold
# (float32 mono 16 kHz is 230 MB per audio-hour: 2.76 GB for a 12 h meeting), because
# recordings range from 20 minutes to 12 hours and a count alone either starves the chip behind a
# long meeting or exhausts memory on several of them.
DEFAULT_PREFETCH_DEPTH = 8
DEFAULT_PREFETCH_GB = 12.0
# Decoded audio held by items whose chip phase is done and whose host phase is still running.  Each
# such item keeps one device copy (HBM; a v5e has 16 GB, shared with the models and the item on the
# chip) and one host copy, so this is bounded separately from, and also counted in, the host budget.
DEFAULT_FINISH_GB = 6.0
_PCM_BYTES_PER_SECOND = 16000 * 4
_UNKNOWN_DURATION_SECONDS = 2 * 3600.0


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
class _Prefetched:
    """Audio already on local disk (and, for an engine with ``prepare``, already decoded)."""

    path: Path
    prepared: Any = None

    def cleanup(self) -> None:
        self.path.unlink(missing_ok=True)


def _prefetch_depth() -> int:
    raw = os.environ.get("CITYPODS_DIARIZE_PREFETCH")
    try:
        return max(0, int(raw)) if raw is not None else DEFAULT_PREFETCH_DEPTH
    except ValueError:
        return DEFAULT_PREFETCH_DEPTH


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class _Deferred:
    """An item whose chip phase is done and whose host phase/upload is running in the background.

    Its record is queued (and its lease eventually settled) only after the future succeeds, so the
    record, not the object, still marks the work done (review/73 §2)."""

    item: WorkItem
    engine_name: str
    spec: str
    keys: Any
    future: Future
    nbytes: int = 0  # decoded PCM this item still holds (host copy and device copy each)


def _finish_budget_bytes() -> int:
    raw = os.environ.get("CITYPODS_DIARIZE_FINISH_GB")
    try:
        gb = float(raw) if raw is not None else DEFAULT_FINISH_GB
    except ValueError:
        gb = DEFAULT_FINISH_GB
    return int(max(0.0, gb) * 1024**3)


def _prefetch_budget_bytes() -> int:
    raw = os.environ.get("CITYPODS_DIARIZE_PREFETCH_GB")
    try:
        gb = float(raw) if raw is not None else DEFAULT_PREFETCH_GB
    except ValueError:
        gb = DEFAULT_PREFETCH_GB
    return int(max(0.0, gb) * 1024**3)


class ExternalDiarizeWorker(ExternalTranscribeWorker):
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
        self._prefetch_depth = _prefetch_depth()
        self._prefetch_budget = _prefetch_budget_bytes()
        self._prefetch_bytes: dict[tuple[str, str], int] = {}
        self._prefetch_lock = threading.Lock()
        self._prefetch_futures: dict[tuple[str, str], Future] = {}
        self._prefetch_plan: list[WorkItem] = []
        self._prefetch_dir: Path | None = None
        self._prefetch_pool: ThreadPoolExecutor | None = None
        self._prefetch_seq = 0
        # Overlap switches (review/72 §14.4), default on; set to 0 to fall back to the serial path.
        self._endgame = _flag("CITYPODS_DIARIZE_ENDGAME_LONGEST_FIRST", True)
        self._out_of_order = _flag("CITYPODS_DIARIZE_OUT_OF_ORDER", True)
        self._async_upload = _flag("CITYPODS_DIARIZE_ASYNC_UPLOAD", True)
        self._overlap_cluster = _flag("CITYPODS_DIARIZE_OVERLAP_CLUSTER", True)
        self._finish_budget = _finish_budget_bytes()
        # Outcomes of deferred items, which the claim loop already counted as completed.
        self._deferred_failed = 0  # terminal failures (lease released failed)
        self._deferred_requeued = 0  # storage failures (lease abandoned; a later run retries)
        self._deferred_storage_streak = 0
        self._abort_reason = ""
        self._finish_depth = max(1, int(os.environ.get("CITYPODS_DIARIZE_FINISH_DEPTH", "2")))
        self._finisher: ThreadPoolExecutor | None = None
        self._deferred: list[_Deferred] = []
        self._draining = False
        self._yielded: tuple[str, str] | None = None
        # Seconds the claim thread (the chip's owner) spent blocked on the host side.
        self.timings = {"wait_s": 0.0, "deferred_wait_s": 0.0}

    # --- prefetch: keep the host busy while the chip works (review/72 §14.2) -----------------
    #
    # The claim loop is unchanged and strictly serial: claim, run, commit, settle.  All that runs
    # ahead is the *speculative, lease-free* fetch and decode of the next items in the loop's own
    # order.  A prefetch is never a claim: if the next item is lost to another worker or never
    # reached, its file is discarded and nothing was committed.  Adoption is checked first so an
    # already-diarized recording is not downloaded for nothing.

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
            f"deferred_wait_s={self.timings['deferred_wait_s']:.1f}",
            flush=True,
        )
        pool, self._prefetch_pool = self._prefetch_pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
        if self._prefetch_dir is not None:
            shutil.rmtree(self._prefetch_dir, ignore_errors=True)
            self._prefetch_dir = None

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
        while self._prefetch_plan and not self._abort_reason:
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
            self._prefetch_dir = Path(tempfile.mkdtemp(prefix="citypods-diarize-prefetch-"))
            self._prefetch_pool = ThreadPoolExecutor(
                max_workers=self._prefetch_depth, thread_name_prefix="citypods-diarize-prefetch"
            )
        for it in self._prefetch_plan[start : start + self._prefetch_depth]:
            key = (it.source_key, it.episode_uid)
            with self._prefetch_lock:
                if key in self._prefetch_futures:
                    continue
                est = self._prefetch_estimate(it)
                held = sum(self._prefetch_bytes.values()) + sum(d.nbytes for d in self._deferred)
                # Stop at the first item that would not fit (in order, never skipping past a long
                # meeting to fetch later ones), but always let one item through so a single huge
                # recording is never starved by the budget.
                if self._prefetch_futures and held + est > self._prefetch_budget:
                    break
                self._prefetch_bytes[key] = est
                self._prefetch_futures[key] = self._prefetch_pool.submit(self._prefetch_one, it)

    def _prefetch_estimate(self, item: WorkItem) -> int:
        """Decoded-PCM bytes held while this item waits (0 if the engine cannot decode)."""
        if not callable(getattr(self.engine, "prepare", None)):
            return 0
        try:
            seconds = self._audio_seconds(item)
        except Exception:  # noqa: BLE001 - an estimate must never stop the run
            seconds = 0.0
        return int((seconds or _UNKNOWN_DURATION_SECONDS) * _PCM_BYTES_PER_SECOND)

    def _prefetch_one(self, item: WorkItem) -> _Prefetched | None:
        _city, ep, _records = self._episode_for(item)
        model, embedding_model = self._diar_models()
        uid = ep.uid or ep.guid
        if self._stored(ep, item, str(uid), model, embedding_model) is not None:
            return None  # the adoption path needs no audio
        if not ep.hosted_audio_url or self._prefetch_dir is None:
            return None
        with self._prefetch_lock:
            self._prefetch_seq += 1
            path = self._prefetch_dir / f"{self._prefetch_seq}.m4a"
        try:
            _download_audio_file(ep.hosted_audio_url, path)
            prepare = getattr(self.engine, "prepare", None)
            return _Prefetched(path, prepare(path) if prepare else None)
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _take_prefetched(self, item: WorkItem) -> _Prefetched | None:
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

    def _device_phase(self, audio_path: Path, model: str, embedding_model: str, **kw: Any):
        """The part that needs the chip.  Returns ``(result, state)``: a finished result, or, when
        the engine can split (``begin``/``finish``) and overlap is on, a state to finish later."""
        if self._overlap_cluster and hasattr(self.engine, "begin"):
            state = self.engine.begin(
                audio_path, model=model, embedding_model=embedding_model, **kw
            )
            return None, state
        result = self.engine.diarize(audio_path, model=model, embedding_model=embedding_model, **kw)
        return result, None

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
            try:
                if pre is not None:
                    tracker.record("after-audio-prefetch")
                    kwargs = {"prepared": pre.prepared} if pre.prepared is not None else {}
                    result, state = self._device_phase(pre.path, model, embedding_model, **kwargs)
                else:
                    with tempfile.TemporaryDirectory() as td:
                        audio_path = Path(td) / "audio.m4a"
                        _download_audio_file(ep.hosted_audio_url, audio_path)
                        tracker.record("after-audio-download")
                        result, state = self._device_phase(audio_path, model, embedding_model)
            finally:
                if pre is not None:
                    pre.cleanup()
            tracker.record("after-device-phase" if state is not None else "after-diarize")
            if state is not None or self._async_upload:
                # The chip is free for the next item; the host phase and/or upload finish in the
                # background and the record is queued (here, on this thread) once they succeed.
                self._submit_deferred(item, spec, keys, recipe, result, state)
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
        self, item: WorkItem, spec: str, keys: Any, recipe: dict, result: Any, state: Any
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

        def job() -> bool:
            res = result if result is not None else self.engine.finish(state)
            obj = build_engine_artifact(res.turns, recipe=recipe, clusters=res.clusters)
            self.store.put(keys, obj, res.sidecar)
            return res.sidecar is not None

        self._deferred.append(
            _Deferred(item, self.engine.name, spec, keys, self._finisher.submit(job), nbytes)
        )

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
        storage = _is_storage_infrastructure_error(exc)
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
