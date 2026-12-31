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
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from citypods.compute.deferred_work import Deferred, DeferredWork
from citypods.compute.external_worker import ExternalTranscribeWorker, _download_audio_file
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


def _finish_budget_bytes() -> int:
    return env_gb_bytes("CITYPODS_DIARIZE_FINISH_GB", DEFAULT_FINISH_GB)


class ExternalDiarizeWorker(
    DeferredWork, BackgroundRecords, PrefetchingWorker, ExternalTranscribeWorker
):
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
        self._init_deferred(
            depth=int(os.environ.get("CITYPODS_DIARIZE_FINISH_DEPTH", "4")),
            budget_bytes=_finish_budget_bytes(),
        )
        self._init_records()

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
                self._defer_item(item, spec, keys, recipe, result, kwargs)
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

    def _defer_item(
        self, item: WorkItem, spec: str, keys: Any, recipe: dict, result: Any, begin: dict[str, Any]
    ) -> None:
        def job(deferred: Deferred) -> bool:
            res = result
            if res is None:
                audio_path = begin.pop("audio_path")
                state, seconds = self._on_chip(lambda: self.engine.begin(audio_path, **begin))
                begin.clear()  # the decoded audio: ``state`` holds what is still needed
                started = time.monotonic()
                res = self.engine.finish(state)
                deferred.seconds = seconds + time.monotonic() - started
            obj = build_engine_artifact(res.turns, recipe=recipe, clusters=res.clusters)
            self.store.put(keys, obj, res.sidecar)
            return res.sidecar is not None

        def commit(has_sidecar: bool) -> None:
            # Re-read the record: other items committed since this one was claimed, and writing back
            # a stale copy of the source's records would drop their blocks.
            _city, ep, records = self._episode_for(item)
            ep.diarization = self._engine_block(self.engine.name, spec, keys, has_sidecar)
            self._queue_transcript_record(item, ep, records, ref_uid=str(ep.uid or ep.guid))

        # Each item keeps a device copy as well as the host copy until it is finished.
        self._submit_deferred(item, job, commit, nbytes=self._prefetch_estimate(item))
