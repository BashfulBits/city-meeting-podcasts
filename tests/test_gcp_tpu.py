from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.compute import gcp_batch, gcp_tpu, gcp_tpu_app


def test_vm_spec_is_spot_v5e_with_private_b2_and_diarize_env():
    spec = gcp_tpu.vm_spec()
    assert spec["accelerator_type"] == "v5litepod-1"
    assert spec["provisioning_model"] == "SPOT"
    assert spec["environment"]["CITYPODS_WORKER_WORK_CLASS"] == "transcript-diarize"
    assert spec["environment"]["CITYPODS_DIARIZE_ENGINE"] == "tpu-jax"
    assert set(gcp_batch.SECRETS) < set(gcp_tpu.SECRETS)
    assert {"B2_PRIVATE_KEY_ID", "B2_PRIVATE_APP_KEY", "B2_PRIVATE_BUCKET"} <= set(spec["secrets"])
    assert "B2_PRIVATE_ENDPOINT" in spec["optional_secrets"]


def test_steps_print_only_without_yes(monkeypatch, capsys):
    def forbidden(*a, **k):
        raise AssertionError("a dry run must not execute anything")

    monkeypatch.setattr(gcp_tpu.subprocess, "run", forbidden)
    for step in ("spec", "setup", "secrets", "create", "run", "delete"):
        assert gcp_tpu.main([step]) == 0
    out = capsys.readouterr().out
    assert "tpu-vm create" in out
    assert "tpu-vm ssh" in out
    assert "tpu-vm delete" in out


def test_create_falls_back_across_zones(monkeypatch):
    attempted: list[str] = []

    def fake_run(cmd, check, text):
        zone = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--zone="))
        attempted.append(zone)
        if zone != "us-east1-d":
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(gcp_tpu.subprocess, "run", fake_run)
    picked = gcp_tpu.create(
        "vm-1",
        ("us-east1-c", "us-east1-d", "us-central1-a"),
        runtime_version="v2-alpha-tpuv5-lite",
        yes=True,
    )
    assert picked == "us-east1-d"
    assert attempted == ["us-east1-c", "us-east1-d"]


def test_remote_run_command_fetches_secrets_and_quotes_paths():
    cmd = gcp_tpu.remote_run_command(
        repo_dir="~/city-meeting-podcasts",
        vm_name="vm-1",
        task_index=2,
        jax_cache_dir="$HOME/jaxcache",
        include_optional_endpoint=True,
    )
    assert "set +x" in cmd
    for name in (*gcp_tpu.SECRETS, *gcp_tpu.OPTIONAL_SECRETS):
        assert f'export {name}="$(gcloud secrets versions access latest' in cmd
    assert 'cd "$HOME/"city-meeting-podcasts' in cmd
    assert 'export JAX_COMPILATION_CACHE_DIR="$HOME/"jaxcache' in cmd
    assert "export CITYPODS_PROVIDER_RUN_ID=vm-1-2" in cmd
    assert cmd.endswith('exec "$HOME/"venv/bin/python -m scripts.compute.gcp_tpu_app')


def test_task_count_is_bounded():
    with pytest.raises(SystemExit):
        gcp_tpu.main(["run", "--tasks", "101"])


def test_gcp_tpu_app_checks_tpu_device_and_propagates_abort(monkeypatch):
    monkeypatch.setitem(sys.modules, "jax", SimpleNamespace(devices=lambda kind: []))
    assert gcp_tpu_app.main() == 1

    monkeypatch.setitem(sys.modules, "jax", SimpleNamespace(devices=lambda kind: ["tpu0"]))
    keys = ("CITYPODS_WORKER_WORK_CLASS", "CITYPODS_DIARIZE_ENGINE", "CITYPODS_PROVIDER_RUN_ID")
    saved = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)

        import citypods.compute.external_worker as ew

        calls: list[str] = []
        outcomes = [{"aborted": True}, {"aborted": False}]

        def fake_run_worker(*, backend):
            assert os.environ["CITYPODS_WORKER_WORK_CLASS"] == "transcript-diarize"
            assert os.environ["CITYPODS_DIARIZE_ENGINE"] == "tpu-jax"
            calls.append(backend)
            return outcomes.pop(0)

        monkeypatch.setattr(ew, "run_worker", fake_run_worker)
        assert gcp_tpu_app.main() == 2
        assert gcp_tpu_app.main() == 0
        assert calls == ["gcp-tpu", "gcp-tpu"]
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_tpu_engine_uses_ffmpeg_loader_and_respects_zero_threshold(monkeypatch, tmp_path):
    tpu_dir = str(Path(__file__).resolve().parents[1] / "scripts" / "tpu")
    if tpu_dir not in sys.path:
        sys.path.insert(0, tpu_dir)
    import diar_engine

    seen: dict = {}

    class _FakeSidecar:
        def to_bytes(self):
            return b"npz-bytes"

    class _FakeDiarizer:
        def __init__(self, seg, emb, *, threshold, host_gather):
            seen["threshold"] = threshold
            seen["host_gather"] = host_gather
            self.last_sidecar = _FakeSidecar()

        def warmup(self):
            seen["warmed"] = True

        def upload(self, audio):
            seen["audio_len"] = len(audio)
            return ("dev", len(audio))

        def begin(self, dev, n):
            seen["began"] = (dev, n)
            return {"dev": dev, "n": n}

        def finish(self, state, *, turn_embeddings=True):
            seen["finished"] = state
            turns = [{"start": 0.0, "end": 1.5, "cluster": "0", "overlap": False}]
            return turns, self.last_sidecar, {}

    import citypods.diarize as diarize_mod

    monkeypatch.setitem(sys.modules, "diar_tpu", SimpleNamespace(TpuDiarizer=_FakeDiarizer))
    monkeypatch.setattr(diarize_mod, "_ensure_segmentation_model", lambda: tmp_path / "seg.onnx")
    monkeypatch.setattr(diarize_mod, "_ensure_embedding_model", lambda _n: tmp_path / "emb.onnx")
    monkeypatch.setattr(diarize_mod, "_load_waveform", lambda _p, sr: [0.0] * 16000)

    eng = diar_engine.TpuEngine(threshold=0.0)
    res = eng.diarize(tmp_path / "a.m4a", model="m", embedding_model="e")

    assert seen["threshold"] == 0.0
    assert seen["host_gather"] is True and seen["warmed"] is True
    assert seen["audio_len"] == 16000
    assert seen["began"] == ("dev", 16000) and seen["finished"]["n"] == 16000
    assert res.sidecar == b"npz-bytes"
    assert res.clusters and res.clusters[0]["cluster"] == "0"


