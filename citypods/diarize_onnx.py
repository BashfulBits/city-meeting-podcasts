"""Portable ONNX diarizer: the TPU engine's recipe on a CPU or CUDA GPU (review/76 §6.4).

sherpa-onnx returns turns only, so it cannot write the sidecar.  This runs the same two ONNX
models (pyannote-segmentation-3.0 and NeMo TitaNet-Small) directly in onnxruntime, keeps the
window embeddings, and uses the shared CPU stages (`citypods.diarize_cpu`) for span selection,
clustering and turn assembly.  The output is the same as the TPU worker's: turns with
voiceprints, and a `DiarizeSidecar` with window embeddings and the clustering tree.

The TitaNet front end is the one `scripts/tpu/diar_tpu.py` computes on the chip, written in
numpy; `citypods.diarize_sidecar.FRONT_END` names it.  Any change to either changes the
voiceprint geometry and needs a new embedding version.
"""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from citypods import diarize_cpu as cpu
from citypods.diarize_sidecar import (
    FRONT_END,
    MAX_TURN_EMBED_SECONDS,
    DiarizeSidecar,
    embedding_version,
)

SEGMENTATION_BATCH = 16
MIN_TURN_SAMPLES = 400  # one analysis frame; a shorter turn stays without a voiceprint
EMBEDDING_DIM = 192


