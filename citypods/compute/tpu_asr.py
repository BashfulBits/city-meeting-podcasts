"""Whisper transcription on a TPU, behind the same artifact shape as every other ASR lane.

The host half (decode, VAD, chunk packing, mapping chunk time back to recording time) is plain
numpy and runs ahead of the chip; the device half is ``scripts/tpu/whisper_tpu.TpuWhisper``,
loaded once per process and injected so the rest is testable without JAX.  The decode recipe
(greedy, 256 tokens, 30 s chunks, VAD 0.3 / 2000 ms / 400 ms) is review/72 §11.7-§11.8.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

SAMPLE_RATE = 16000
CHUNK_SECONDS = 30.0
MAX_TOKENS = 256
BATCH = 4
VAD_THRESHOLD = 0.3
VAD_MIN_SILENCE_MS = 2000
VAD_SPEECH_PAD_MS = 400
# The alignment heads in ``whisper_tpu`` belong to this one model.
SUPPORTED_MODELS = {"large-v3-turbo": "openai/whisper-large-v3-turbo"}


@dataclass
class PreparedAudio:
    """One recording decoded and VAD-planned: everything the chip needs, computed on the host."""

    audio: Any  # float32 mono 16 kHz
    plan: list[list[tuple[int, int]]]  # per chunk, the sample spans concatenated into it


def plan_chunks(speech: Sequence[dict], max_samples: int) -> list[list[tuple[int, int]]]:
    """Pack VAD spans into chunks of at most ``max_samples``; longer spans are split."""
    pieces: list[tuple[int, int]] = []
    for span in speech:
        start, end = int(span["start"]), int(span["end"])
        while end - start > max_samples:
            pieces.append((start, start + max_samples))
            start += max_samples
        pieces.append((start, end))
    plan: list[list[tuple[int, int]]] = []
    current: list[tuple[int, int]] = []
    held = 0
    for start, end in pieces:
        if current and held + (end - start) > max_samples:
            plan.append(current)
            current, held = [], 0
        current.append((start, end))
        held += end - start
    if current:
        plan.append(current)
    return plan


def recording_time(t: float, spans: Sequence[tuple[int, int]], *, is_end: bool) -> float:
    """Map a time inside one chunk (concatenated spans) back to the recording.

    A time exactly on a join is the end of the earlier span for an end time, and the start of the
    next one for a start time; otherwise a word would appear to begin before the silence that
    separates it from the previous one."""
    elapsed = 0.0
    for index, (start, end) in enumerate(spans):
        length = (end - start) / SAMPLE_RATE
        edge = elapsed + length
        inside = t <= edge + 1e-6 if is_end else t < edge - 1e-6
        if inside or index == len(spans) - 1:
            return start / SAMPLE_RATE + min(max(t - elapsed, 0.0), length)
        elapsed = edge
    raise ValueError("empty chunk")


def chunk_segments(
    spans: Sequence[tuple[int, int]],
    segments: Sequence[dict],
    words: Sequence[tuple[str, float, float, float | None]],
) -> list[SimpleNamespace]:
    """One chunk's Whisper segments, with their words, in recording time.

    Word timing runs over the chunk's segment texts joined, so words belong to segments by count.
    If the counts disagree (a tokenizer quirk), each word joins the segment containing its
    midpoint instead, so no word is dropped."""
    counts = [len(s["text"].split()) for s in segments]
    owned: list[list] = [[] for _ in segments]
    if sum(counts) == len(words):
        cursor = 0
        for i, n in enumerate(counts):
            owned[i] = list(words[cursor : cursor + n])
            cursor += n
    elif segments:
        for word in words:
            mid = (word[1] + word[2]) / 2
            i = next((k for k, s in enumerate(segments) if mid <= s["end"]), len(segments) - 1)
            owned[i].append(word)
    out = []
    for segment, mine in zip(segments, owned, strict=True):
        timed = [
            SimpleNamespace(
                word=" " + text,
                start=recording_time(start, spans, is_end=False),
                end=recording_time(end, spans, is_end=True),
                probability=prob,
            )
            for text, start, end, prob in mine
        ]
        out.append(
            SimpleNamespace(
                start=recording_time(segment["start"], spans, is_end=False),
                end=recording_time(segment["end"], spans, is_end=True),
                text=segment["text"],
                words=timed,
            )
        )
    return out


def prepare_audio(audio_path: Path) -> PreparedAudio:
    """Decode to 16 kHz PCM and VAD-plan the chunks (host only)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    from citypods.diarize import _load_waveform

    audio = _load_waveform(audio_path, SAMPLE_RATE)
    speech = get_speech_timestamps(
        audio,
        VadOptions(
            threshold=VAD_THRESHOLD,
            max_speech_duration_s=CHUNK_SECONDS,
            min_silence_duration_ms=VAD_MIN_SILENCE_MS,
            speech_pad_ms=VAD_SPEECH_PAD_MS,
        ),
    )
    return PreparedAudio(audio, plan_chunks(speech, int(CHUNK_SECONDS * SAMPLE_RATE)))


