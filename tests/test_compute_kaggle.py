"""Control-plane primitives for the Kaggle T4 x2 backend (review/73 §4.3)."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest

from citypods.compute import kaggle as kg
from citypods.storage import CASConflict
from citypods.storage.routing import COORDINATION_PREFIXES, assert_coordination_prefixes_ephemeral
from tests._cas_fake import MemCAS


def _run(run_id="run-abcdef", **overrides) -> kg.KaggleRun:
    item = kg.KaggleRunItem(
        source_key="austin",
        uid="ep-1",
        audio_url="https://audio.example/a.m4a",
        duration_s=7200.0,
        recipe="abc123def456",
        key_vtt="transcripts/austin/ep-1-asr-abc123def456.vtt",
        key_words="transcripts/austin/ep-1-asr-abc123def456.words.json",
    )
    base = dict(
        run_id=run_id,
        sha="deadbeef",
        owner=f"kaggle:{run_id}",
        created_at="2026-12-19T00:00:00+00:00",
        deadline_at="2026-12-19T06:00:00+00:00",
        stop_new_items_at="2026-12-19T05:30:00+00:00",
        wall_budget_s=21600.0,
        items=[item],
    )
    base.update(overrides)
    return kg.KaggleRun(**base)


def test_token_matches_the_literal_vector_the_worker_asserts():
    # The same literal is asserted by workers/kaggle-ingest/test/index.test.js.
    assert kg.mint_token("secret", "run-abcdef", 1_800_003_600) == (
        "v1.1800003600.ae8c1d3b9963ef864249187e60f3743d231620390a2ccd86cb85d40e9fc468a6"
    )
    assert kg.mint_token("secret", "run-abcdeg", 1_800_003_600) != kg.mint_token(
        "secret", "run-abcdef", 1_800_003_600
    )


def test_staging_keys_match_the_worker_layout():
    assert kg.manifest_key("run-1") == "kaggle-runs/run-1/manifest.json"
    assert kg.staging_key("run-1", "ep", "words") == "kaggle-runs/run-1/ep.words.json"
    assert kg.staging_key("run-1", "ep", "vtt") == "kaggle-runs/run-1/ep.vtt"
    assert kg.staging_key("run-1", "_run", "receipt") == "kaggle-runs/run-1/_run.receipt.json"
    with pytest.raises(ValueError):
        kg.staging_key("run-1", "ep", "audio")


def test_new_r2_prefixes_are_declared_ephemeral_and_routed():
    assert "state/kaggle_runs.json" in COORDINATION_PREFIXES
    assert "kaggle-runs/" in COORDINATION_PREFIXES
    assert_coordination_prefixes_ephemeral()


def test_run_round_trips_and_unknown_status_becomes_error():
    run = _run()
    again = kg.KaggleRun.from_dict(run.to_dict())
    assert again == run and again.active
    broken = kg.KaggleRun.from_dict(dict(run.to_dict(), status="bogus", extra_field=1))
    assert broken.status == "error" and not broken.active


def test_run_ledger_cas_create_update_and_conflict_retry():
    store = MemCAS()
    kg.mutate_runs(store, lambda runs: runs.update({"run-abcdef": _run()}))
    assert set(kg.load_runs(store)) == {"run-abcdef"}

    def advance(runs):
        runs["run-abcdef"].status = "pushed"

    kg.mutate_runs(store, advance)
    assert kg.load_runs(store)["run-abcdef"].status == "pushed"

    real = store.put_cas
    state = {"n": 0}

    def conflict_once(*args, **kwargs):
        state["n"] += 1
        if state["n"] == 1:
            raise CASConflict("x")
        return real(*args, **kwargs)

    store.put_cas = conflict_once
    kg.mutate_runs(
        store,
        lambda runs: runs["run-abcdef"].__setattr__("status", "running"),
        sleep=lambda s: None,
    )
    assert state["n"] == 2
    assert kg.load_runs(store)["run-abcdef"].status == "running"


def test_corrupt_ledger_is_empty_but_replaceable():
    store = MemCAS()
    store.seed(kg.RUN_LEDGER_KEY, b"{not json")
    assert kg.load_runs(store) == {}
    kg.mutate_runs(store, lambda runs: runs.update({"run-abcdef": _run()}))
    assert set(kg.load_runs(store)) == {"run-abcdef"}


QUOTA_JSON = json.dumps(
    [
        {
            "resource": "GPU",
            "used": "12.50h",
            "remaining": "17.50h",
            "total": "30.00h",
            "refreshAt": "2026-12-19T00:00:00+00:00",
        },
        {
            "resource": "TPU",
            "used": "0.00h",
            "remaining": "20.00h",
            "total": "20.00h",
            "refreshAt": "2026-12-19T00:00:00+00:00",
        },
    ]
)


def test_parse_quota_reads_the_gpu_row_only():
    quota = kg.parse_quota(QUOTA_JSON)
    assert quota == kg.QuotaSnapshot(45000.0, 63000.0, 108000.0, "2026-12-19T00:00:00+00:00")
    assert kg.parse_quota("not json") is None
    assert (
        kg.parse_quota(
            json.dumps([{"resource": "TPU", "used": "1h", "remaining": "1h", "total": "2h"}])
        )
        is None
    )
    assert (
        kg.parse_quota(
            json.dumps([{"resource": "GPU", "used": "?", "remaining": "1h", "total": "2h"}])
        )
        is None
    )


def test_spendable_is_the_tighter_of_ledger_and_kaggle_quota():
    quota = kg.QuotaSnapshot(0.0, 36000.0, 108000.0)
    assert (
        kg.spendable_seconds(ledger_spendable_seconds=100000, quota=quota, reserve_seconds=7200)
        == 28800
    )
    assert (
        kg.spendable_seconds(ledger_spendable_seconds=10000, quota=quota, reserve_seconds=7200)
        == 10000
    )
    assert (
        kg.spendable_seconds(ledger_spendable_seconds=10000, quota=None, reserve_seconds=7200)
        == 10000
    )
    assert kg.spendable_seconds(ledger_spendable_seconds=-5, quota=None, reserve_seconds=0) == 0
    low = kg.QuotaSnapshot(0.0, 3600.0, 108000.0)
    assert (
        kg.spendable_seconds(ledger_spendable_seconds=10000, quota=low, reserve_seconds=7200) == 0
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        ('u/k has status "KernelWorkerStatus.RUNNING"', "running"),
        ('u/k has status "KernelWorkerStatus.COMPLETE"', "complete"),
        ('u/k has status "KernelWorkerStatus.ERROR"\nFailure message: "x"', "error"),
        ('u/k has status "KernelWorkerStatus.QUEUED"', "queued"),
        ('u/k has status "KernelWorkerStatus.CANCEL_ACKNOWLEDGED"', "cancelled"),
        # The kernel slug and the failure text may contain status words of their own.
        ('u/complete-archive has status "KernelWorkerStatus.RUNNING"', "running"),
        ('u/error-probe has status "KernelWorkerStatus.QUEUED"', "queued"),
        (
            'u/k has status "KernelWorkerStatus.RUNNING"\nFailure message: "complete error"',
            "running",
        ),
        ("???", "unknown"),
    ],
)
def test_parse_status(text, expected):
    assert kg.parse_status(text) == expected


def _completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_cli_builds_the_expected_commands_and_reads_results(tmp_path):
    calls: list[list[str]] = []

    def runner(args):
        calls.append(list(args))
        return _completed(QUOTA_JSON if args[1] == "quota" else 'x has status "COMPLETE"')

    cli = kg.KaggleCli(runner)
    assert cli.quota().remaining_seconds == 63000.0
    cli.push(tmp_path, timeout_seconds=22800)
    assert cli.status("u/k") == "complete"
    cli.output("u/k", tmp_path)
    assert calls[0] == ["kaggle", "quota", "--format", "json"]
    assert calls[1] == [
        "kaggle",
        "kernels",
        "push",
        "-p",
        str(tmp_path),
        "-t",
        "22800",
        "--accelerator",
        "NvidiaTeslaT4",
    ]
    assert calls[2] == ["kaggle", "kernels", "status", "u/k"]
    assert calls[3] == ["kaggle", "kernels", "output", "u/k", "-p", str(tmp_path)]


def test_cli_failure_raises_but_quota_degrades_to_none():
    cli = kg.KaggleCli(lambda args: _completed(returncode=1, stderr="403 Forbidden"))
    assert cli.quota() is None
    with pytest.raises(kg.KaggleCliError, match="403"):
        cli.status("u/k")


def test_kernel_dir_is_a_private_gpu_script_with_the_t4x2_accelerator(tmp_path):
    template = "MANIFEST = '__CITYPODS_MANIFEST_B64__'\n"
    manifest = kg.build_manifest(
        _run(),
        model_repo="org/model",
        model_revision="rev1",
        constraints_sha256="c0ffee",
        audio_origins=["https://audio.example", "https://audio.example"],
        asr={"batch_size": 8, "compute_type": "int8"},
    )
    assert "token" not in json.dumps(manifest)  # the R2 copy carries no secret
    script = kg.embed_manifest(
        template, manifest, ingest_url="https://ingest.example/", token="v1.1.aa"
    )
    assert "__CITYPODS_MANIFEST_B64__" not in script and "v1.1.aa" not in script  # base64 only
    payload = json.loads(base64.b64decode(script.split("'")[1]))
    assert payload["ingest"] == {"url": "https://ingest.example", "token": "v1.1.aa"}
    assert payload["items"][0]["uid"] == "ep-1" and "key_vtt" not in payload["items"][0]
    assert payload["audio_origins"] == ["https://audio.example"]
    assert payload["items"][0]["compute_type"] == "int8" and payload["wall_budget_s"] == 21600.0

    meta_path = kg.write_kernel_dir(
        tmp_path / "k", kernel_id="user/citypods-asr", title="citypods asr", script_source=script
    )
    meta = json.loads(Path(meta_path).read_text())
    assert meta["is_private"] == "true" and meta["enable_gpu"] == "true"
    assert meta["enable_internet"] == "true" and meta["machine_shape"] == "NvidiaTeslaT4"
    assert meta["kernel_type"] == "script" and meta["code_file"] == "run.py"
    assert (tmp_path / "k" / "run.py").read_text() == script

    with pytest.raises(ValueError):
        kg.embed_manifest("no placeholder", manifest, ingest_url="u", token="t")


def test_cli_timeout_is_a_cli_error_and_quota_still_degrades():
    def hang(args):
        raise subprocess.TimeoutExpired(args, 300)

    cli = kg.KaggleCli(hang)
    assert cli.quota() is None
    with pytest.raises(kg.KaggleCliError, match="timed out"):
        cli.push(Path("."), timeout_seconds=60)
    with pytest.raises(kg.KaggleCliError, match="timed out"):
        cli.status("u/k")