def test_every_work_class_loads_the_public_write_key():
    kwargs = {"repo_dir": "~/r", "vm_name": "vm", "task_index": 0}
    asr = gcp_tpu.remote_run_command(work_class="transcript-asr", **kwargs)
    diar = gcp_tpu.remote_run_command(**kwargs)
    assert 'export B2_KEY_ID="$(gcloud secrets versions access latest' in asr
    assert "--secret=citypods-diarize-B2_PUBLIC_WRITE_KEY_ID " in asr
    assert "--secret=citypods-diarize-B2_PUBLIC_WRITE_APP_KEY " in asr
    assert "export CITYPODS_ASR_ENGINE=tpu-jax" in asr
    # Record commits go to the public bucket, so diarization needs it too.
    assert "--secret=citypods-diarize-B2_PUBLIC_WRITE_KEY_ID " in diar
    assert "--secret=citypods-diarize-B2_KEY_ID " not in diar


def test_gcp_tpu_app_refuses_transcription_until_the_class_is_listed(monkeypatch, capsys):
    import citypods.compute.external_worker as ew

    monkeypatch.setitem(sys.modules, "jax", SimpleNamespace(devices=lambda kind: ["tpu0"]))
    monkeypatch.setenv("CITYPODS_WORKER_WORK_CLASS", "transcript-asr")
    monkeypatch.setenv("CITYPODS_ASR_ENGINE", "tpu-jax")
    monkeypatch.setattr(ew, "run_worker", lambda **k: {"aborted": False})
    monkeypatch.setattr(gcp_tpu_app, "_enabled_tasks", lambda: {"transcript-diarize"})
    assert gcp_tpu_app.main() == 1
    assert "not listed" in capsys.readouterr().out
    monkeypatch.setattr(gcp_tpu_app, "_enabled_tasks", lambda: {"transcript-asr"})
    assert gcp_tpu_app.main() == 0


def test_run_command_sets_the_paths_the_vm_needs_and_an_optional_claim_cap():
    kwargs = {"repo_dir": "~/r", "vm_name": "vm", "task_index": 0, "work_class": "transcript-asr"}
    plain = gcp_tpu.remote_run_command(**kwargs)
    assert 'export PATH="$PATH:/snap/bin"' in plain
    assert 'export PYTHONPATH="$HOME/"wj' in plain
    assert "CITYPODS_WORKER_MAX_CLAIMS" not in plain
    assert plain.index("/snap/bin") < plain.index("gcloud secrets")
    capped = gcp_tpu.remote_run_command(max_claims=3, **kwargs)
    assert "export CITYPODS_WORKER_MAX_CLAIMS=3" in capped
    # The shared prefetch defaults overrun the VM's memory on long recordings.
    assert (
        "export CITYPODS_ASR_PREFETCH=2" in plain and "export CITYPODS_ASR_PREFETCH_GB=3" in plain
    )


def test_run_rejects_a_claim_cap_below_one():
    with pytest.raises(SystemExit):
        gcp_tpu.main(["run", "--max-claims", "0"])


def test_provision_ships_committed_code_and_runs_the_pinned_setup(capsys):
    gcp_tpu.main(["provision", "--name", "vm", "--zone", "z"])
    out = capsys.readouterr().out
    assert "git -C" in out and "archive" in out and "HEAD citypods scripts config" in out
    assert "tpu-vm scp" in out and "tpu_vm_setup.sh" in out
    assert "bash ~/tpu_vm_setup.sh ~/citypods-src.tar.gz" in out
    setup = gcp_tpu.SETUP_SCRIPT.read_text()
    assert "WHISPER_JAX_COMMIT=e2bf707deb8c54af1ed8f17238142aadd3cfb2a3" in setup
    assert "setup.py is never run" in setup
