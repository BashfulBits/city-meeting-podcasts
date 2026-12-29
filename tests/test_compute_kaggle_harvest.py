"""Kaggle harvester: verify, promote, adopt, settle (review/73 §4.3)."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from citypods.asr import HF_PREFERRED_REVISION
from citypods.compute import kaggle as kg
from citypods.compute import kaggle_dispatch as kd
from citypods.compute import kaggle_harvest as kh
from citypods.compute.budget import load_budget_cas, reserve_if_available
from citypods.compute.external_worker import ExternalTranscribeWorker, ExternalWorkerConfig
from citypods.ops import work_leases
from tests._cas_fake import MemStorage

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
SHA = "deadbeef"
EXPECTED = {"faster_whisper": "1.2.1", "ctranslate2": "4.6.0"}
SITE = {
    "defaults": {
        "compute_backends": {
            "kaggle": {
                "budget": {"cycle": "weekly", "weekly_units": 108000, "reserve_units": 0},
                "dispatch": {"max_inflight": 2, "lease_ttl_seconds": 10800},
            }
        }
    }
}
WORDS = json.dumps({"segments": [{"words": [{"word": "hi", "start": 0.0, "end": 0.5}]}]}).encode()
VTT = b"WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n"


class _Worker(ExternalTranscribeWorker):
    """Real lease/budget/flush wiring; the record machinery is faked and logged in order."""

    def __init__(self, storage):
        super().__init__(
            config=ExternalWorkerConfig(backend="kaggle", owner="kaggle:test"),
            site_config=SITE,
            cities=[],
            state_dir=Path("."),
            storage=storage,
        )
        self.log: list[tuple] = []
        self.fail_flush = False
        self.audio_urls: dict[str, str] = {}

    def _episode_for(self, item):
        ep = SimpleNamespace(
            hosted_audio_url=self.audio_urls.get(
                item.episode_uid, f"https://audio.example/{item.episode_uid}.m4a"
            ),
            transcript_invalid_words_attempts=0,
            transcript_invalid_words_last_attempt=None,
            transcript_timeout_attempts=0,
            transcript_timeout_last_attempt=None,
        )
        return None, ep, {}

    def _run_transcribe_item(self, item, tracker, **kwargs):
        self.log.append(("adopt", item.episode_uid, kwargs.get("allow_adopt")))
        return True

    def _flush_pending_transcripts(self, **kwargs):
        if self.fail_flush:
            raise RuntimeError("flush failed")
        self.log.append(("flush",))
        self._pending_lease_settles.extend(
            (src, uid) for (src, uid) in list(self._claim_owner_by_uid)
        )

    def _settle_claims_done(self):
        self.log.append(("settle",))
        super()._settle_claims_done()

    def _quarantine_media_decode(self, item, exc, *, error="decode", strict=False):
        self.log.append(("quarantine", item.episode_uid, error))
        assert strict is True

    def _push_owned_transcript_record(self, item, ep, records, *, ref_uid):
        self.log.append(
            (
                "push",
                item.episode_uid,
                ep.transcript_timeout_attempts,
                ep.transcript_invalid_words_attempts,
            )
        )


def _item(uid: str) -> kg.KaggleRunItem:
    return kg.KaggleRunItem(
        source_key="austin",
        uid=uid,
        audio_url=f"https://audio.example/{uid}.m4a",
        duration_s=3600.0,
        recipe=f"r-{uid}",
        key_vtt=f"transcripts/austin/{uid}-asr-r-{uid}.vtt",
        key_words=f"transcripts/austin/{uid}-asr-r-{uid}.words.json",
    )


def _receipt(run, uid, **overrides):
    base = {
        "run_id": run.run_id,
        "uid": uid,
        "status": "ok",
        "sha256_words": hashlib.sha256(WORDS).hexdigest(),
        "sha256_vtt": hashlib.sha256(VTT).hexdigest(),
        "bytes_words": len(WORDS),
        "bytes_vtt": len(VTT),
        "versions": {"citypods_sha": SHA, **EXPECTED},
        "model_rev": HF_PREFERRED_REVISION,
    }
    base.update(overrides)
    return base


def _setup(uids=("a", "b"), *, status="running", created=NOW - timedelta(hours=1)):
    store = MemStorage()
    worker = _Worker(store)
    run = kg.KaggleRun(
        run_id="run-abcdef",
        sha=SHA,
        owner="kaggle:run-abcdef",
        created_at=created.isoformat(),
        deadline_at=(created + timedelta(hours=24)).isoformat(),
        stop_new_items_at=(created + timedelta(hours=23)).isoformat(),
        wall_budget_s=7200.0,
        status=status,
        kernel_ref="user/citypods-asr",
        items=[_item(u) for u in uids],
    )
    kg.mutate_runs(store, lambda runs: runs.update({run.run_id: run}))
    for item in run.items:
        work_leases.claim(
            store, item.source_key, item.uid, owner=run.owner, ttl_seconds=3600, update_index=True
        )
    cycle = "2026-12-19"
    assert reserve_if_available(
        store, run.owner, "kaggle", est=7200.0, cap=100000, max_inflight=2, cycle=cycle
    )
    return store, worker, run


def _stage(store, run, uid, *, receipt=None, words=WORDS, vtt=VTT):
    if words is not None:
        store.seed(kg.staging_key(run.run_id, uid, "words"), words)
    if vtt is not None:
        store.seed(kg.staging_key(run.run_id, uid, "vtt"), vtt)
    if receipt is not False:
        body = json.dumps(receipt if receipt is not None else _receipt(run, uid)).encode()
        store.seed(kg.staging_key(run.run_id, uid, "receipt"), body)


def _cli(state="complete", *, output=None):
    calls = []

    def runner(args):
        calls.append(list(args))
        if args[1:3] == ["kernels", "status"]:
            return subprocess.CompletedProcess(
                [], 0, f'x has status "KernelWorkerStatus.{state}"', ""
            )
        if args[1:3] == ["kernels", "output"] and output:
            output(Path(args[args.index("-p") + 1]))
        return subprocess.CompletedProcess([], 0, "", "")

    return kg.KaggleCli(runner), calls


def _harvest(worker, cli, **kw):
    return kh.harvest(worker, cli, expected_versions=EXPECTED, now=NOW, **kw)


def _lease(store, uid):
    return work_leases.read_lease(store, "austin", uid)[0]


def test_ok_receipt_is_verified_promoted_adopted_then_settled_in_order():
    store, worker, run = _setup(("a",))
    _stage(store, run, "a")

    summary = _harvest(worker, _cli("complete")[0])

    assert summary.adopted == 1 and summary.harvested_runs == 1 and not summary.errors
    assert store.objs[_item("a").key_words] == WORDS and store.objs[_item("a").key_vtt] == VTT
    assert worker.log == [("adopt", "a", True), ("flush",), ("settle",)]
    assert _lease(store, "a").state == "done"
    stored = kg.load_runs(store)[run.run_id]
    assert stored.status == "harvested" and stored.outcomes == {"a": "adopted"}
    budget, _ = load_budget_cas(store)
    assert budget.current_ledger("kaggle", cycle="2026-12-19").inflight_count == 0


def test_running_kernel_keeps_pending_items_leased_and_renewed():
    store, worker, run = _setup(("a", "b"))
    _stage(store, run, "a")
    before = _lease(store, "b").lease_expiry

    summary = _harvest(worker, _cli("running")[0])

    assert summary.adopted == 1 and summary.pending == 1 and summary.harvested_runs == 0
    stored = kg.load_runs(store)[run.run_id]
    assert stored.status == "running" and stored.outcomes == {"a": "adopted"}
    assert _lease(store, "b").state == "leased" and _lease(store, "b").lease_expiry > before


def test_a_completed_kernel_abandons_items_that_never_reported_without_failure_counts():
    store, worker, run = _setup(("a", "b"))
    _stage(store, run, "a")

    summary = _harvest(worker, _cli("complete")[0])

    assert summary.abandoned == 1 and summary.harvested_runs == 1
    lease = _lease(store, "b")
    assert lease.state == "queued" and lease.owner == ""
    assert not any(entry[0] in ("quarantine", "push") for entry in worker.log)


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (lambda r: {**r, "run_id": "other-run"}, "identity-mismatch"),
        (lambda r: {**r, "uid": "zzz"}, "identity-mismatch"),
        (lambda r: {**r, "versions": {**r["versions"], "citypods_sha": "cafe"}}, "provenance"),
        (lambda r: {**r, "model_rev": "old"}, "provenance"),
        (
            lambda r: {**r, "versions": {**r["versions"], "ctranslate2": "4.5.0"}},
            "version-mismatch",
        ),
        (lambda r: {k: v for k, v in r.items() if k != "versions"}, "versions-missing"),
        (lambda r: {**r, "status": "weird"}, "status-invalid"),
        (lambda r: {**r, "sha256_vtt": "nothex"}, "sha256_vtt-invalid"),
        (lambda r: {**r, "bytes_words": 0}, "bytes_words-invalid"),
    ],
)
def test_untrusted_receipts_are_rejected_and_requeued_never_adopted(mutate, reason):
    store, worker, run = _setup(("a",))
    _stage(store, run, "a", receipt=mutate(_receipt(run, "a")))

    summary = _harvest(worker, _cli("complete")[0])

    assert summary.rejected == 1 and summary.adopted == 0
    assert kg.load_runs(store)[run.run_id].outcomes["a"].startswith("rejected:")
    assert reason in kg.load_runs(store)[run.run_id].outcomes["a"]
    assert ("adopt", "a", True) not in worker.log
    assert _lease(store, "a").state == "queued"
    assert _item("a").key_vtt not in store.objs  # nothing promoted


@pytest.mark.parametrize(
    "words, vtt, outcome",
    [
        (WORDS + b"x", VTT, "rejected:checksum"),
        (WORDS, VTT + b"x", "rejected:checksum"),
        # Same length, different bytes: only the SHA-256 can catch these.
        (WORDS.replace(b"hi", b"ho"), VTT, "rejected:checksum"),
        (WORDS, VTT.replace(b"hi", b"ho"), "rejected:checksum"),
        (None, VTT, "rejected:artifact-missing"),
        (WORDS, None, "rejected:artifact-missing"),
    ],
)
def test_corrupt_or_missing_artifacts_are_rejected(words, vtt, outcome):
    store, worker, run = _setup(("a",))
    _stage(store, run, "a", words=words, vtt=vtt)
    _harvest(worker, _cli("complete")[0])
    assert kg.load_runs(store)[run.run_id].outcomes["a"] == outcome
    assert _item("a").key_vtt not in store.objs and _lease(store, "a").state == "queued"


def test_a_valid_empty_sidecar_quarantines_as_no_speech():
    store, worker, run = _setup(("a",))
    empty = b'{"segments": []}'
    receipt = _receipt(
        run,
        "a",
        sha256_words=hashlib.sha256(empty).hexdigest(),
        bytes_words=len(empty),
    )
    _stage(store, run, "a", receipt=receipt, words=empty)

    _harvest(worker, _cli("complete")[0])

    assert kg.load_runs(store)[run.run_id].outcomes["a"] == "failed:no-speech"
    assert ("quarantine", "a", "no-speech") in worker.log
    assert _item("a").key_vtt not in store.objs and _lease(store, "a").state == "queued"


def test_no_speech_does_not_quarantine_replacement_audio():
    store, worker, run = _setup(("a",))
    worker.audio_urls["a"] = "https://audio.example/a-replaced.m4a"
    empty = b'{"segments": []}'
    receipt = _receipt(
        run,
        "a",
        sha256_words=hashlib.sha256(empty).hexdigest(),
        bytes_words=len(empty),
    )
    _stage(store, run, "a", receipt=receipt, words=empty)

    _harvest(worker, _cli("complete")[0])

    assert kg.load_runs(store)[run.run_id].outcomes["a"] == "failed:no-speech"
    assert not any(entry[0] == "quarantine" for entry in worker.log)
    assert _lease(store, "a").state == "queued"


def test_a_malformed_sidecar_counts_as_invalid_words_and_backs_off():
    store, worker, run = _setup(("a",))
    bad = b'{"segments": [{"words": [{"w": "hi", "s": 1, "e": 1}]}]}'
    receipt = _receipt(
        run,
        "a",
        sha256_words=hashlib.sha256(bad).hexdigest(),
        bytes_words=len(bad),
    )
    _stage(store, run, "a", receipt=receipt, words=bad)

    _harvest(worker, _cli("complete")[0])

    assert kg.load_runs(store)[run.run_id].outcomes["a"] == "failed:invalid-words"
    assert ("push", "a", 0, 1) in worker.log
    assert _item("a").key_vtt not in store.objs and _lease(store, "a").state == "queued"


@pytest.mark.parametrize(
    "reason, expected_log",
    [
        ("decode-error", ("quarantine", "a", "decode")),
        ("no-speech", ("quarantine", "a", "no-speech")),
        ("oom", ("push", "a", 1, 0)),
        ("timeout", ("push", "a", 1, 0)),
        ("invalid-words", ("push", "a", 0, 1)),
    ],
)
def test_failed_receipts_map_to_the_existing_backoff_state(reason, expected_log):
    store, worker, run = _setup(("a",))
    _stage(
        store,
        run,
        "a",
        receipt=_receipt(run, "a", status="failed", reason=reason),
        words=None,
        vtt=None,
    )

    summary = _harvest(worker, _cli("complete")[0])

    assert summary.failed == 1
    assert kg.load_runs(store)[run.run_id].outcomes["a"] == f"failed:{reason}"
    assert expected_log in worker.log
    assert _lease(store, "a").state == "queued"  # requeued, not terminally failed


def test_unknown_failure_reason_requeues_without_backoff():
    store, worker, run = _setup(("a",))
    _stage(
        store,
        run,
        "a",
        receipt=_receipt(run, "a", status="failed", reason="???"),
        words=None,
        vtt=None,
    )
    _harvest(worker, _cli("complete")[0])
    assert kg.load_runs(store)[run.run_id].outcomes["a"] == "failed:unknown"
    assert not any(entry[0] in ("quarantine", "push") for entry in worker.log)


def test_existing_final_objects_are_not_overwritten():
    store, worker, run = _setup(("a",))
    store.seed(_item("a").key_vtt, b"already there")
    store.seed(_item("a").key_words, b"already there too")
    _stage(store, run, "a")

    _harvest(worker, _cli("complete")[0])

    assert store.objs[_item("a").key_vtt] == b"already there"
    assert kg.load_runs(store)[run.run_id].outcomes["a"] == "adopted"


def test_a_failed_record_flush_persists_nothing_and_is_reported():
    store, worker, run = _setup(("a",))
    _stage(store, run, "a")
    worker.fail_flush = True

    summary = _harvest(worker, _cli("complete")[0])

    assert summary.errors and "flush failed" in summary.errors[0]
    stored = kg.load_runs(store)[run.run_id]
    assert stored.outcomes == {} and stored.status == "running"
    assert _lease(store, "a").state == "leased"  # still ours; the next harvest retries


def test_spool_tar_covers_items_the_worker_never_received():
    store, worker, run = _setup(("a", "b"))
    _stage(store, run, "a")
    store.seed(
        kg.staging_key(run.run_id, kg.RUN_UID, "receipt"),
        json.dumps({"run_id": run.run_id, "wall_s": 5000, "unsent": ["b"]}).encode(),
    )

    def write_spool(folder: Path) -> None:
        with tarfile.open(folder / "spool.tar", "w") as tar:
            for name, data in (
                ("b.words.json", WORDS),
                ("b.vtt", VTT),
                ("b.receipt.json", json.dumps(_receipt(run, "b")).encode()),
                ("../evil.vtt", b"x"),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))

    cli, calls = _cli("complete", output=write_spool)
    summary = _harvest(worker, cli)

    assert summary.adopted == 2 and summary.harvested_runs == 1
    assert any(c[1:3] == ["kernels", "output"] for c in calls)
    assert store.objs[_item("b").key_vtt] == VTT


def test_the_spool_is_not_fetched_unless_the_summary_reports_unsent_items():
    store, worker, run = _setup(("a",))
    _stage(store, run, "a")
    cli, calls = _cli("complete")
    _harvest(worker, cli)
    assert not any(c[1:3] == ["kernels", "output"] for c in calls)


def test_quota_is_settled_from_the_kernel_wall_time_in_the_runs_own_cycle():
    store, worker, run = _setup(("a",))
    _stage(store, run, "a")
    store.seed(
        kg.staging_key(run.run_id, kg.RUN_UID, "receipt"),
        json.dumps({"run_id": run.run_id, "wall_s": 5000, "unsent": []}).encode(),
    )
    _harvest(worker, _cli("complete")[0])
    ledger = load_budget_cas(store)[0].current_ledger("kaggle", cycle="2026-12-19")
    assert ledger.inflight_count == 0 and ledger.used_units == pytest.approx(5000.0)
    assert kg.load_runs(store)[run.run_id].quota_seconds_used == 5000.0


def test_kernel_state_and_clock_decide_when_a_run_is_given_up_on():
    created = NOW - timedelta(hours=2)
    _s, _w, run = _setup(("a",), status="pushed", created=created)
    for state, terminal in (
        ("QUEUED", False),
        ("RUNNING", False),
        ("COMPLETE", True),
        ("ERROR", True),
        ("CANCEL_ACKNOWLEDGED", True),
    ):
        _status, is_terminal = kh._kernel_state(_cli(state)[0], run, NOW)
        assert is_terminal is terminal, state
    # A CLI failure leaves the status alone.
    broken = kg.KaggleCli(lambda a: subprocess.CompletedProcess([], 1, "", "boom"))
    assert kh._kernel_state(broken, run, NOW) == ("pushed", False)
    # Past the hard deadline plus grace, the run is abandoned even if Kaggle says nothing useful.
    late = NOW + timedelta(hours=26)
    assert kh._kernel_state(_cli("RUNNING")[0], run, late) == ("error", True)
    # A run whose push never happened is stale after an hour.
    _s2, _w2, planned = _setup(("a",), status="planned", created=NOW - timedelta(hours=2))
    assert kh._kernel_state(_cli()[0], planned, NOW) == ("error", True)


def test_pinned_versions_read_the_output_affecting_pins(tmp_path):
    pins = tmp_path / "asr.txt"
    pins.write_text(
        "# c\nfaster-whisper==1.2.1\nCTranslate2==4.6.0 ; python_version > '3'\nnumpy==2.0\n"
    )
    assert kh.pinned_versions(pins) == {"faster_whisper": "1.2.1", "ctranslate2": "4.6.0"}


def test_a_rejection_blocks_the_next_dispatch_until_a_human_allows_it(tmp_path):
    store, worker, run = _setup(("a",))
    _stage(store, run, "a", receipt=_receipt(run, "a", model_rev="old"))
    _harvest(worker, _cli("complete")[0])
    worker.site_config = {**SITE}
    cli = kg.KaggleCli(lambda a: subprocess.CompletedProcess([], 0, "", ""))

    blocked = kd.dispatch(
        worker,
        cli,
        kernel_id="u/k",
        script_template="x",
        sha=SHA,
        constraints_sha256="c",
        ingest_secret="s",
        now=NOW,
        work_dir=tmp_path,
    )
    assert blocked.status == "needs-attention" and "untrusted" in blocked.reason

    allowed = kd.dispatch(
        worker,
        cli,
        kernel_id="u/k",
        script_template="x",
        sha=SHA,
        constraints_sha256="c",
        ingest_secret="s",
        now=NOW,
        work_dir=tmp_path,
        allow_after_rejection=True,
    )
    assert allowed.status != "needs-attention"


def test_non_adopted_outcomes_persist_when_flush_fails_so_failures_count_once():
    store, worker, run = _setup(("a", "b"))
    _stage(store, run, "a", receipt=_receipt(run, "a", status="failed", reason="invalid-words"))
    _stage(store, run, "b")
    worker.fail_flush = True

    summary = _harvest(worker, _cli("complete")[0])

    assert summary.errors and "flush failed" in summary.errors[0]
    stored = kg.load_runs(store)[run.run_id]
    assert stored.outcomes == {"a": "failed:invalid-words"}
    assert stored.status == "running"


def test_settle_reservation_failure_leaves_run_unharvested_for_retry(monkeypatch):
    store, worker, run = _setup(("a",))
    _stage(store, run, "a")

    real_settle = kh.settle_reservation

    def boom(*args, **kwargs):
        raise RuntimeError("r2 transient error")

    monkeypatch.setattr(kh, "settle_reservation", boom)
    first = _harvest(worker, _cli("complete")[0])
    assert first.errors and "r2 transient error" in first.errors[0]
    assert kg.load_runs(store)[run.run_id].status != "harvested"
    assert (
        load_budget_cas(store)[0].current_ledger("kaggle", cycle="2026-12-19").inflight_count == 1
    )

    monkeypatch.setattr(kh, "settle_reservation", real_settle)
    second = _harvest(worker, _cli("complete")[0])
    assert second.harvested_runs == 1 and not second.errors
    assert kg.load_runs(store)[run.run_id].status == "harvested"
    assert (
        load_budget_cas(store)[0].current_ledger("kaggle", cycle="2026-12-19").inflight_count == 0
    )


@pytest.mark.parametrize(
    ("raw_summary", "use_clamped_max"),
    [
        ({"run_id": "wrong-run", "wall_s": 123}, False),
        ({"run_id": "run-abcdef", "wall_s": float("inf")}, False),
        ({"run_id": "run-abcdef", "wall_s": True}, False),
        ({"run_id": "run-abcdef", "wall_s": -5}, False),
        ({"run_id": "run-abcdef", "wall_s": 999999}, True),
    ],
)
def test_wall_s_summary_is_validated_and_clamped_before_settling(raw_summary, use_clamped_max):
    store, worker, run = _setup(("a",))
    _stage(store, run, "a")
    store.seed(
        kg.staging_key(run.run_id, kg.RUN_UID, "receipt"),
        json.dumps(raw_summary).encode(),
    )
    _harvest(worker, _cli("complete")[0])
    ledger = load_budget_cas(store)[0].current_ledger("kaggle", cycle="2026-12-19")
    expected_used = (
        run.wall_budget_s + kd.DEFAULT_STOP_MARGIN_SECONDS if use_clamped_max else run.wall_budget_s
    )
    assert ledger.used_units == pytest.approx(expected_used)


def test_cli_harvest_keeps_stdout_to_the_json_summary(monkeypatch, capsys):
    """Adoption logs (print) must not precede the JSON the canary's completion check parses."""
    import argparse
    import json

    from citypods import cli

    def fake_run(**_kwargs):
        print("[external-worker] adopted austin/ep-1 (artifacts already present)", flush=True)
        return {"runs": 1, "harvested_runs": 1, "pending": 0, "errors": []}

    monkeypatch.setattr(kh, "run_kaggle_harvest", fake_run)
    args = argparse.Namespace(site_config="s", config_dir="c", output_dir="o", base_url=None)
    assert cli._compute_kaggle_harvest(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["harvested_runs"] == 1
    assert "[external-worker] adopted" in captured.err
