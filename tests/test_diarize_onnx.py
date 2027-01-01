"""The portable ONNX diarizer and the free GitHub worker around it (review/76 §6.4).

The models are faked (CI has no onnxruntime): segmentation says who speaks in each window from
the audio's amplitude, and the embedding model returns one direction per amplitude.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import numpy as np
import pytest

import citypods.compute.diarize_worker as dw
import citypods.compute.external_worker as ew
import citypods.compute.tpu_records as tpu_records
import scripts.compute.diarize_app as app
from citypods import diarize_cpu as cpu
from citypods.compute.external_worker import ExternalWorkerConfig
from citypods.diarize_onnx import OnnxDiarizer, titanet_features
from citypods.diarize_sidecar import DiarizeSidecar, recut
from citypods.storage import LocalStorage

SR = cpu.SAMPLE_RATE


class _Session:
    def __init__(self, path, options, providers):
        self.path = path

    def run(self, _outputs, feed):
        if "x" in feed:  # segmentation: local speaker 1 is active wherever the audio is not silent
            windows = feed["x"][:, 0]
            frames = 589
            step = windows.shape[1] // frames
            loud = np.abs(windows[:, : frames * step]).reshape(len(windows), frames, step)
            classes = (loud.mean(axis=2) > 0.01).astype(int)
            return [np.eye(7, dtype=np.float32)[classes]]
        features = feed["audio_signal"][0]
        # Low tones put their energy in the low mel bands, high tones in the high ones.
        direction = np.zeros(192, np.float32)
        direction[0 if features[:20].mean() > features[40:].mean() else 1] = 1.0
        return [None, direction[None]]


@pytest.fixture
def fake_ort(monkeypatch):
    module = SimpleNamespace(
        __version__="0.0-test",
        SessionOptions=SimpleNamespace,
        InferenceSession=_Session,
        get_available_providers=lambda: ["CPUExecutionProvider"],
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", module)
    return module


def _two_speakers() -> np.ndarray:
    """20 s of a low tone, 5 s of silence, 20 s of a high tone."""
    t = np.arange(20 * SR) / SR
    low = 0.5 * np.sin(2 * np.pi * 200 * t)
    high = 0.5 * np.sin(2 * np.pi * 5000 * t)
    return np.concatenate([low, np.zeros(5 * SR), high]).astype(np.float32)


def _diarizer(**kwargs) -> OnnxDiarizer:
    return OnnxDiarizer("seg.onnx", "emb.onnx", threshold=0.9, threads=2, **kwargs)


def test_features_are_normalised_per_mel_band():
    feats = titanet_features(np.random.default_rng(0).normal(0, 0.1, SR).astype(np.float32))
    assert feats.shape == (80, 98)
    assert np.allclose(feats.mean(axis=1), 0, atol=1e-4)
    assert np.allclose(feats.std(axis=1, ddof=1), 1, atol=1e-3)


def test_diarize_writes_turns_voiceprints_and_a_recuttable_sidecar(fake_ort):
    out = _diarizer().diarize(_two_speakers())

    assert {t["cluster"] for t in out.turns} == {"0", "1"}
    assert all(len(t["embedding"]) == 192 for t in out.turns)
    sidecar = DiarizeSidecar.from_bytes(out.sidecar.to_bytes())
    assert sidecar.recipe["engine"] == "onnx"
    assert sidecar.recipe["clustering"]["threshold"] == 0.9
    assert len(sidecar.tree) == len(sidecar.emb) - 1
    plain = [{k: v for k, v in t.items() if k != "embedding"} for t in out.turns]
    assert recut(sidecar).turns == plain


def test_silence_yields_no_turns(fake_ort):
    out = _diarizer().diarize(np.zeros(25 * SR, np.float32))
    assert out.turns == []
    assert len(out.sidecar.emb) == 0


def test_a_turn_beyond_the_model_limit_is_truncated(fake_ort):
    diarizer = _diarizer()
    turns = [{"start": 0.0, "end": 200.0}, {"start": 1.0, "end": 1.01}]
    diarizer._turn_embeddings(np.ones(201 * SR, np.float32), turns)
    assert turns[0]["embedding_truncated"] is True
    assert "embedding" in turns[0]
    assert "embedding" not in turns[1]  # shorter than one analysis frame


def test_a_missing_provider_fails_instead_of_running_on_the_cpu(fake_ort):
    with pytest.raises(RuntimeError, match="CUDAExecutionProvider"):
        _diarizer(providers=("CUDAExecutionProvider",))


def test_the_default_worker_engine_writes_sidecars(monkeypatch):
    monkeypatch.delenv("CITYPODS_DIARIZE_ENGINE", raising=False)
    assert dw.engine_from_env().name == "onnx"


def test_onnx_engine_refuses_models_the_sidecar_would_misname(tmp_path):
    with pytest.raises(ValueError, match="default models"):
        dw.OnnxEngine().diarize(
            tmp_path / "a.m4a", model="other", embedding_model="nemo-titanet-small"
        )


def _worker(tmp_path, backend):
    return dw.ExternalDiarizeWorker(
        config=ExternalWorkerConfig(
            backend=backend,
            owner=f"{backend}:t",
            max_claims=7,
            work_class="transcript-diarize",
        ),
        site_config={"defaults": {}},
        cities=[],
        state_dir=tmp_path,
        storage=object(),
        engine=dw.OnnxEngine(),
        private_storage=LocalStorage(tmp_path / "private", "https://private.invalid"),
    )


def test_github_runners_are_not_budgeted(tmp_path, monkeypatch):
    worker = _worker(tmp_path, "github-actions")
    policy = worker._budget_policy()
    assert policy.budget.spendable_dollars > 0 and policy.dispatch.max_inflight > 0
    assert worker._estimated_dollars_per_runtime_second(policy) == 0.0
    assert worker._reserve_budget("o", est=0.0, cap=1.0, max_inflight=1, cycle="c") is True
    assert worker._effective_max_claims([object()]) == 7
    assert worker._effective_max_claims([]) == 0


def test_a_paid_backend_keeps_its_budget(tmp_path, monkeypatch):
    worker = _worker(tmp_path, "gcp-tpu")
    assert worker._budget_policy().budget.spendable_dollars == 0
    assert worker._unbudgeted is False


def test_the_worker_deadline_stops_claiming(tmp_path, monkeypatch):
    worker = _worker(tmp_path, "github-actions")
    monkeypatch.delenv(tpu_records.DEADLINE_ENV, raising=False)
    monkeypatch.setenv(tpu_records.WORKER_DEADLINE_ENV, "2000-01-01T00:00:00+00:00")
    assert worker._prefetch_stopped() is True
    monkeypatch.setenv(tpu_records.WORKER_DEADLINE_ENV, "2999-01-01T00:00:00+00:00")
    assert worker._prefetch_stopped() is False


@pytest.mark.parametrize(
    ("summary", "code"),
    [
        ({"completed": 3, "failed": 1}, 0),
        ({"completed": 0, "failed": 2}, 2),
        ({"aborted": "3 consecutive storage failures", "completed": 5}, 2),
        ({}, 0),
    ],
)
def test_app_sets_up_the_run_and_reports_broken_runs(monkeypatch, capsys, summary, code):
    env: dict[str, str] = {}
    monkeypatch.setattr(app.os, "environ", env)
    monkeypatch.setattr(ew, "run_worker", lambda *, backend: {**summary, "backend": backend})

    assert app.main(["--max-claims", "9"]) == code
    assert env["CITYPODS_WORKER_WORK_CLASS"] == "transcript-diarize"
    assert env["CITYPODS_DIARIZE_ENGINE"] == "onnx"
    assert env["CITYPODS_WORKER_MAX_CLAIMS"] == "9"
    assert env["CITYPODS_WORKER_DEADLINE"]
    assert json.loads(capsys.readouterr().out)["backend"] == "github-actions"