def _slaney_mel(n_fft: int = 512, n_mels: int = 80, fmax: float = 7600.0) -> np.ndarray:
    f_sp = 200.0 / 3
    logstep = np.log(6.4) / 27

    def hz_to_mel(f):
        return np.where(f >= 1000, 15 + np.log(np.maximum(f, 1e-9) / 1000) / logstep, f / f_sp)

    def mel_to_hz(m):
        return np.where(m >= 15, 1000 * np.exp(logstep * (m - 15)), f_sp * m)

    top = hz_to_mel(np.array(float(fmax)))
    pts = mel_to_hz(np.linspace(hz_to_mel(np.array(0.0)), top, n_mels + 2))
    freqs = np.linspace(0, cpu.SAMPLE_RATE / 2, n_fft // 2 + 1)
    fdiff = np.diff(pts)
    ramps = pts[:, None] - freqs[None]
    lower = -ramps[:-2] / fdiff[:-1, None]
    upper = ramps[2:] / fdiff[1:, None]
    weights = np.maximum(0, np.minimum(lower, upper))
    weights *= (2.0 / (pts[2 : n_mels + 2] - pts[:n_mels]))[:, None]
    return weights.astype(np.float32)


_MEL = _slaney_mel()
_HANN = np.hanning(401)[:-1].astype(np.float32)


def titanet_features(wave: np.ndarray) -> np.ndarray:
    """[samples] float32 16 kHz -> [80, frames] normalised log-mel (25 ms / 10 ms frames)."""
    wave = np.concatenate([wave[:1], wave[1:] - np.float32(0.97) * wave[:-1]])
    n_frames = 1 + (len(wave) - 400) // 160
    if n_frames < 1:
        raise ValueError("audio shorter than one 25 ms frame")
    frames = np.lib.stride_tricks.sliding_window_view(wave, 400)[::160][:n_frames] * _HANN
    power = (np.abs(np.fft.rfft(frames, n=512, axis=-1)) ** 2).astype(np.float32)
    mel = np.log(np.maximum(power @ _MEL.T, np.float32(1.1920929e-07)))
    mean = mel.mean(axis=0)
    std = mel.std(axis=0, ddof=1) if n_frames > 1 else np.zeros_like(mean)
    return ((mel - mean) / (std + 1e-5)).T.astype(np.float32)


@dataclass
class OnnxResult:
    turns: list[dict[str, Any]]
    sidecar: DiarizeSidecar
    stats: dict[str, float]


class OnnxDiarizer:
    """Loads both models once and diarizes any number of decoded recordings.

    On a CPU each model call runs single-threaded and ``threads`` calls run side by side: the
    same split review/31 §A.4 measured as fastest for these small models.
    """

    def __init__(
        self,
        segmentation_path: str | Path,
        embedding_path: str | Path,
        *,
        threshold: float,
        providers: Sequence[str] = ("CPUExecutionProvider",),
        threads: int | None = None,
        shift_ratio: float = cpu.DEFAULT_WINDOW_SHIFT_RATIO,
        min_on: float = cpu.DEFAULT_MIN_ON,
        min_off: float = cpu.DEFAULT_MIN_OFF,
    ) -> None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        # Window and turn lengths vary widely, and the arena would keep the largest of each.
        options.enable_cpu_mem_arena = False
        available = set(ort.get_available_providers())
        missing = [p for p in providers if p not in available]
        if missing:  # never fall back silently: a GPU run on the CPU would take 50x as long
            raise RuntimeError(f"onnxruntime lacks {missing}; it has {sorted(available)}")
        self.providers = tuple(providers)
        self._seg = ort.InferenceSession(str(segmentation_path), options, providers=list(providers))
        self._emb = ort.InferenceSession(str(embedding_path), options, providers=list(providers))
        self.ort_version = ort.__version__
        self.threshold = float(threshold)
        self.shift_ratio = shift_ratio
        self.shift = cpu.window_shift_samples(shift_ratio)
        self.min_on, self.min_off = min_on, min_off
        self.threads = max(1, threads or os.cpu_count() or 1)

    def segment(self, audio: np.ndarray) -> np.ndarray:
        """[windows, frames] powerset class per segmentation frame."""
        n_win = cpu.num_windows(len(audio), self.shift)
        out = []
        for first in range(0, n_win, SEGMENTATION_BATCH):
            count = min(SEGMENTATION_BATCH, n_win - first)
            batch = np.zeros((count, 1, cpu.WINDOW_SAMPLES), np.float32)
            for j in range(count):
                start = (first + j) * self.shift
                chunk = audio[start : start + cpu.WINDOW_SAMPLES]
                batch[j, 0, : len(chunk)] = chunk
            log_probs = self._seg.run(None, {"x": batch})[0]
            out.append(log_probs.argmax(axis=-1).astype(np.int8))
        return np.concatenate(out, axis=0)

    def _embed_one(self, wave: np.ndarray) -> np.ndarray:
        features = titanet_features(wave)[None]
        length = np.array([features.shape[2]], np.int64)
        return self._emb.run(None, {"audio_signal": features, "length": length})[1][0]

    def embed(self, audio: np.ndarray, spans: Sequence[Sequence[tuple[int, int]]]) -> np.ndarray:
        """One embedding per item, each item being sample spans concatenated in order."""
        if not spans:
            return np.zeros((0, EMBEDDING_DIM), np.float32)

        def one(item: Sequence[tuple[int, int]]) -> np.ndarray:
            return self._embed_one(np.concatenate([audio[a:b] for a, b in item]))

        with ThreadPoolExecutor(self.threads) as pool:
            return np.asarray(list(pool.map(one, spans)), np.float32)

    def diarize(self, audio: np.ndarray) -> OnnxResult:
        started = time.monotonic()
        audio = np.asarray(audio, np.float32)
        n_samples = len(audio)
        classes = self.segment(audio)
        act = cpu.activity_from_classes(classes)
        items, spans = cpu.select_items(act, self.shift, n_samples)
        segmented = time.monotonic()
        emb = self.embed(audio, spans)
        embedded = time.monotonic()
        if len(emb):
            tree = cpu.complete_linkage(emb)
            labels = cpu.cut_tree(tree, len(emb), self.threshold)
        else:
            tree = np.zeros((0, 4), np.float32)
            labels = np.zeros(0, np.int64)
        turns = cpu.assemble_turns(
            act,
            items,
            labels,
            n_samples,
            shift=self.shift,
            min_on=self.min_on,
            min_off=self.min_off,
        )
        sidecar = DiarizeSidecar(
            recipe=self.recipe(),
            n_samples=n_samples,
            classes=classes,
            items=np.asarray(items, np.int32).reshape(-1, 2),
            emb=emb.astype(np.float16),
            tree=tree,
        )
        assembled = time.monotonic()
        self._turn_embeddings(audio, turns)
        finished = time.monotonic()
        stats = {
            "seg_s": segmented - started,
            "win_emb_s": embedded - segmented,
            "cluster_asm_s": assembled - embedded,
            "turn_emb_s": finished - assembled,
            "total_s": finished - started,
            "n_embeddings": len(items),
            "n_turns": len(turns),
        }
        return OnnxResult(turns, sidecar, stats)

    def _turn_embeddings(self, audio: np.ndarray, turns: list[dict[str, Any]]) -> None:
        limit = int(MAX_TURN_EMBED_SECONDS * cpu.SAMPLE_RATE)
        targets, spans = [], []
        for turn in turns:
            start = max(0, int(turn["start"] * cpu.SAMPLE_RATE))
            end = min(len(audio), int(turn["end"] * cpu.SAMPLE_RATE))
            if end - start > limit:
                end = start + limit
                turn["embedding_truncated"] = True
            if end - start >= MIN_TURN_SAMPLES:
                targets.append(turn)
                spans.append([(start, end)])
        for turn, values in zip(targets, self.embed(audio, spans), strict=True):
            turn["embedding"] = [float(v) for v in values]

    def recipe(self) -> dict[str, Any]:
        """Everything that determines this engine's output (stored in the sidecar)."""
        return {
            "engine": "onnx",
            "implementation": {"onnxruntime": self.ort_version, "providers": list(self.providers)},
            "segmentation_model": "sherpa-onnx/pyannote-segmentation-3.0",
            "embedding_model": "nemo-titanet-small",
            "embedding_version": embedding_version(),
            "front_end": FRONT_END,
            "window_shift_ratio": self.shift / cpu.WINDOW_SAMPLES,
            "min_duration_on": self.min_on,
            "min_duration_off": self.min_off,
            "clustering": {
                "method": "complete",
                "metric": "euclidean-unit",
                "threshold": self.threshold,
                "cut": cpu.threshold_to_cut(self.threshold),
            },
        }