def _load_whisper(*, model: str, beam_size: int):
    import sys

    import numpy as np

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "tpu"))
    from whisper_tpu import TpuWhisper  # type: ignore[import-not-found]

    whisper = TpuWhisper(
        checkpoint=SUPPORTED_MODELS[model],
        batch=BATCH,
        max_length=MAX_TOKENS,
        num_beams=beam_size,
    )
    # Compiling either step needs up to 17 GB of host memory for a few seconds. Do both here,
    # before the worker holds a queue and decoded audio: left to the first recording, compiling the
    # decoder ran a VM out of memory.
    whisper.decode([np.zeros(int(CHUNK_SECONDS * SAMPLE_RATE), np.float32)])
    whisper.warm_align()
    return whisper


class TpuAsrEngine:
    """Loads the model on first use and keeps it for every later recording.

    The beam width is part of the transcript's recipe hash, so it comes from the city's config
    and is never chosen here; one process serves one (model, beam) pair."""

    def __init__(self, *, load=_load_whisper, prepare=prepare_audio) -> None:
        self._load = load
        self._prepare = prepare
        self._whisper: Any = None
        self._key: tuple[str, int] | None = None
        self._lock = threading.Lock()

    def warm(self, cities: Sequence[Any]) -> None:
        """Load the model ahead of the first recording, if every source uses the same one."""
        pairs = {(c.asr_model, int(c.asr_beam_size)) for c in cities}
        if len(pairs) == 1 and next(iter(pairs))[0] in SUPPORTED_MODELS:
            self._model(*pairs.pop())

    def prepare(self, audio_path: Path) -> PreparedAudio:
        return self._prepare(audio_path)

    def _model(self, model: str, beam_size: int):
        if model not in SUPPORTED_MODELS:
            raise ValueError(f"the TPU engine supports {sorted(SUPPORTED_MODELS)}, not {model!r}")
        key = (model, int(beam_size))
        with self._lock:  # ``warm`` may still be loading it
            if self._whisper is None:
                self._whisper = self._load(model=model, beam_size=key[1])
                self._key = key
        if key != self._key:
            raise ValueError(f"loaded for {self._key}, asked for {key}")
        return self._whisper

    def transcribe(
        self,
        audio_path: Path,
        *,
        model: str,
        beam_size: int,
        prepared: PreparedAudio | None = None,
    ):
        """``TranscriptArtifacts`` for one recording, shaped as ``citypods.asr.transcribe``."""
        import numpy as np

        from citypods.asr import artifacts_from_segments, sentence_cues

        whisper = self._model(model, beam_size)
        prepared = prepared or self.prepare(audio_path)
        chunks = [
            np.concatenate([prepared.audio[start:end] for start, end in spans])
            for spans in prepared.plan
        ]
        per_chunk, langs = [], []
        for ids in whisper.decode(chunks) if chunks else []:
            segments, lang = whisper.segments(ids)
            per_chunk.append(segments)
            langs.append(lang)
        words: list = [[] for _ in chunks]
        if chunks:
            whisper.set_langs(langs)
            words = whisper.word_times(
                chunks, [" ".join(s["text"] for s in segs) for segs in per_chunk]
            )
        segments = [
            segment
            for spans, segs, timed in zip(prepared.plan, per_chunk, words, strict=True)
            for segment in chunk_segments(spans, segs, timed)
        ]
        return artifacts_from_segments(sentence_cues(segments))
