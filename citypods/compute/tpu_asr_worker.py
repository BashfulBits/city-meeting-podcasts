"""Pull worker for ``transcript-asr`` on a Spot TPU (review/72 §14 step 2).

Everything about a transcript item is the base ``ExternalTranscribeWorker``: claims and leases,
budget, the recipe hash, adoption, the word-sidecar check, upload, and the record commit.  Only
where the words come from differs (``TpuAsrEngine``), plus the shared prefetch so the chip does
not wait on download, decode and VAD.
"""

from __future__ import annotations

import shutil
import threading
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
from citypods.compute.worker_telemetry import ResourceTracker
from citypods.models import City, Episode
from citypods.ops.workqueue import WorkItem
from citypods.records import records_path, save_records
from citypods.stages import _asr_object_key, _asr_recipe_hash, _asr_words_object_key

# Records are committed once per full claim run (``tpu_vm_agent.CLAIMS_PER_RUN``), not every few
# items. Each commit rewrites the whole file of every source in the batch, and Google bills the
# upload: work is ordered newest first across cities, so 32 items touched about 12 sources.
RECORD_BATCH_ITEMS = 128
# A full run takes about 95 minutes; the shared 30-minute bound would split it into several commits.
RECORD_BATCH_SECONDS = 3 * 3600.0
# Parsed source files kept in memory; a run works through one source at a time.
RECORD_CACHE_SOURCES = 2


class ExternalTpuAsrWorker(PrefetchingWorker, ExternalTranscribeWorker):
    # Alignment needs a different model and stays on the other lanes.
    _supported_work_classes = frozenset({"transcript-asr"})

    def __init__(self, *args: Any, engine: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.engine = engine
        self._record_cache: dict[str, tuple[tuple[int, int] | None, dict]] = {}
        self._record_lock = threading.Lock()
        self._unsaved_sources: set[str] = set()
        self._prepared: dict[tuple[str, str], Any] = {}
        self._init_prefetch(
            depth=env_int("CITYPODS_ASR_PREFETCH", DEFAULT_PREFETCH_DEPTH),
            budget_bytes=env_gb_bytes("CITYPODS_ASR_PREFETCH_GB", DEFAULT_PREFETCH_GB),
            out_of_order=env_flag("CITYPODS_ASR_OUT_OF_ORDER", True),
            endgame=env_flag("CITYPODS_ASR_ENDGAME_LONGEST_FIRST", True),
        )

    def run(self):
        try:
            return super().run()
        finally:
            print(
                f"[{self.config.backend}-worker] host-wait wait_s={self.timings['wait_s']:.1f}",
                flush=True,
            )
            self._close_prefetch()

    # A source's records are read once and written when they are committed. Parsing and writing a
    # file of hundreds of MB for every recording took longer than transcribing it. An item not yet
    # committed when a VM dies has its artifacts stored, so the next run adopts it.

    def _load_source_records(self, source_key: str) -> dict:
        with self._record_lock:
            path = records_path(self.state_dir, source_key)
            stamp = None
            if path.exists():
                stat = path.stat()
                stamp = (stat.st_mtime_ns, stat.st_size)
            cached = self._record_cache.get(source_key)
            if cached is None or cached[0] != stamp:
                records = super()._load_source_records(source_key)
                # A commit of another item rewrites the file without the ones still pending.
                records.update(self._pending_transcript_records.get(source_key, {}))
                self._record_cache.pop(source_key, None)
                while len(self._record_cache) >= RECORD_CACHE_SOURCES:
                    self._record_cache.pop(next(iter(self._record_cache)))
                cached = self._record_cache[source_key] = (stamp, records)
            return cached[1]

    def _save_queued_records(self, source_key: str, records: dict) -> None:
        self._unsaved_sources.add(source_key)

    def _batch_max_items(self) -> int:
        return RECORD_BATCH_ITEMS

    def _batch_max_seconds(self) -> float:
        return RECORD_BATCH_SECONDS

    def _write_pending_records(self, source_keys: set[str]) -> None:
        """Put the pending records into their files, where the commit and the queue read them."""
        for source_key in sorted(source_keys):
            records = self._load_source_records(source_key)
            records.update(self._pending_transcript_records.get(source_key, {}))
            save_records(self.state_dir, source_key, records)
        self._unsaved_sources -= source_keys

    def _flush_pending_transcripts(self, **kwargs: Any) -> None:
        # Every pending source, not only unsaved ones: committing another item since the last
        # write would have put the stored version back over the pending ones.
        self._write_pending_records(set(self._pending_transcript_records))
        # The commit parses the file and the stored copy; do not hold a third while it does.
        with self._record_lock:
            self._record_cache.clear()
        super()._flush_pending_transcripts(**kwargs)

    def _manifest(self):
        self._write_pending_records(set(self._unsaved_sources))
        return super()._manifest()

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
        artifacts = self.engine.transcribe(
            audio_path, model=city.asr_model, beam_size=city.asr_beam_size, prepared=prepared
        )
        tracker.record("after-asr")
        return artifacts
