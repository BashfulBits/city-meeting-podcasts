"""Pull worker for ``transcript-asr`` on a Spot TPU (review/72 §14 step 2).

Everything about a transcript item is the base ``ExternalTranscribeWorker``: claims and leases,
budget, the recipe hash, adoption, the word-sidecar check, upload, and the record commit.  Only
where the words come from differs (``TpuAsrEngine``), plus the shared prefetch so the chip does
not wait on download, decode and VAD.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any

from citypods.compute.external_worker import (
    ClaimDeferred,
    ExternalTranscribeWorker,
    _download_audio_file,
    _valid_storage_word_sidecar,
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
from citypods.compute.tpu_asr import SUPPORTED_MODELS
from citypods.compute.tpu_records import BackgroundRecords
from citypods.compute.worker_telemetry import ResourceTracker
from citypods.models import City, Episode
from citypods.ops.workqueue import WorkItem
from citypods.stages import _asr_object_key, _asr_recipe_hash, _asr_words_object_key


class ExternalTpuAsrWorker(BackgroundRecords, PrefetchingWorker, ExternalTranscribeWorker):
    # Alignment needs a different model and stays on the other lanes.
    _supported_work_classes = frozenset({"transcript-asr"})

    def __init__(self, *args: Any, engine: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.engine = engine
        self._prepared: dict[tuple[str, str], Any] = {}
        self._init_prefetch(
            depth=env_int("CITYPODS_ASR_PREFETCH", DEFAULT_PREFETCH_DEPTH),
            budget_bytes=env_gb_bytes("CITYPODS_ASR_PREFETCH_GB", DEFAULT_PREFETCH_GB),
            out_of_order=env_flag("CITYPODS_ASR_OUT_OF_ORDER", True),
            endgame=env_flag("CITYPODS_ASR_ENDGAME_LONGEST_FIRST", True),
        )
        self._init_records()
        self.timings["chip_s"] = 0.0

    def run(self):
        try:
            return super().run()
        finally:
            print(
                f"[{self.config.backend}-worker] host-wait wait_s={self.timings['wait_s']:.1f} "
                f"commit_wait_s={self.timings['commit_wait_s']:.1f} "
                f"chip_s={self.timings['chip_s']:.1f} "
                f"run_s={time.monotonic() - self._run_started:.1f}",
                flush=True,
            )
            self._close_prefetch()

    def _prefetch_estimate(self, item: WorkItem) -> int:
        try:
            seconds = self._audio_seconds(item)
        except Exception:  # noqa: BLE001 - an estimate must never stop the run
            seconds = 0.0
        return int((seconds or UNKNOWN_DURATION_SECONDS) * PCM_BYTES_PER_SECOND)

    def _prefetch_one(self, item: WorkItem) -> Prefetched | None:
        city, ep, _records = self._episode_for(item)
        recipe = _asr_recipe_hash(city, ep, None)
        uid = ep.uid or ep.guid
        words_key = _asr_words_object_key(item.source_key, uid, recipe)
        if self.storage.exists(
            _asr_object_key(item.source_key, uid, recipe)
        ) and _valid_storage_word_sidecar(self.storage, words_key):
            return None  # the adoption path needs no audio
        path = self._prefetch_path()
        if not ep.hosted_audio_url or path is None:
            return None
        try:
            _download_audio_file(ep.hosted_audio_url, path)
            return Prefetched(path, self.engine.prepare(path))
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _fetch_audio(self, item: WorkItem, ep: Episode, audio_path: Path) -> None:
        key = (item.source_key, item.episode_uid)
        self._prepared.pop(key, None)
        pre = self._take_prefetched(item)
        self._prefetch_ahead()
        if pre is None:
            super()._fetch_audio(item, ep, audio_path)
            return
        shutil.move(pre.path, audio_path)
        self._prepared[key] = pre.prepared

    def _transcribe_fresh(
        self,
        item: WorkItem,
        city: City,
        ep: Episode,
        audio_path: Path,
        tracker: ResourceTracker,
        *,
        model_num_workers: int = 1,
    ):
        prepared = self._prepared.pop((item.source_key, item.episode_uid), None)
        if city.asr_model not in SUPPORTED_MODELS:
            # Not this episode's fault: hand it back for a lane that has the model.
            raise ClaimDeferred("tpu-unsupported-model")
        tracker.record("before-asr")
        started = time.monotonic()
        artifacts = self.engine.transcribe(
            audio_path, model=city.asr_model, beam_size=city.asr_beam_size, prepared=prepared
        )
        self.timings["chip_s"] += time.monotonic() - started
        tracker.record("after-asr")
        return artifacts
