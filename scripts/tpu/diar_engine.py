"""``DiarizeEngine`` adapter over :class:`TpuDiarizer` for ``ExternalDiarizeWorker`` (review/73 §6.2).

Loaded by ``citypods.compute.diarize_worker.engine_from_env`` with ``scripts/tpu`` on ``sys.path``
(the TPU modules import each other by bare name).  The models load and compile once, on first use;
the worker then reuses them for every claimed recording.
"""

from __future__ import annotations

from pathlib import Path


class TpuEngine:
    name = "tpu-jax"

    def __init__(self, *, threshold: float | None = None) -> None:
        self._d = None
        self._threshold = threshold

    def _diarizer(self, embedding_model: str):
        if self._d is None:
            from diar_tpu import TpuDiarizer

            from citypods.diarize import (
                _EMBEDDING_RECIPES,
                _ensure_embedding_model,
                _ensure_segmentation_model,
            )

            threshold = (
                self._threshold
                if self._threshold is not None
                else _EMBEDDING_RECIPES[embedding_model]["clustering_threshold"]
            )
            self._d = TpuDiarizer(
                str(_ensure_segmentation_model()),
                str(_ensure_embedding_model(embedding_model)),
                threshold=threshold,
                host_gather=True,
            )
            self._d.warmup()
        return self._d

    def prepare(self, audio_path: Path):
        """The host-side PCM decode, so the worker can run it for upcoming items during a run."""
        from citypods.diarize import _load_waveform

        return _load_waveform(audio_path, 16000)

    def begin(self, audio_path: Path, *, model: str, embedding_model: str, prepared=None):
        """Device phase for one recording; ``finish`` completes it (possibly on another thread)."""
        d = self._diarizer(embedding_model)
        audio = prepared if prepared is not None else self.prepare(audio_path)
        dev, n = d.upload(audio)
        return d, d.begin(dev, n)

    def finish(self, state):
        from citypods.compute.diarize_worker import EngineResult
        from citypods.diarize_cpu import cluster_summary

        d, st = state
        turns, sidecar, stats = d.finish(st)
        self.last_stats = stats
        return EngineResult(
            turns=turns,
            clusters=cluster_summary(turns),
            sidecar=sidecar.to_bytes() if sidecar is not None else None,
        )

    def diarize(self, audio_path: Path, *, model: str, embedding_model: str, prepared=None):
        return self.finish(
            self.begin(audio_path, model=model, embedding_model=embedding_model, prepared=prepared)
        )
