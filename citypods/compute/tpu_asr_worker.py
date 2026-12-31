"""Pull worker for ``transcript-asr`` on a Spot TPU (review/72 §14 step 2, review/80 §3).

Everything about a transcript item is the base ``ExternalTranscribeWorker``: claims and leases,
budget, the recipe hash, adoption, the word-sidecar check, upload, and the record commit.  Only
where the words come from differs (``TpuAsrEngine``), and what overlaps: the next recordings are
fetched and decoded, and the next one claimed, while the chip transcribes; uploads run after it has
gone on to the next recording.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any

from citypods.compute.deferred_work import Deferred, DeferredWork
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
from citypods.diarize import has_valid_timed_words, is_valid_empty_word_sidecar
from citypods.ops.workqueue import WorkItem
from citypods.stages import (
    TRANSCRIPT_MIME,
    _adopt_asr_keys,
    _asr_object_key,
    _asr_recipe_hash,
    _asr_words_object_key,
    _reset_asr_timeout_backoff,
)

# One recording on the chip and one claimed behind it, or one being uploaded.
FINISH_DEPTH = 2
# Decoded audio those hold. A recording above it still runs, alone.
DEFAULT_FINISH_GB = 3.0


class ExternalTpuAsrWorker(
    DeferredWork, BackgroundRecords, PrefetchingWorker, ExternalTranscribeWorker
):
    # Alignment needs a different model and stays on the other lanes.
    _supported_work_classes = frozenset({"transcript-asr"})

    def __init__(self, *args: Any, engine: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.engine = engine
        self._init_prefetch(
            depth=env_int("CITYPODS_ASR_PREFETCH", DEFAULT_PREFETCH_DEPTH),
            budget_bytes=env_gb_bytes("CITYPODS_ASR_PREFETCH_GB", DEFAULT_PREFETCH_GB),
            out_of_order=env_flag("CITYPODS_ASR_OUT_OF_ORDER", True),
            endgame=env_flag("CITYPODS_ASR_ENDGAME_LONGEST_FIRST", True),
        )
        self._init_deferred(
            depth=FINISH_DEPTH,
            budget_bytes=env_gb_bytes("CITYPODS_ASR_FINISH_GB", DEFAULT_FINISH_GB),
        )
        self._init_records()

    def _prefetch_estimate(self, item: WorkItem) -> int:
        try:
            seconds = self._audio_seconds(item)
        except Exception:  # noqa: BLE001 - an estimate must never stop the run
            seconds = 0.0
        return int((seconds or UNKNOWN_DURATION_SECONDS) * PCM_BYTES_PER_SECOND)

    def _stored(self, asr_key: str, words_key: str) -> bool:
        return self.storage.exists(asr_key) and _valid_storage_word_sidecar(self.storage, words_key)

    def _keys(self, item: WorkItem, city: Any, ep: Any) -> tuple[str, str, str]:
        recipe = _asr_recipe_hash(city, ep, None)
        uid = ep.uid or ep.guid
        return (
            recipe,
            _asr_object_key(item.source_key, uid, recipe),
            _asr_words_object_key(item.source_key, uid, recipe),
        )

    def _prefetch_one(self, item: WorkItem) -> Prefetched | None:
        city, ep, _records = self._episode_for(item)
        _recipe, asr_key, words_key = self._keys(item, city, ep)
        if self._stored(asr_key, words_key):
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

    def _run_item(self, item: WorkItem, tracker: ResourceTracker) -> bool:
        """Adopt *item* (True), or hand it to the chip and return at once (False)."""
        self._drain_deferred(block=False)
        city, ep, _records = self._episode_for(item)
        if not ep.hosted_audio_url:
            raise RuntimeError(f"{item.source_key}/{item.episode_uid} has no hosted audio")
        recipe, asr_key, words_key = self._keys(item, city, ep)

        def commit(artifacts: Any) -> None:
            # Re-read the record: it may have changed since this item was claimed.
            _city, ep, records = self._episode_for(item)
            _reset_asr_timeout_backoff(ep)
            self._clear_media_decode_quarantine(ep)
            if item.work_class == "transcript-asr-comparison":
                self._store_asr_comparison(ep, asr_key, words_key, recipe, artifacts=artifacts)
            else:
                _adopt_asr_keys(ep, self.storage, asr_key, words_key, recipe)
            self._queue_transcript_record(item, ep, records, ref_uid=ep.uid or ep.guid)

        if self._stored(asr_key, words_key):
            print(
                f"[external-worker] adopted {item.source_key}/{item.episode_uid} "
                "(artifacts already present, no transcription)",
                flush=True,
            )
            commit(None)
            return True
        if city.asr_model not in SUPPORTED_MODELS:
            # Not this episode's fault: hand it back for a lane that has the model.
            raise ClaimDeferred("tpu-unsupported-model")

        # Downloaded and decoded before the hand-over, so a bad file is reported against this claim.
        pre = self._take_prefetched(item)
        self._prefetch_ahead()
        if pre is None:
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "audio.m4a"
                _download_audio_file(ep.hosted_audio_url, path)
                audio = [self.engine.prepare(path)]
        else:
            pre.cleanup()
            audio = [pre.prepared]
        tracker.record("after-audio-download")

        def job(deferred: Deferred) -> Any:
            artifacts, seconds = self._on_chip(
                lambda: self.engine.transcribe(
                    model=city.asr_model, beam_size=city.asr_beam_size, prepared=audio[0]
                )
            )
            audio.clear()
            deferred.seconds, deferred.nbytes = seconds, 0
            started = time.monotonic()
            self._upload(asr_key, words_key, artifacts)
            print(
                f"[{self.config.backend}-worker] transcribed "
                f"{item.source_key}/{item.episode_uid} chip_s={seconds:.1f} "
                f"upload_s={time.monotonic() - started:.1f}",
                flush=True,
            )
            return artifacts

        self._submit_deferred(item, job, commit, nbytes=self._prefetch_estimate(item))
        return False

    def _upload(self, asr_key: str, words_key: str, artifacts: Any) -> None:
        if not has_valid_timed_words(artifacts.words):
            empty = is_valid_empty_word_sidecar(artifacts.words)
            raise ClaimDeferred("no-speech" if empty else "invalid-word-sidecar")
        with tempfile.TemporaryDirectory() as td:
            for key, name, data, mime in (
                (asr_key, "transcript.vtt", artifacts.vtt, TRANSCRIPT_MIME["vtt"]),
                (words_key, "transcript.words.json", artifacts.words, "application/json"),
            ):
                path = Path(td) / name
                path.write_bytes(data)
                self.storage.put_file(key, path, mime)

    def _deferred_rejected(self, item: WorkItem, exc: ClaimDeferred) -> None:
        if str(exc) == "no-speech":
            self._quarantine_media_decode(
                item,
                ValueError("ASR returned valid empty word sidecar (no speech)"),
                error="no-speech",
            )
        else:
            self._record_invalid_words_backoff(item)
