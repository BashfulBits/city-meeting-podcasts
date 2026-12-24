"""ASR (Automatic Speech Recognition) helpers for transcript generation.

Two public entry points:

  transcribe(audio_path, ...)  — Path B: fresh Whisper generation.
  align_known_text(audio_path, sections, ...) — Path A: WhisperX CTC alignment, preserving
                                                 the exact wording of an existing source transcript.

Both return a :class:`TranscriptArtifacts` (a clean segment-level VTT + a word-level JSON
sidecar) in *served time* (caller downloads the hosted M4A before calling).

All third-party imports (faster_whisper, whisperx) are lazy — the module loads
cleanly without the ASR optional extras; a missing import surfaces only when
transcribe() / align() is actually called.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import threading
import time
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from citypods.asr_vocab import AsrVocabulary, build_hotwords

# ── Pinned Whisper model repos + revisions ───────────────────────────────────
# Canonical single source of truth for the model bytes, shared by the GitHub-Actions
# runner (scripts/prepare_whisper.py downloads these) and the external Modal/Beam
# worker images (which bake the same pinned revision). Renovate tracks the revisions
# via the `# renovate` markers (see .github/renovate.json5). Pinning the *current*
# revision is a no-op reproducibility fix — it does NOT bump ASR_PIPELINE_VERSION or
# reprocess transcripts (GH#498). See review/22.
HF_PREFERRED = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"  # renovate
HF_PREFERRED_REVISION = "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf"
HF_FALLBACK = "distil-whisper/distil-large-v3"  # renovate
HF_FALLBACK_REVISION = "8031d2e6ce6631b7fc45629dddfc00271116d981"

# ── Module-level model cache ─────────────────────────────────────────────────
# The Whisper model is large (~800 MB) and downloading / loading it is expensive.
# We cache it here (keyed by model name + compute type + cpu_threads) so it is
# loaded at most ONCE per process, regardless of how many sources are processed in
# parallel.  The lock ensures only one thread downloads/loads on a cold start;
# all others wait and then reuse the cached instance.
_model_cache: dict[tuple, object] = {}
_model_lock = threading.Lock()


@dataclass(frozen=True)
class _LoadedAsrModel:
    """A loaded faster-whisper transcription model."""

    model_or_path: str
    compute_type: str
    cpu_threads: int
    transcriber: object
    device: str = "cpu"


@dataclass(frozen=True)
class _LoadedAlignmentModel:
    """WhisperX acoustic model and metadata used for known-text alignment."""

    model_name: str
    language: str
    model: object
    metadata: object
    device: str = "cpu"


def _configured_model_or_path(model: str) -> str:
    """Resolve the configured model through the runtime ASR_MODEL_PATH override."""
    return os.environ.get("ASR_MODEL_PATH") or model


_ASR_BATCH_SIZE_ENV = "CITYPODS_ASR_BATCH_SIZE"


def _batch_size_from_env() -> int:
    """Read the opt-in decoding batch size (0 keeps the sequential production path)."""
    raw = os.environ.get(_ASR_BATCH_SIZE_ENV, "0").strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{_ASR_BATCH_SIZE_ENV} must be a non-negative integer, got {raw!r}"
        ) from exc


def _resolve_batch_size(batch_size: int | None) -> int:
    """Resolve an explicit canary batch size or the environment default."""
    resolved = _batch_size_from_env() if batch_size is None else batch_size
    if resolved < 0:
        raise ValueError(f"batch_size must be non-negative, got {resolved}")
    return resolved


# ── VTT helpers ─────────────────────────────────────────────────────────────


def _fmt_ts(seconds: float) -> str:
    """Format seconds as HH:MM:SS.mmm for WebVTT cue timestamps.

    Rounds to whole milliseconds *before* splitting into h/m/s (CR2-CP-19): deriving h/m from
    unrounded ``seconds`` and only rounding the formatted fractional-second field can carry a
    value like 119.9996 into a displayed "SS=60.000" when the rounding crosses a minute
    boundary post-split. Working in integer milliseconds throughout makes the carry exact.
    """
    total_ms = round(seconds * 1000)
    h, rem_ms = divmod(total_ms, 3_600_000)
    m, rem_ms = divmod(rem_ms, 60_000)
    s, ms = divmod(rem_ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


# Schema version of the word-level JSON sidecar (independent of ASR_PIPELINE_VERSION, which
# keys re-transcription). Bump only when the JSON *shape* changes.
# v2 (H15): adds an optional per-word "p" (probability) field, additive-only.
_WORDS_SCHEMA_VERSION = "2"


@dataclass(frozen=True)
class TranscriptArtifacts:
    """The two outputs of ASR for one episode, plus H15's free per-run acoustic-fit signal.

    * ``vtt``   — clean **segment-level** WebVTT, served to podcast apps via
      ``<podcast:transcript>`` (one readable cue per utterance; small).
    * ``words`` — a **word-level** JSON sidecar consumed server-side only (phrase search,
      clip selection, diarization). Never served as the podcast transcript.
    * ``coverage`` — fraction of words that received a valid timestamp (H15 Layer 1).
      For ``align()`` this is the same gate value used for :class:`AlignmentQualityError`;
      for ``transcribe()`` it is near-1.0 in practice since faster-whisper always times
      generated words, but is still recorded for completeness.
    * ``word_logprob_mean`` / ``word_logprob_p10`` — mean and 10th-percentile of the
      per-word ``.probability`` faster-whisper populates (a linear 0-1 confidence,
      despite the "logprob" name inherited from review/12's field naming), or ``None`` when
      no word carried a probability value. Answers "how confidently?" where coverage answers
      "did the words land in the audio at all?".
    """

    vtt: bytes
    words: bytes
    coverage: float | None = None
    word_logprob_mean: float | None = None
    word_logprob_p10: float | None = None


def _word_fit_stats(segments) -> dict:
    """H15 Layer 1: reference-free acoustic-fit stats from one transcript's own segments.

    Must run on the raw segment/word objects (not the serialized JSON), because "coverage"
    needs the count of words *attempted*, not just the ones that ended up with a timestamp.
    """
    total_words = 0
    timed_words = 0
    probabilities: list[float] = []
    for seg in segments:
        for w in getattr(seg, "words", None) or []:
            total_words += 1
            if _valid_time(getattr(w, "start", None)) and _valid_time(getattr(w, "end", None)):
                timed_words += 1
            prob = getattr(w, "probability", None)
            if isinstance(prob, int | float):
                probabilities.append(float(prob))
    coverage = timed_words / total_words if total_words > 0 else 0.0
    mean_p = sum(probabilities) / len(probabilities) if probabilities else None
    p10 = None
    if probabilities:
        ordered = sorted(probabilities)
        idx = max(0, min(len(ordered) - 1, round(0.10 * (len(ordered) - 1))))
        p10 = ordered[idx]
    return {
        "coverage": round(coverage, 4),
        "word_logprob_mean": round(mean_p, 4) if mean_p is not None else None,
        "word_logprob_p10": round(p10, 4) if p10 is not None else None,
    }


def _valid_time(value) -> bool:
    return isinstance(value, int | float) and math.isfinite(float(value))


def _to_vtt(segments) -> bytes:
    """Convert ASR segments to **segment-level** WebVTT bytes (one readable cue per
    utterance). Word-level timing is emitted separately by :func:`_to_words_json`."""
    lines = ["WEBVTT", ""]
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        lines.append(f"{_fmt_ts(seg.start)} --> {_fmt_ts(seg.end)}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).encode("utf-8")


def _to_words_json(segments, basis: str = "served") -> bytes:
    """Build the word-level JSON sidecar from ASR segments.

    Shape: ``{"schema", "basis", "segments": [{"start","end","text",
    "words": [{"w","s","e"}]}]}`` — segment text for readable snippets, per-word
    ``(start, end)`` for deep-links / clip cuts / diarization alignment. Works for both
    faster-whisper and normalized WhisperX segments (both expose ``.words`` with
    ``.word``/``.start``/``.end``)."""
    out_segments = []
    for seg in segments:
        words = []
        for w in getattr(seg, "words", None) or []:
            start = getattr(w, "start", None)
            end = getattr(w, "end", None)
            token = (getattr(w, "word", "") or "").strip()
            if token and _valid_time(start) and _valid_time(end):
                entry = {"w": token, "s": round(float(start), 3), "e": round(float(end), 3)}
                prob = getattr(w, "probability", None)
                if isinstance(prob, int | float):
                    entry["p"] = round(float(prob), 4)
                words.append(entry)
        text = (seg.text or "").strip()
        if not text and not words:
            continue
        out_segments.append(
            {
                "start": round(float(seg.start), 3),
                "end": round(float(seg.end), 3),
                "text": text,
                "words": words,
            }
        )
    payload = {"schema": _WORDS_SCHEMA_VERSION, "basis": basis, "segments": out_segments}
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def artifacts_from_segments(segments: list) -> TranscriptArtifacts:
    """The served VTT, word sidecar and fit stats for already-decoded segments.

    Shared by :func:`transcribe` and engines that decode elsewhere (the TPU worker), so every
    lane writes the same artifact shape."""
    fit = _word_fit_stats(segments)
    return TranscriptArtifacts(
        vtt=_to_vtt(segments),
        words=_to_words_json(segments),
        coverage=fit["coverage"],
        word_logprob_mean=fit["word_logprob_mean"],
        word_logprob_p10=fit["word_logprob_p10"],
    )


def sentence_cues(segments: list) -> list:
    """Caption-sized cues from word timings (the batched GPU and TPU lanes' segmentation)."""
    return _sentence_cues(segments)


# ── Public API ───────────────────────────────────────────────────────────────


def load_model(model: str, compute_type: str, cpu_threads: int, *, device: str = "cpu"):
    """Load and return a cached ASR model bundle.

    The model is loaded at most ONCE per process regardless of how many sources are
    processed in parallel.  A threading lock ensures only one thread downloads/loads
    on a cold start; all others wait and then reuse the cached instance.  This
    reduces HuggingFace Hub API calls from one-per-source to one-per-process, which
    is critical on GitHub Actions where anonymous API calls are tightly rate-limited.

    ``ASR_MODEL_PATH`` env var (set by ``scripts/prepare_whisper.py``): when set to a
    local directory, loads from disk directly — bypassing the Hub entirely.  When set
    to a model name string (distil fallback), uses it in place of the *model* arg.
    This lets the pre-download cascade (HF → B2 mirror → distil fallback) choose the
    best available model at download time without touching config.

    Callers (``TranscriptStage.process``) should call this once before the episode
    loop and pass the returned instance to :func:`transcribe` / :func:`align`.

    ``device`` defaults to ``"cpu"`` for the production CPU path; GPU canaries pass
    ``"cuda"`` explicitly.
    """
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise ImportError(
            "faster-whisper is required for ASR. "
            "Install it with: pip install 'citypods[asr-transcribe]'"
        ) from exc

    # ASR_MODEL_PATH overrides the config model name: either a local directory
    # (preferred — no Hub call) or a fallback HF model name (e.g. "distil-large-v3").
    model_or_path = _configured_model_or_path(model)

    cache_key = ("faster-whisper", model_or_path, compute_type, cpu_threads, device)
    if cache_key in _model_cache:
        return _model_cache[cache_key]

    with _model_lock:
        # Double-checked locking: another thread may have loaded while we waited.
        if cache_key not in _model_cache:
            transcriber = WhisperModel(
                model_or_path, device=device, compute_type=compute_type, cpu_threads=cpu_threads
            )
            _model_cache[cache_key] = _LoadedAsrModel(
                model_or_path=model_or_path,
                compute_type=compute_type,
                cpu_threads=cpu_threads,
                transcriber=transcriber,
                device=device,
            )
    return _model_cache[cache_key]


def load_alignment_model(model_name: str, language: str, cpu_threads: int = 1):
    """Load/cache a WhisperX CTC model for known-text alignment.

    ``cpu_threads`` is part of the cache identity for API compatibility, although WhisperX's
    torchaudio model controls its own low-level thread pool.
    """
    try:
        import whisperx
    except ImportError as exc:
        raise ImportError(
            "whisperx is required for known-text alignment. "
            "Install it with: pip install 'citypods[asr-align]'"
        ) from exc

    model_name = model_name or "WAV2VEC2_ASR_BASE_960H"
    language = language or "en"
    cache_key = ("whisperx-align", model_name, language, cpu_threads)
    if cache_key in _model_cache:
        return _model_cache[cache_key]

    with _model_lock:
        if cache_key not in _model_cache:
            model, metadata = whisperx.load_align_model(
                language_code=language,
                device="cpu",
                model_name=model_name,
            )
            _model_cache[cache_key] = _LoadedAlignmentModel(
                model_name=model_name,
                language=language,
                model=model,
                metadata=metadata,
            )
    return _model_cache[cache_key]


# Deliberately loose: with 20 s of padding only a stretch over 40 s with no window reaching the
# threshold is removed. Default VAD settings splice speech together and drop words at the joins.
_VAD_PARAMETERS = {"threshold": 0.3, "speech_pad_ms": 20_000}
# The batched path needs a different setting. Its default VAD (threshold 0.5) dropped whole
# stretches of clear speech in production: a 26 s comment at Planning Commission 2019-11-12 2:58:19,
# 42 s of public testimony at Parks Board 2014-09-23 3:35:35, and a muffled room-video section at
# Planning Commission 2015-10-27 1:29:30. Threshold 0.3 recovers them. Do not reuse
# ``_VAD_PARAMETERS`` here: its 20 s padding scored worse on the gold set once batched (6.65% WER
# against 4.86% with the default). Measured 2026-12-12 on an L4, 109 windows plus 10 dead-air
# clips; see review/67 §5.12. Passing a dict also moves the batched pipeline's
# ``min_silence_duration_ms`` from 160 to 2000, which belongs to this setting.
_BATCHED_VAD_PARAMETERS = {"threshold": 0.3}
_HALLUCINATION_SILENCE_S = 2.0


def _is_distil(model_or_name: object) -> bool:
    """Whether the weights in use are a distil-whisper model (untested with hotwords)."""
    if isinstance(model_or_name, _LoadedAsrModel):
        name = model_or_name.model_or_path
    elif isinstance(model_or_name, str):
        name = _configured_model_or_path(model_or_name)
    else:
        name = os.environ.get("ASR_MODEL_PATH") or ""
    return "distil" in str(name).lower()


def _token_counter(model: object):
    """Count tokens with the model's own tokenizer, or estimate high if it exposes none."""

    def count(text: str) -> int:
        encode = getattr(getattr(model, "hf_tokenizer", None), "encode", None)
        ids = getattr(encode(text), "ids", None) if encode else None
        return len(ids) if isinstance(ids, list) else len(text) // 3 + 1

    return count


_CUE_MAX_SECONDS = 10.0
_CUE_MIN_SENTENCE_SECONDS = 2.0
_CUE_PAUSE_SECONDS = 1.0
_CUE_LONG_PAUSE_SECONDS = 3.0  # always ends a cue
_CUE_MIN_PAUSE_CUE_SECONDS = 1.0  # a pause does not strand one short word on screen


def _sentence_cues(segments: list) -> list:
    """Split long batched segments into caption-sized ones using their word timings.

    Batched decoding has no timestamps of its own, so each segment is a whole VAD chunk of up to
    30 s. A cue ends after a sentence, before a pause, or at :data:`_CUE_MAX_SECONDS`. Words are
    unchanged. A segment without word timings is kept whole.
    """
    cues: list = []
    for segment in segments:
        words = list(getattr(segment, "words", None) or [])
        if not words:
            cues.append(segment)
            continue
        group: list = []
        for index, word in enumerate(words):
            group.append(word)
            following = words[index + 1] if index + 1 < len(words) else None
            if following is not None:
                sentence_end = word.word.rstrip().endswith((".", "?", "!"))
                if not (
                    (sentence_end and word.end - group[0].start >= _CUE_MIN_SENTENCE_SECONDS)
                    or following.start - word.end >= _CUE_LONG_PAUSE_SECONDS
                    or (
                        following.start - word.end >= _CUE_PAUSE_SECONDS
                        and word.end - group[0].start >= _CUE_MIN_PAUSE_CUE_SECONDS
                    )
                    or following.end - group[0].start > _CUE_MAX_SECONDS
                ):
                    continue
            cues.append(
                SimpleNamespace(
                    start=group[0].start,
                    end=group[-1].end,
                    text="".join(w.word for w in group).strip(),
                    words=group,
                )
            )
            group = []
    return cues


_WINDOW_CUT_TIMEOUT_S = 600


def transcribe_window(
    audio_path: Path | str,
    start: float,
    end: float,
    model_or_name: object,
    compute_type: str,
    cpu_threads: int,
    *,
    language: str | None = None,
    beam_size: int = 5,
) -> list:
    """Re-decode seconds ``start``..``end`` of *audio_path* with the sequential decoder.

    Used to repair a span the batched (GPU) decoder looped on (:mod:`citypods.asr_repair`):
    sequential decoding has timestamps and silence-aware retries that batched decoding lacks.
    Settings match the sequential path of :func:`transcribe`, minus the names list (it only
    biases spelling). Returns segments (``start``/``end``/``text``/``words``) in the original
    audio's time, ready for :func:`_to_vtt` and :func:`_to_words_json`.
    """
    import subprocess
    import tempfile

    if not end > start >= 0:
        raise ValueError(f"invalid window {start}..{end}")
    source = str(audio_path)
    remote = "://" in source
    if remote:
        # ffmpeg will fetch this itself, so it gets the same gate as every other fetch of a URL
        # (https only, public addresses), whatever it is expected to hold.
        from citypods.security import validate_source_url

        validate_source_url(source, resolve=True)
    if isinstance(model_or_name, str):
        from faster_whisper import WhisperModel

        wm = WhisperModel(
            _configured_model_or_path(model_or_name),
            device="cpu",
            compute_type=compute_type,
            cpu_threads=cpu_threads,
        )
    elif isinstance(model_or_name, _LoadedAsrModel):
        wm = model_or_name.transcriber
    else:
        wm = model_or_name
    with tempfile.TemporaryDirectory() as tmp:
        clip = Path(tmp) / "window.wav"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
             # A hosted file is read with HTTP range requests, so only the window's bytes are
             # fetched; the protocol whitelist keeps a bad URL from reaching anything else.
             *(["-protocol_whitelist", "https,tcp,tls,crypto", "-rw_timeout", "30000000",
                "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
               if remote else []),
             "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", source,
             "-ac", "1", "-ar", "16000", str(clip)],
            check=True,
            capture_output=True,
            # rw_timeout bounds each network read; this bounds the whole cut, so a server that
            # trickles bytes still fails inside the episode's budget and not the job's.
            timeout=_WINDOW_CUT_TIMEOUT_S,
        )  # fmt: skip
        segments, _ = wm.transcribe(
            str(clip),
            language=language or None,
            beam_size=beam_size,
            word_timestamps=True,
            condition_on_previous_text=False,
            vad_filter=True,
            vad_parameters=dict(_VAD_PARAMETERS),
            hallucination_silence_threshold=_HALLUCINATION_SILENCE_S,
            multilingual=True,
        )
        decoded = list(segments)
    shifted = []
    for seg in decoded:
        words = [
            SimpleNamespace(
                word=w.word,
                start=w.start + start,
                end=w.end + start,
                probability=getattr(w, "probability", None),
            )
            for w in (getattr(seg, "words", None) or [])
        ]
        shifted.append(
            SimpleNamespace(
                start=seg.start + start, end=seg.end + start, text=seg.text, words=words
            )
        )
    return shifted


# ── precomputed batched inputs ───────────────────────────────────────────────────────────────
#
# ``BatchedInferencePipeline.transcribe`` does its CPU work (Silero VAD, chunk collection, mel
# features) before the first GPU batch, so a GPU that calls it waits for that work. A caller with
# spare CPU can do it ahead of time with :func:`prepare_batched_inputs` and pass the result to
# :func:`transcribe` as a :class:`PrecomputedInputs`. The real ``transcribe`` still runs end to end:
# only its three inputs (VAD result, collected chunks, features) are replayed from the precomputed
# data, so every other step (language detection, options, decoding, timestamp restoration) is
# faster-whisper's own and cannot drift from it. Written against faster-whisper 1.2.1, which
# ``constraints/asr.txt`` pins; ``test_precomputed_*`` compares the output with the unsplit path.

# Frames the extractor returns for a full 30 s chunk. The pipeline then trims the last one, so rows
# are stored untrimmed to replay exactly what it would have computed.
FEATURE_WIDTH = 3001


def feature_kwargs_from_model_dir(model_dir: str | os.PathLike) -> dict:
    """The ``FeatureExtractor`` arguments ``WhisperModel`` takes from its preprocessor config."""
    from inspect import signature

    from faster_whisper.feature_extractor import FeatureExtractor

    path = Path(model_dir) / "preprocessor_config.json"
    if not path.is_file():
        return {}
    config = json.loads(path.read_text(encoding="utf-8"))
    valid = signature(FeatureExtractor.__init__).parameters
    return {k: v for k, v in config.items() if k in valid}


class PrecomputedInputs:
    """The VAD result, collected-chunk metadata and mel features for one recording."""

    def __init__(self, meta: dict, features) -> None:
        self.meta = meta
        self.features = features  # (n_rows, n_mels, FEATURE_WIDTH) float32, usually file-backed

    @classmethod
    def open(cls, meta: dict, path: str | os.PathLike) -> PrecomputedInputs:
        """Map the feature rows ``prepare_batched_inputs`` wrote (copy-on-write, no read copy)."""
        import numpy as np

        shape = (meta["n_rows"], meta["n_mels"], FEATURE_WIDTH)
        if meta["n_rows"] == 0:
            return cls(meta, np.zeros(shape, dtype=np.float32))
        return cls(meta, np.memmap(path, dtype=np.float32, mode="c", shape=shape))


def prepare_batched_inputs(
    audio, out, *, feature_kwargs: dict, vad_parameters: dict | None = None
) -> dict:
    """Run the CPU half of the batched pipeline on decoded 16 kHz audio and write the feature rows
    (n_mels x FEATURE_WIDTH float32 each, zero padded) to the binary file *out*.

    Returns the metadata :class:`PrecomputedInputs` needs. Mirrors the first part of
    ``BatchedInferencePipeline.transcribe`` with the arguments :func:`transcribe` passes it.
    """
    import numpy as np
    from faster_whisper.feature_extractor import FeatureExtractor
    from faster_whisper.vad import VadOptions, collect_chunks, get_speech_timestamps

    extractor = FeatureExtractor(**feature_kwargs)
    chunk_length = extractor.chunk_length
    params = {
        k: v
        for k, v in (vad_parameters or _BATCHED_VAD_PARAMETERS).items()
        if k != "max_speech_duration_s"
    }
    options = VadOptions(**params, max_speech_duration_s=chunk_length)
    clip_timestamps = get_speech_timestamps(audio, options)
    audio_chunks, chunks_metadata = collect_chunks(
        audio, clip_timestamps, max_duration=chunk_length
    )
    duration_after_vad = (
        sum(c["end"] - c["start"] for c in clip_timestamps) / extractor.sampling_rate
    )
    n_mels = int(extractor.mel_filters.shape[0])
    frame_counts: list[int] = []
    if duration_after_vad:
        for i, chunk in enumerate(audio_chunks):
            features = extractor(chunk)
            frames = int(features.shape[-1])
            if frames > FEATURE_WIDTH:
                raise ValueError(f"chunk of {frames} frames exceeds {FEATURE_WIDTH}")
            row = np.zeros((n_mels, FEATURE_WIDTH), dtype=np.float32)
            row[:, :frames] = features
            row.tofile(out)
            frame_counts.append(frames)
            audio_chunks[i] = None  # free the chunk's samples as soon as its features exist
    return {
        "n_samples": int(audio.shape[0]),
        "clip_timestamps": clip_timestamps,
        "chunks_metadata": chunks_metadata,
        "frame_counts": frame_counts,
        "n_audio_chunks": len(audio_chunks),
        "n_rows": len(frame_counts),
        "n_mels": n_mels,
    }


class _ReplayExtractor:
    """Stands in for ``model.feature_extractor`` while ``transcribe`` computes features: each call
    returns the next precomputed row instead of running the extractor; attributes pass through."""

    def __init__(self, real, pre: PrecomputedInputs) -> None:
        self._real = real
        self._pre = pre
        self._next = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __call__(self, chunk, *args, **kwargs):
        i = self._next
        self._next += 1
        return self._pre.features[i, :, : self._pre.meta["frame_counts"][i]]


@contextlib.contextmanager
def _replayed(model, pre: PrecomputedInputs):
    """Make one ``BatchedInferencePipeline.transcribe`` call take its VAD, chunks and features from
    *pre*. Patches module globals, so use it from a single thread (a GPU worker is one)."""
    import copy
    from unittest import mock

    import faster_whisper.transcribe as fw
    import numpy as np

    meta = pre.meta
    replay = _ReplayExtractor(model.feature_extractor, pre)
    placeholders = [None] * meta["n_audio_chunks"] or [np.array([], dtype=np.float32)]
    with (
        mock.patch.object(
            fw, "get_speech_timestamps", lambda *_a, **_k: copy.deepcopy(meta["clip_timestamps"])
        ),
        mock.patch.object(
            fw,
            "collect_chunks",
            lambda *_a, **_k: (list(placeholders), copy.deepcopy(meta["chunks_metadata"])),
        ),
        mock.patch.object(model, "feature_extractor", replay),
    ):
        yield


def _audio_input(audio: object) -> object:
    """faster-whisper takes a path or a decoded 16 kHz mono float32 array; arrays pass through."""
    return audio if hasattr(audio, "shape") else str(audio)


def transcribe(
    audio_path: Path | object,
    model_or_name: object,
    language: str | None,
    compute_type: str,
    beam_size: int,
    initial_prompt: str | None,
    cpu_threads: int,
    *,
    batch_size: int | None = None,
    vocabulary: AsrVocabulary | None = None,
    timings: dict[str, float] | None = None,
    max_new_tokens: int | None = None,
) -> TranscriptArtifacts:
    """Run faster-whisper transcription on *audio_path*; return a ``TranscriptArtifacts``
    (segment WebVTT + word-level JSON sidecar).

    *audio_path* may also be an already-decoded 16 kHz mono float32 array (what
    ``faster_whisper.decode_audio`` returns), which lets a caller decode ahead of the GPU, or a
    :class:`PrecomputedInputs` (batched path only) that also moves VAD and feature extraction off
    it. When *timings* is given it receives elapsed seconds for ``setup_s`` (the call before the
    first segment: VAD, features and, when no language is given, language detection), ``generate_s``
    (consuming the segments, which includes some CPU work) and ``post_s`` (cues, VTT and word
    JSON). These are phase timings, not device-active time. *max_new_tokens* caps the tokens
    decoded per window (``None``: faster-whisper's default, 448 less the prompt); it exists so the
    cap can be A/B tested and changes nothing when unset.

    *model_or_name* may be a pre-loaded ``WhisperModel`` instance (preferred — avoids
    reloading weights on every call) or a model-name string (loads inline, kept for
    backward compatibility with tests that pass a name directly).

    ``batch_size`` > 0 enables faster-whisper's ``BatchedInferencePipeline``, the GPU path;
    ``None`` reads ``CITYPODS_ASR_BATCH_SIZE`` and 0 is the sequential CPU path. The batched
    pipeline runs VAD at :data:`_BATCHED_VAD_PARAMETERS`, uses ``without_timestamps=True``, and
    gets no *initial_prompt* or *vocabulary*.

    Both paths decode with ``condition_on_previous_text=False``. faster-whisper defaults it to
    ``True``, prepending the previous segment's text to the next window's prompt; on a real Austin
    committee clip that turned one bad segment into a repetition of the previous sentence plus a
    silent ~30 s omission, so the sequential path opts out explicitly rather than inheriting the
    default.

    The remaining settings were chosen on a 109-window human-transcribed set (review/67 §5):

    The sequential path:

    * *vocabulary* becomes ``hotwords``, re-sent with every window, and replaces
      *initial_prompt* (which would only reach the first one). Skipped for distil models.
    * VAD (:data:`_VAD_PARAMETERS`) removes only long dead air, hold music and closed-session hum.
    * ``hallucination_silence_threshold`` stops text invented over silence.
    * ``multilingual`` detects the language per window, so Spanish is not silently translated.
    """
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise ImportError(
            "faster-whisper is required for ASR transcription. "
            "Install it with: pip install 'citypods[asr-transcribe]'"
        ) from exc

    resolved_batch_size = _resolve_batch_size(batch_size)
    precomputed = audio_path if isinstance(audio_path, PrecomputedInputs) else None
    if precomputed is not None and resolved_batch_size == 0:
        raise ValueError("PrecomputedInputs apply to the batched (GPU) path only")

    if isinstance(model_or_name, str):
        wm = WhisperModel(
            _configured_model_or_path(model_or_name),
            device="cpu",
            compute_type=compute_type,
            cpu_threads=cpu_threads,
        )
    elif isinstance(model_or_name, _LoadedAsrModel):
        wm = model_or_name.transcriber
    else:
        wm = model_or_name  # pre-loaded instance
    hotwords = None
    if vocabulary is not None and resolved_batch_size == 0 and not _is_distil(model_or_name):
        hotwords = build_hotwords(vocabulary, _token_counter(wm)) or None
    if hotwords:
        initial_prompt = None
    if resolved_batch_size > 0:
        try:
            from faster_whisper import BatchedInferencePipeline
        except ImportError as exc:
            raise ImportError(
                "batched ASR requires faster-whisper with BatchedInferencePipeline; "
                "upgrade with: pip install -U 'faster-whisper>=1.1'"
            ) from exc
        # No prompt or hotwords: batched decoding sends them with every chunk and has no
        # timestamps or retry to recover with, so a names list made it skip speech (6.86% WER
        # against 4.86% without, one 33 s window lost whole). See review/67 §5.11.
        t_setup = time.perf_counter()
        if precomputed is not None:
            # The VAD result, chunks and features come from ``precomputed``; the placeholder only
            # has to report the recording's length. Everything else is the unchanged pipeline.
            import numpy as np

            audio_arg = np.broadcast_to(np.float32(0), (precomputed.meta["n_samples"],))
            replay = _replayed(wm, precomputed)
        else:
            audio_arg = _audio_input(audio_path)
            replay = contextlib.nullcontext()
        with replay:
            segments, _ = BatchedInferencePipeline(model=wm).transcribe(
                audio_arg,
                language=language or None,
                beam_size=beam_size,
                word_timestamps=True,
                batch_size=resolved_batch_size,
                multilingual=True,
                vad_parameters=dict(_BATCHED_VAD_PARAMETERS),
                max_new_tokens=max_new_tokens,
            )
    else:
        # faster-whisper defaults ``condition_on_previous_text`` to True, carrying the previous
        # segment's text into the next window's prompt. On one real Austin committee clip that
        # repeated the prior sentence and silently dropped the next ~30 s (86.7% WER inside the
        # affected window); decoding without the prompt recovered it to 5.6%. Keep the predictable
        # decode: a missing segment is not recoverable downstream.
        t_setup = time.perf_counter()
        segments, _ = wm.transcribe(
            _audio_input(audio_path),
            language=language or None,
            beam_size=beam_size,
            initial_prompt=initial_prompt or None,
            word_timestamps=True,
            condition_on_previous_text=False,
            hotwords=hotwords,
            vad_filter=True,
            vad_parameters=dict(_VAD_PARAMETERS),
            hallucination_silence_threshold=_HALLUCINATION_SILENCE_S,
            multilingual=True,
            max_new_tokens=max_new_tokens,
        )
    t_generate = time.perf_counter()
    # Materialize the generator once: both the segment VTT and the word JSON consume it.
    segs = list(segments)
    t_post = time.perf_counter()
    if resolved_batch_size > 0:
        segs = _sentence_cues(segs)
    artifacts = artifacts_from_segments(segs)
    if timings is not None:
        timings["setup_s"] = t_generate - t_setup
        timings["generate_s"] = t_post - t_generate
        timings["post_s"] = time.perf_counter() - t_post
    return artifacts


class AlignmentQualityError(RuntimeError):
    """Raised when forced alignment quality falls below the acceptable threshold.

    The caller (``TranscriptStage``) marks the provider candidate ineligible and lets the normal
    full-ASR queue produce a usable timed VTT on a later pass.
    """


# Minimum fraction of words that must receive a timestamp for the alignment to be
# considered usable.  Below this threshold we raise AlignmentQualityError so the
# caller can mark the provider candidate ineligible for the current pass.
_MIN_ALIGN_COVERAGE = 0.90

# WhisperX's CTC model is not memory-bounded internally: the convolutional feature extractor
# materializes tensors proportional to the audio window passed for each section. A full
# 1.7-hour recording can therefore request ~40 GB on a hosted CPU runner even though the model
# itself is small. The observed worst-case allocation was about 6.5 MiB per audio second, so a
# 4 GiB envelope corresponds to roughly 10.5 minutes; round down to a ten-minute safety limit.
_ALIGN_MEMORY_BYTES_PER_SECOND = 6.5 * 1024 * 1024
_MAX_ALIGN_MEMORY_BYTES = 4 * 1024**3
_MAX_ALIGN_SECTION_SECONDS = (
    math.floor(_MAX_ALIGN_MEMORY_BYTES / _ALIGN_MEMORY_BYTES_PER_SECOND / 60) * 60.0
)


def _mapping_value(value, key: str, default=None):
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _whisperx_segments(result: dict, sections: list[dict]) -> list[SimpleNamespace]:
    """Normalize WhisperX dictionaries into the internal segment/word shape."""
    raw_segments = result.get("segments") or []
    normalized: list[SimpleNamespace] = []
    for index, raw in enumerate(raw_segments):
        section = sections[index] if index < len(sections) else {}
        raw_words = raw.get("words") or []
        words = [
            SimpleNamespace(
                word=_mapping_value(word, "word", ""),
                start=_mapping_value(word, "start"),
                end=_mapping_value(word, "end"),
                probability=None,
            )
            for word in raw_words
        ]
        start = _mapping_value(raw, "start", section.get("start", 0.0))
        end = _mapping_value(raw, "end", section.get("end", start or 0.0))
        if not _valid_time(start):
            start = section.get("start", 0.0)
        if not _valid_time(end):
            end = section.get("end", start or 0.0)
        normalized.append(
            SimpleNamespace(
                start=float(start or 0.0),
                end=float(end if end is not None else start or 0.0),
                text=str(section.get("text") or _mapping_value(raw, "text", "")),
                words=words,
            )
        )
    # Some WhisperX versions expose word_segments without nested words. Preserve the input
    # section boundaries/text and attach those words rather than silently dropping them.
    if not normalized and result.get("word_segments"):
        words = [
            SimpleNamespace(
                word=_mapping_value(word, "word", ""),
                start=_mapping_value(word, "start"),
                end=_mapping_value(word, "end"),
                probability=None,
            )
            for word in result["word_segments"]
        ]
        if not sections:
            return normalized
        buckets: list[list[SimpleNamespace]] = [[] for _ in sections]
        # Use exact source-position quotas for words without timestamps. Timestamped words take
        # precedence, so a partial WhisperX result cannot spill every word into every paragraph.
        quotas = [max(1, len(str(section.get("text") or "").split())) for section in sections]
        boundaries: list[int] = []
        total = 0
        for quota in quotas:
            total += quota
            boundaries.append(total)
        for word_index, word in enumerate(words):
            if _valid_time(word.start):
                section_index = next(
                    (
                        index
                        for index, section in enumerate(sections)
                        if word.start >= float(section.get("start") or 0.0)
                        and (
                            section.get("end") is None
                            or word.start < float(section["end"])
                            or index == len(sections) - 1
                        )
                    ),
                    len(sections) - 1,
                )
            else:
                section_index = min(bisect_left(boundaries, word_index + 1), len(sections) - 1)
            buckets[section_index].append(word)
        normalized = [
            SimpleNamespace(
                start=float(section.get("start") or 0.0),
                end=float(section.get("end") or section.get("start") or 0.0),
                text=str(section.get("text") or ""),
                words=buckets[index],
            )
            for index, section in enumerate(sections)
        ]
    return normalized


def _interpolate_words(segments: list[SimpleNamespace], method: str) -> None:
    """Fill missing word bounds after the raw coverage gate.

    This mirrors WhisperX's nearest/linear semantics but keeps the pre-interpolation coverage
    observable. ``nearest`` copies the closest located word; ``linear`` interpolates by word
    position between the surrounding located words.
    """
    if method not in {"nearest", "linear", "ignore"}:
        raise ValueError("interpolate_method must be one of: nearest, linear, ignore")
    if method == "ignore":
        return
    for segment in segments:
        words = segment.words or []
        valid = [
            i for i, word in enumerate(words) if _valid_time(word.start) and _valid_time(word.end)
        ]
        if not valid:
            continue
        valid_set = set(valid)
        for index, word in enumerate(words):
            if index in valid_set:
                continue
            position = bisect_left(valid, index)
            left = valid[position - 1] if position > 0 else None
            right = valid[position] if position < len(valid) else None
            if left is None:
                source = words[right]
                word.start, word.end = source.start, source.end
            elif right is None:
                source = words[left]
                word.start, word.end = source.start, source.end
            elif method == "nearest":
                source = words[left] if index - left <= right - index else words[right]
                word.start, word.end = source.start, source.end
            else:
                ratio = (index - left) / (right - left)
                word.start = words[left].start + ratio * (words[right].start - words[left].start)
                word.end = words[left].end + ratio * (words[right].end - words[left].end)


def _bounded_alignment_sections(sections: list[dict], audio) -> list[dict]:
    """Validate alignment windows after loading audio, closing an open final section."""
    try:
        audio_duration = len(audio) / 16_000.0  # whisperx.load_audio returns mono 16 kHz samples
    except TypeError as exc:
        raise ValueError("WhisperX audio did not expose a sample length") from exc
    bounded: list[dict] = []
    for section in sections:
        start = section.get("start")
        end = section.get("end")
        if not _valid_time(start):
            raise ValueError(f"alignment section has invalid start: {start!r}")
        if end is None:
            end = audio_duration
        if not _valid_time(end):
            continue
        end = min(float(end), audio_duration)
        if end <= float(start):
            continue
        window_seconds = end - float(start)
        if window_seconds > _MAX_ALIGN_SECTION_SECONDS:
            raise AlignmentQualityError(
                "alignment section is too long for WhisperX's CPU memory envelope: "
                f"{window_seconds:.1f}s > {_MAX_ALIGN_SECTION_SECONDS:.1f}s"
            )
        bounded.append({**section, "start": float(start), "end": float(end)})
    if not bounded:
        raise ValueError("provider source text produced no bounded alignment sections")
    return bounded


def align_known_text(
    audio_path: Path,
    sections: list[dict],
    model_or_name: object,
    language: str | None,
    cpu_threads: int,
    interpolate_method: str = "linear",
) -> TranscriptArtifacts:
    """Align known text to audio with WhisperX while preserving provider wording.

    WhisperX is first asked for ``interpolate_method='ignore'``.  The 90% fallback gate is
    computed from those raw word timestamps, then the requested interpolation is applied only to
    the successful result. This prevents interpolation from masking a bad acoustic alignment.
    """
    if isinstance(model_or_name, str):
        loaded = load_alignment_model(model_or_name, language or "en", cpu_threads)
    elif isinstance(model_or_name, _LoadedAlignmentModel):
        loaded = model_or_name
    else:
        loaded = model_or_name
    try:
        import whisperx
    except ImportError as exc:
        raise ImportError(
            "whisperx is required for known-text alignment. "
            "Install it with: pip install 'citypods[asr-align]'"
        ) from exc

    audio = whisperx.load_audio(str(audio_path))
    bounded_sections = _bounded_alignment_sections(sections, audio)
    result = whisperx.align(
        bounded_sections,
        loaded.model,
        loaded.metadata,
        audio,
        loaded.device,
        return_char_alignments=False,
        interpolate_method="ignore",
        print_progress=False,
    )
    segments = _whisperx_segments(result, bounded_sections)
    fit = _word_fit_stats(segments)
    if fit["coverage"] < _MIN_ALIGN_COVERAGE:
        raise AlignmentQualityError(
            f"alignment coverage {fit['coverage']:.0%} < {_MIN_ALIGN_COVERAGE:.0%} "
            f"— provider candidate is ineligible for alignment"
        )
    _interpolate_words(segments, interpolate_method)
    return TranscriptArtifacts(
        vtt=_to_vtt(segments),
        words=_to_words_json(segments),
        coverage=fit["coverage"],
        word_logprob_mean=None,
        word_logprob_p10=None,
    )


def align(
    audio_path: Path,
    text: str,
    model_or_name: object,
    language: str | None,
    cpu_threads: int,
    compute_type: str = "int8",
    *,
    vad: bool = True,
    fast_mode: bool = True,
    timed_segments: list[dict] | None = None,
) -> TranscriptArtifacts:
    """Backward-compatible wrapper for one full-duration known-text section.

    The small legacy branch is retained only for downstream test doubles that inject
    ``stable_whisper``; production installs and calls WhisperX through ``align_known_text``.
    """
    try:
        import stable_whisper  # type: ignore[import-not-found]
    except ImportError:
        stable_whisper = None
    if stable_whisper is not None:
        if isinstance(model_or_name, str):
            legacy_model = stable_whisper.load_faster_whisper(
                _configured_model_or_path(model_or_name),
                device="cpu",
                cpu_threads=cpu_threads,
                compute_type=compute_type or "int8",
            )
        elif isinstance(model_or_name, _LoadedAsrModel):
            legacy_model = stable_whisper.load_faster_whisper(
                model_or_name.model_or_path,
                device="cpu",
                cpu_threads=model_or_name.cpu_threads,
                compute_type=model_or_name.compute_type,
            )
        else:
            legacy_model = model_or_name
        if hasattr(legacy_model, "align"):
            if timed_segments and hasattr(legacy_model, "align_words"):
                result = legacy_model.align_words(
                    str(audio_path), timed_segments, language=language or "en"
                )
            else:
                result = legacy_model.align(
                    str(audio_path), text, language=language or "en", vad=vad, fast_mode=fast_mode
                )
            segments = result.segments
            fit = _word_fit_stats(segments)
            if fit["coverage"] < _MIN_ALIGN_COVERAGE:
                raise AlignmentQualityError(
                    f"alignment coverage {fit['coverage']:.0%} < {_MIN_ALIGN_COVERAGE:.0%} "
                    f"({fit['coverage']:.0%}) — provider candidate is ineligible for alignment"
                )
            to_vtt = getattr(result, "to_vtt", None)
            if callable(to_vtt):
                vtt = to_vtt(segment_level=True, word_level=False)
            else:
                vtt = result.to_srt_vtt(segment_level=True, word_level=False, vtt=True)
            if not vtt.startswith("WEBVTT"):
                vtt = "WEBVTT\n\n" + vtt
            return TranscriptArtifacts(
                vtt=vtt.encode("utf-8"),
                words=_to_words_json(segments),
                coverage=fit["coverage"],
                word_logprob_mean=fit["word_logprob_mean"],
                word_logprob_p10=fit["word_logprob_p10"],
            )
    from citypods.known_text import provider_sections

    # The external worker already extracted/remapped coarse provider windows. Preserve them
    # here; dropping them turns every long meeting into one full-duration WhisperX section.
    sections = timed_segments if timed_segments else provider_sections(text)
    return align_known_text(
        audio_path,
        sections,
        model_or_name,
        language,
        cpu_threads,
    )


# ── Spec hash ────────────────────────────────────────────────────────────────


def asr_spec_hash(
    media_spec_hash: str,
    model: str,
    align_text_hash: str | None,
    version: str,
    *,
    language: str | None = None,
    compute_type: str | None = None,
    beam_size: int | None = None,
    initial_prompt: str | None = None,
    align_model: str | None = None,
    interpolate_method: str | None = None,
) -> str:
    """Recipe hash for an ASR transcript: changes when any transcript input changes.

    Keyed on *inputs* (not output bytes) so the storage key can be computed before
    running inference, enabling a cheap ``_present(key)`` reuse check.

    ``media_spec_hash`` is deliberately the transcript media/timeline identity, not the audio
    mastering byte hash. Codec, loudness, chapter, or audio-processing recipe changes should not
    invalidate completed ASR artifacts when the served timeline is unchanged.

    ``align_text_hash`` is the SHA-1 prefix of the source text used for alignment
    (Path A); ``None`` means fresh transcription (Path B). Fresh-transcription prompt and
    decoding hints are included because they can change Whisper output even for identical audio.

    Batched and sequential decoding share one hash: GPU workers decode batched and CPU workers
    sequentially, and a per-path hash would make each mark the other's transcripts stale.
    """
    spec = {
        "v": version,
        "media": media_spec_hash,
        "model": model,
        "align": align_text_hash,
        "language": language,
        "compute_type": compute_type,
        "beam_size": beam_size,
        "initial_prompt": initial_prompt,
    }
    if align_text_hash is not None:
        spec["align_model"] = align_model
        spec["interpolate_method"] = interpolate_method
    blob = json.dumps(spec, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha1(blob).hexdigest()[:12]


def asr_initial_prompt(author: str, body: str | None, title: str) -> str:
    """Stable fresh-ASR prompt shared by aliases of the same real-world meeting."""
    return ". ".join(part for part in (author, body, title) if part)


# ── Text extraction from VTT/SRT (for bench WER) ────────────────────────────


def vtt_to_text(vtt: str) -> str:
    """Strip WebVTT cue headers and return concatenated cue text (for WER comparison)."""
    lines = []
    in_cue = False
    for line in vtt.splitlines():
        line = line.strip()
        if not line:
            in_cue = False
            continue
        if line.startswith("WEBVTT") or line.startswith("NOTE"):
            continue
        if "-->" in line:
            in_cue = True
            continue
        if in_cue and line:
            lines.append(line)
    return " ".join(lines)


def srt_to_text(srt: str) -> str:
    """Strip SRT cue headers and return concatenated cue text (for WER comparison)."""
    import re

    lines = []
    for line in srt.splitlines():
        line = line.strip()
        if not line or line.isdigit():
            continue
        if re.match(r"\d{2}:\d{2}:\d{2},\d{3}\s*-->", line):
            continue
        lines.append(line)
    return " ".join(lines)
