"""Kaggle dispatcher: selection, claims, reservation, push and rollback (review/73 §4.3)."""

from __future__ import annotations

import base64
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from citypods.compute import kaggle as kg
from citypods.compute import kaggle_dispatch as kd
from citypods.compute.budget import load_budget_cas
from citypods.compute.external_worker import ExternalTranscribeWorker, ExternalWorkerConfig
from citypods.ops import work_leases
from citypods.ops.workqueue import WorkItem
from tests._cas_fake import MemCAS

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)  # Saturday, just after the weekly rollover
TEMPLATE = "MANIFEST = '__CITYPODS_MANIFEST_B64__'\n"
SITE = {
    "defaults": {
        "compute_backends": {
            "kaggle": {
                "budget": {
                    "cycle": "weekly",
                    "weekly_units": 108000,
                    "reserve_units": 7200,
                    "estimated_dollars_per_runtime_second": 1.0,
                },
                "dispatch": {
                    "max_inflight": 1,
                    "max_wall_hours_per_run": 6,
                    "max_items_per_run": 3,
                },
                "ingest": {"url": "https://ingest.example"},
                "tasks": {
                    "transcript-asr": {
                        "batch_size": 8,
                        "estimated_runtime_seconds_per_audio_second": 0.017,
                        "min_runtime_seconds": 180,
                    }
                },
            }
        }
    }
}


class _Worker(ExternalTranscribeWorker):
    """The real worker's policy/estimate/ordering code with the episode lookup stubbed."""

    def __init__(
        self,
        storage,
        hours: dict[str, float],
        *,
        hosted=True,
        manifest: list[WorkItem] | None = None,
        prefer_min_duration_hours: float = 0.0,
    ):
        super().__init__(
            config=ExternalWorkerConfig(
                backend="kaggle",
                owner="kaggle:test",
                work_class="transcript-asr",
                estimated_runtime_seconds_per_audio_second=0.017,
                min_runtime_seconds=180.0,
                batch_size=8,
                prefer_min_duration_hours=prefer_min_duration_hours,
            ),
            site_config=SITE,
            cities=[],
            state_dir=Path("."),
            storage=storage,
        )
        self.hours = hours
        self.hosted = hosted
        self.manifest = manifest
        self.admit = lambda item: (True, None)

    def _manifest(self):
        # With a manifest the real base / other-duration / refresh selection runs on it.
        return self.manifest if self.manifest is not None else []

    def _base_candidates(self):
        if self.manifest is not None:
            return super()._base_candidates()
        return [
            WorkItem(
                source_key="austin",
                episode_uid=uid,
                work_class="transcript-asr",
                duration_hours=hours,
            )
            for uid, hours in self.hours.items()
        ]

    def _ordered(self, items):
        return list(items)

    def _without_suppressed(self, candidates):
        return candidates, 0

    def _episode_for(self, item):
        city = SimpleNamespace(
            asr_language="en", asr_compute_type="int8", asr_beam_size=5, asr_model="m"
        )
        ep = SimpleNamespace(
            uid=item.episode_uid,
            guid=item.episode_uid,
            hosted_audio_url=f"https://audio.example/{item.episode_uid}.m4a" if self.hosted else "",
            # What the duration fallback reads when the queue item has no length (unknown: 0).
            source_duration_seconds=None,
            duration=None,
            served_duration_seconds=None,
            audio_duration_served=None,
        )
        return city, ep, {}

    def _telemetry_metadata(self, item):
        return {"duration_hours": item.duration_hours}

    def _admit_claim(self, item, *, metadata, estimated_runtime_seconds):
        return self.admit(item)


@pytest.fixture(autouse=True)
def _recipe(monkeypatch):
    monkeypatch.setattr(kd, "_asr_recipe_hash", lambda city, ep, align: f"r-{ep.uid}")


def _ok(stdout="", code=0):
    return subprocess.CompletedProcess([], code, stdout, "")


def _cli(*, remaining_h=30.0, push_code=0):
    calls: list[list[str]] = []

    def runner(args):
        calls.append(list(args))
        if args[1] == "quota":
            used = 30.0 - remaining_h
            row = {
                "resource": "GPU",
                "used": f"{used:.2f}h",
                "remaining": f"{remaining_h:.2f}h",
                "total": "30.00h",
                "refreshAt": "2026-12-26T00:00:00+00:00",
            }
            return _ok(json.dumps([row]))
        if args[1:3] == ["kernels", "push"]:
            return _ok("pushed", push_code)
        return _ok()

    return kg.KaggleCli(runner), calls


def _run_dispatch(worker, cli, tmp_path, **kw):
    return kd.dispatch(
        worker,
        cli,
        kernel_id="user/citypods-asr",
        script_template=TEMPLATE,
        sha="deadbeef",
        constraints_sha256="c0ffee",
        ingest_secret="secret",
        now=NOW,
        work_dir=tmp_path,
        **kw,
    )


def test_dispatch_claims_reserves_writes_manifest_and_pushes(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0, "b": 3.0})
    cli, calls = _cli()

    result = _run_dispatch(worker, cli, tmp_path)

    assert result.status == "pushed" and result.items == 2
    runs = kg.load_runs(store)
    run = runs[result.run_id]
    assert run.status == "pushed" and run.owner == f"kaggle:{result.run_id}"
    assert [i.uid for i in run.items] == ["a", "b"]
    assert run.items[0].key_vtt == "transcripts/austin/a-asr-r-a.vtt"
    assert run.items[0].compute_type == "int8" and run.items[0].language == "en"
    for uid in ("a", "b"):
        lease, _ = work_leases.read_lease(store, "austin", uid)
        assert lease.state == "leased" and lease.owner == run.owner

    # The reservation is the kernel's wall budget (the most it may burn), in the weekly cycle
    # (Saturday 2026-12-19); the harvester settles it down to the real wall time.
    budget, _ = load_budget_cas(store)
    ledger = budget.current_ledger("kaggle", cycle="2026-12-19")
    assert ledger.inflight_count == 1 and ledger.used_units == pytest.approx(21600.0)
    assert result.planned_wall_seconds < 21600.0

    # Manifest carries no secret; the kernel's embedded copy does.
    staged = json.loads(store.objs[kg.manifest_key(result.run_id)])
    assert "token" not in json.dumps(staged) and staged["audio_origins"] == [
        "https://audio.example"
    ]
    push = calls[-1]
    assert push[1:3] == ["kernels", "push"] and push[-2:] == ["--accelerator", "NvidiaTeslaT4"]
    folder = Path(push[push.index("-p") + 1])
    script = (folder / "run.py").read_text()
    payload = json.loads(base64.b64decode(script.split("'")[1]))
    assert payload["ingest"]["token"].startswith("v1.") and payload["ingest"]["url"].startswith(
        "https"
    )
    assert (
        json.loads((folder / "kernel-metadata.json").read_text())["machine_shape"]
        == "NvidiaTeslaT4"
    )
    timeout = int(push[push.index("-t") + 1])
    assert run.wall_budget_s == 21600.0  # the kernel's budget, not the packed estimate
    assert timeout == int(21600 + kd.DEFAULT_STOP_MARGIN_SECONDS)


def test_a_second_dispatch_waits_for_the_active_run(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0})
    cli, calls = _cli()
    assert _run_dispatch(worker, cli, tmp_path).status == "pushed"
    pushes = sum(1 for c in calls if c[1:3] == ["kernels", "push"])

    again = _run_dispatch(worker, cli, tmp_path)

    assert again.status == "run-active"
    assert sum(1 for c in calls if c[1:3] == ["kernels", "push"]) == pushes


def test_wall_budget_bounds_the_run_and_a_shorter_item_can_still_fit(tmp_path):
    store = MemCAS()
    # 0.017 s/s: 100 h of audio ~ 6120 s. The 6 h cap (21600 s) minus 900 s boot leaves 20700 s.
    worker = _Worker(store, {"huge": 400.0, "a": 100.0, "b": 100.0, "c": 100.0, "d": 100.0})
    result = _run_dispatch(worker, _cli()[0], tmp_path)
    assert result.status == "pushed"
    assert "austin/huge" not in result.selected
    assert result.items == 3  # max_items_per_run, all small enough
    assert result.planned_wall_seconds <= 6 * 3600


def test_quota_remaining_tightens_the_run_or_refuses_it(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 20.0})
    # 2.4 h left, 2 h reserve -> 0.4 h = 1440 s spendable < the 1800 s minimum run.
    result = _run_dispatch(worker, _cli(remaining_h=2.4)[0], tmp_path)
    assert result.status == "no-quota" and result.spendable_seconds == pytest.approx(1440.0)
    assert kg.load_runs(store) == {}
    assert store.keys("work-leases/") == []


def test_ledger_alone_applies_when_quota_is_unreadable(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0})
    cli = kg.KaggleCli(lambda args: _ok("boom", 1) if args[1] == "quota" else _ok())
    result = _run_dispatch(worker, cli, tmp_path)
    assert result.status == "pushed"
    assert result.spendable_seconds == pytest.approx(108000 - 7200)


def test_dry_run_claims_and_writes_nothing(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0, "b": 3.0})
    cli, calls = _cli()
    result = _run_dispatch(worker, cli, tmp_path, dry_run=True)
    assert result.status == "dry-run" and result.items == 2
    assert store.keys() == []
    assert not any(c[1:3] == ["kernels", "push"] for c in calls)


def test_unhosted_and_inadmissible_items_are_skipped(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0, "b": 2.0})
    worker.admit = lambda item: (item.episode_uid != "a", "timeout-backoff")
    result = _run_dispatch(worker, _cli()[0], tmp_path)
    assert result.selected == ["austin/b"]

    none = _Worker(MemCAS(), {"a": 2.0}, hosted=False)
    assert _run_dispatch(none, _cli()[0], tmp_path).status == "no-work"


def test_a_lease_held_elsewhere_is_not_taken(tmp_path):
    store = MemCAS()
    work_leases.claim(
        store, "austin", "a", owner="modal:other", ttl_seconds=3600, update_index=True
    )
    worker = _Worker(store, {"a": 2.0, "b": 2.0})
    result = _run_dispatch(worker, _cli()[0], tmp_path)
    assert result.selected == ["austin/b"]
    lease, _ = work_leases.read_lease(store, "austin", "a")
    assert lease.owner == "modal:other"


def test_push_failure_rolls_everything_back(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0, "b": 3.0})
    cli, _calls = _cli(push_code=1)

    result = _run_dispatch(worker, cli, tmp_path)

    assert result.status == "push-failed"
    assert "KaggleCliError" in result.reason and "kernels" in result.reason
    run = kg.load_runs(store)[result.run_id]
    assert run.status == "error" and not run.active
    for uid in ("a", "b"):
        lease, _ = work_leases.read_lease(store, "austin", uid)
        assert lease.state == "queued" and lease.owner == ""
    budget, _ = load_budget_cas(store)
    assert budget.current_ledger("kaggle", cycle="2026-12-19").inflight_count == 0
    # The ledger no longer blocks the next dispatch.
    assert _run_dispatch(worker, _cli()[0], tmp_path).status == "pushed"


def test_budget_refusal_abandons_claims(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0})
    # A foreign reservation already fills max_inflight (1).
    from citypods.compute.budget import reserve_if_available

    assert reserve_if_available(
        store, "kaggle:other", "kaggle", est=10.0, cap=100000, max_inflight=1, cycle="2026-12-19"
    )
    result = _run_dispatch(worker, _cli()[0], tmp_path)
    assert result.status == "budget-declined"
    lease, _ = work_leases.read_lease(store, "austin", "a")
    assert lease.state == "queued" and lease.owner == ""
    assert kg.load_runs(store) == {}


def test_settings_defaults_and_overrides():
    defaults = kd.KaggleSettings.from_site_config({})
    assert defaults.max_wall_seconds == 6 * 3600 and defaults.max_items == 400
    configured = kd.KaggleSettings.from_site_config(SITE)
    assert configured.max_items == 3 and configured.ingest_url == "https://ingest.example"
    junk = kd.KaggleSettings.from_site_config(
        {"defaults": {"compute_backends": {"kaggle": {"dispatch": {"max_items_per_run": "x"}}}}}
    )
    assert junk.max_items == 400


def test_uids_the_ingest_worker_would_refuse_are_not_dispatched(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"good": 2.0, "bad/uid": 2.0, "_run": 2.0, "..": 2.0})
    result = _run_dispatch(worker, _cli()[0], tmp_path)
    assert result.selected == ["austin/good"]


def test_a_failing_claim_hands_back_the_leases_already_taken(tmp_path, monkeypatch):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0, "b": 2.0, "c": 2.0})
    real = work_leases.claim
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise OSError("r2 blip")
        return real(*args, **kwargs)

    monkeypatch.setattr(kd.work_leases, "claim", flaky)
    with pytest.raises(OSError):
        _run_dispatch(worker, _cli()[0], tmp_path)
    for uid in ("a", "b"):
        lease, _ = work_leases.read_lease(store, "austin", uid)
        assert lease.state == "queued" and lease.owner == ""
    assert kg.load_runs(store) == {}


def test_a_failing_reservation_hands_back_the_leases_too(tmp_path, monkeypatch):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0})

    def boom(*args, **kwargs):
        raise OSError("ledger unavailable")

    monkeypatch.setattr(kd, "reserve_if_available", boom)
    with pytest.raises(OSError):
        _run_dispatch(worker, _cli()[0], tmp_path)
    lease, _ = work_leases.read_lease(store, "austin", "a")
    assert lease.state == "queued" and lease.owner == ""


def test_cities_with_a_non_default_model_are_not_dispatched(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0})
    worker.site_config = {"defaults": {**SITE["defaults"], "asr_model": "something-else"}}
    assert _run_dispatch(worker, _cli()[0], tmp_path).status == "no-work"
    worker.site_config = {"defaults": {**SITE["defaults"], "asr_model": "m"}}
    assert _run_dispatch(worker, _cli()[0], tmp_path).status == "pushed"


def test_settings_fall_back_to_kaggle_ingest_url_env(monkeypatch):
    monkeypatch.setenv("KAGGLE_INGEST_URL", " https://ingest.example.workers.dev ")
    assert (
        kd.KaggleSettings.from_site_config(
            {"defaults": {"compute_backends": {"kaggle": {}}}}
        ).ingest_url
        == "https://ingest.example.workers.dev"
    )
    assert (
        kd.KaggleSettings.from_site_config(
            {
                "defaults": {
                    "compute_backends": {"kaggle": {"ingest": {"url": "https://cfg.example"}}}
                }
            }
        ).ingest_url
        == "https://cfg.example"
    )


def test_dispatch_diagnostics_go_to_stderr_so_stdout_is_only_the_json(tmp_path, capsys):
    """A `[kaggle-dispatch] skipped ...` line on stdout broke the canary's json.load."""
    worker = _Worker(MemCAS(), {"a": 2.0, "b": 2.0})
    worker.admit = lambda item: (item.episode_uid != "a", "timeout-backoff")
    _run_dispatch(worker, _cli()[0], tmp_path)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[kaggle-dispatch] skipped austin/a: timeout-backoff" in captured.err


def test_shuffle_randomizes_the_manifest_order_and_asks_the_kernel_to_keep_it(tmp_path):
    import random

    hours = {f"e{i:02d}": 0.5 + i * 0.1 for i in range(10)}
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10)

    plain_store, shuffled_store = MemCAS(), MemCAS()
    plain = _run_dispatch(_Worker(plain_store, hours), _cli()[0], tmp_path / "p", settings=settings)
    shuffled = _run_dispatch(
        _Worker(shuffled_store, hours),
        _cli()[0],
        tmp_path / "s",
        settings=settings,
        shuffle=random.Random(4),
    )

    assert sorted(shuffled.selected) == sorted(plain.selected)
    assert shuffled.selected != plain.selected
    staged = json.loads(shuffled_store.objs[kg.manifest_key(shuffled.run_id)])
    assert staged["asr"]["order"] == "as-given"
    assert [f"austin/{i['uid']}" for i in staged["items"]] == shuffled.selected
    assert "order" not in json.loads(plain_store.objs[kg.manifest_key(plain.run_id)])["asr"]


def test_precompute_is_staged_in_the_manifest_and_refused_with_sequential_decoding(tmp_path):
    from dataclasses import replace

    store = MemCAS()
    result = _run_dispatch(_Worker(store, {"a": 2.0}), _cli()[0], tmp_path / "on", precompute=True)
    staged = json.loads(store.objs[kg.manifest_key(result.run_id)])
    assert staged["asr"]["prefetch"] == {"precompute": True}

    # The default is on (batched decoding); an explicit False turns it off.
    default, off = MemCAS(), MemCAS()
    default_result = _run_dispatch(_Worker(default, {"a": 2.0}), _cli()[0], tmp_path / "dflt")
    staged = json.loads(default.objs[kg.manifest_key(default_result.run_id)])
    assert staged["asr"]["prefetch"] == {"precompute": True}
    off_result = _run_dispatch(
        _Worker(off, {"a": 2.0}), _cli()[0], tmp_path / "off", precompute=False
    )
    assert json.loads(off.objs[kg.manifest_key(off_result.run_id)])["asr"]["prefetch"] == {
        "precompute": False
    }

    # CITYPODS_ASR_BATCH_SIZE=0 means sequential decoding, which cannot take precomputed inputs:
    # the default quietly turns precompute off; asking for it explicitly is refused before any
    # lease is claimed or quota reserved.
    store = MemCAS()
    worker = _Worker(store, {"a": 2.0})
    worker.config = replace(worker.config, batch_size=0)
    with pytest.raises(ValueError, match="batched decoding"):
        _run_dispatch(worker, _cli()[0], tmp_path / "zero", precompute=True)
    assert kg.load_runs(store) == {}

    sequential = MemCAS()
    worker = _Worker(sequential, {"a": 2.0})
    worker.config = replace(worker.config, batch_size=0)
    result = _run_dispatch(worker, _cli()[0], tmp_path / "seq")
    staged = json.loads(sequential.objs[kg.manifest_key(result.run_id)])
    assert staged["asr"]["prefetch"] == {"precompute": False}


def _item(uid, hours, *, state="queued", refresh=False):
    return WorkItem(
        source_key="austin",
        episode_uid=uid,
        work_class="transcript-asr",
        duration_hours=hours,
        state=state,
        refresh=refresh,
    )


def _phased_worker(store, *, refresh_enabled=True, extra=()):
    manifest = [
        _item("short", 2.0),  # a known duration below the 4 h preference: the second phase
        _item("old", 6.0, state="done", refresh=True),  # an older-version transcript: the third
        _item("long", 6.0),  # preferred duration: the first phase
        _item("unknown", 0.0),  # unknown duration counts as preferred
        _item("current", 6.0, state="done"),  # already at the current recipe: never a candidate
        *extra,
    ]
    worker = _Worker(store, {}, manifest=manifest, prefer_min_duration_hours=4.0)
    worker.site_config = {
        "defaults": {**SITE["defaults"], "asr_refresh_stale_transcripts": refresh_enabled}
    }
    return worker


def _selection(result):
    return [s.split("/")[1] for s in result.selected]


def test_kaggle_dispatch_follows_the_pull_worker_phases_including_the_refresh(tmp_path):
    """The same policy as Modal and the rest: untranscribed in the preferred durations, then the
    other durations, then older-version transcripts, each phase only once the one before drained."""
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10)
    result = _run_dispatch(
        _phased_worker(MemCAS()), _cli()[0], tmp_path, settings=settings, dry_run=True
    )
    assert _selection(result) == ["long", "unknown", "short", "old"]


def test_the_refresh_is_off_when_the_site_switch_is_off(tmp_path):
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10)
    worker = _phased_worker(MemCAS(), refresh_enabled=False)
    result = _run_dispatch(worker, _cli()[0], tmp_path, settings=settings, dry_run=True)
    assert _selection(result) == ["long", "unknown", "short"]


def test_a_full_run_never_reaches_a_later_phase(tmp_path):
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=2)
    result = _run_dispatch(
        _phased_worker(MemCAS()), _cli()[0], tmp_path, settings=settings, dry_run=True
    )
    assert _selection(result) == ["long", "unknown"]


def test_an_item_that_does_not_fit_the_wall_budget_holds_the_later_phases_back(tmp_path):
    """The base phase has not drained while something still waits for a bigger run, so no refresh
    work takes the quota (the pull workers' budget-declined rule)."""
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10)
    worker = _phased_worker(MemCAS(), extra=[_item("huge", 400.0)])
    result = _run_dispatch(worker, _cli()[0], tmp_path, settings=settings, dry_run=True)
    assert _selection(result) == ["long", "unknown"]


def test_an_admission_refusal_does_not_hold_the_refresh_back(tmp_path):
    """A failed or backed-off episode is not 'waiting for quota'; the pull workers' refresh also
    goes ahead past it."""
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10)
    worker = _phased_worker(MemCAS())
    worker.admit = lambda item: (item.episode_uid != "unknown", "timeout-backoff")
    result = _run_dispatch(worker, _cli()[0], tmp_path, settings=settings, dry_run=True)
    assert _selection(result) == ["long", "short", "old"]


def test_an_ineligible_oversized_item_does_not_hold_the_later_phases_back(tmp_path):
    """Only an eligible item waiting for a bigger run holds later phases back; a backed-off
    oversized item skips past like the pull workers do."""
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10)
    worker = _phased_worker(MemCAS(), extra=[_item("huge-bad", 400.0)])
    worker.admit = lambda item: (item.episode_uid != "huge-bad", "timeout-backoff")
    result = _run_dispatch(worker, _cli()[0], tmp_path, settings=settings, dry_run=True)
    assert _selection(result) == ["long", "unknown", "short", "old"]


def test_a_refresh_claim_reopens_the_old_terminal_lease_and_pushes_it(tmp_path):
    store = MemCAS()
    # The earlier transcription of "old" finished at an older recipe: a `done` lease from then.
    work_leases.claim(
        store,
        "austin",
        "old",
        owner="modal:1",
        ttl_seconds=10800,
        pipeline_version="4",
        update_index=True,
    )
    work_leases.release(store, "austin", "old", owner="modal:1", state="done", update_index=True)
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10)

    result = _run_dispatch(_phased_worker(store), _cli()[0], tmp_path, settings=settings)

    assert result.status == "pushed" and _selection(result) == ["long", "unknown", "short", "old"]
    run = kg.load_runs(store)[result.run_id]
    lease, _ = work_leases.read_lease(store, "austin", "old")
    assert lease.state == "leased" and lease.owner == run.owner


def test_lease_probing_is_bounded_like_the_pull_workers(tmp_path, monkeypatch):
    """Nothing claimable must not walk the whole queue."""
    probes = []
    monkeypatch.setattr(kd.work_leases, "claim", lambda *a, **k: probes.append(a[2]) or None)
    settings = kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=3)
    worker = _Worker(MemCAS(), {f"e{i}": 1.0 for i in range(500)})
    result = _run_dispatch(worker, _cli()[0], tmp_path, settings=settings)
    assert result.status == "no-work"
    assert len(probes) == max(worker._scan_limit(), 3 + kd._PROBE_HEADROOM) < 500


def test_source_records_are_loaded_once_and_trimmed(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 1.0, "b": 1.0})
    loads = []

    def load(source_key):
        loads.append(source_key)
        return {
            "a": {"uid": "a", "judging": {"huge": 1}, "tags": ["x"]},
            "b": {"uid": "b", "generated_chapters": [{"t": 0}]},
        }

    worker._load_source_records = load
    kd._cache_source_records(worker)

    first = worker._load_source_records("austin")
    second = worker._load_source_records("austin")
    assert loads == ["austin"]
    assert first is second
    assert first["a"] == {"uid": "a"}
    assert first["b"] == {"uid": "b"}


def test_selection_stops_at_time_budget_and_pushes_what_it_has(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 1.0, "b": 1.0, "c": 1.0})
    ticks = iter([0.0, 0.5, 1.0, kd._SELECT_SECONDS + 1.0])
    result = _run_dispatch(worker, _cli()[0], tmp_path, clock=lambda: next(ticks))
    assert result.status == "pushed"
    assert result.selected == ["austin/a"]


def test_cancellation_releases_already_claimed_leases(tmp_path, monkeypatch):
    store = MemCAS()
    worker = _Worker(store, {"a": 1.0, "b": 1.0})
    orig_admit = worker._admit_claim

    def cancel_on_second(item, *, metadata, estimated_runtime_seconds):
        if item.episode_uid == "b":
            raise KeyboardInterrupt
        return orig_admit(
            item, metadata=metadata, estimated_runtime_seconds=estimated_runtime_seconds
        )

    worker._admit_claim = cancel_on_second
    with pytest.raises(KeyboardInterrupt):
        _run_dispatch(worker, _cli()[0], tmp_path)

    lease, _ = work_leases.read_lease(store, "austin", "a")
    assert lease is None or lease.state != "leased"


def test_sigterm_releases_already_claimed_leases(tmp_path):
    import os
    import signal

    store = MemCAS()
    worker = _Worker(store, {"a": 1.0, "b": 1.0})
    orig_admit = worker._admit_claim

    def term_on_second(item, *, metadata, estimated_runtime_seconds):
        if item.episode_uid == "b":
            os.kill(os.getpid(), signal.SIGTERM)
        return orig_admit(
            item, metadata=metadata, estimated_runtime_seconds=estimated_runtime_seconds
        )

    worker._admit_claim = term_on_second
    with pytest.raises(SystemExit) as exc_info:
        _run_dispatch(worker, _cli()[0], tmp_path)

    assert exc_info.value.code == 128 + signal.SIGTERM
    lease, _ = work_leases.read_lease(store, "austin", "a")
    assert lease is None or lease.state != "leased"


def test_dispatch_restores_record_loader_after_return(tmp_path):
    store = MemCAS()
    worker = _Worker(store, {"a": 1.0})
    original = worker._load_source_records

    result = _run_dispatch(worker, _cli()[0], tmp_path, dry_run=True)

    assert result.status == "dry-run"
    assert worker._load_source_records == original


def test_deadline_stops_before_building_next_phase(tmp_path):
    store = MemCAS()
    worker = _phased_worker(store)
    calls = []
    orig_refresh = worker._refresh_candidates

    def tracked_refresh():
        calls.append("refresh")
        return orig_refresh()

    worker._refresh_candidates = tracked_refresh
    # Expire the deadline right after the first phase starts so later phases are never built.
    ticks = iter([0.0, kd._SELECT_SECONDS + 1.0])
    result = _run_dispatch(
        worker,
        _cli()[0],
        tmp_path,
        settings=kd.replace(kd.KaggleSettings.from_site_config(SITE), max_items=10),
        dry_run=True,
        clock=lambda: next(ticks),
    )
    assert result.status == "no-work"
    assert calls == []


def test_pre_submit_cancellation_rolls_back_and_mid_push_preserves(tmp_path):
    import os
    import signal

    # 1. Cancelled during manifest put_cas (before cli.push): rolls back leases, reservation, run.
    store = MemCAS()
    orig_put = store.put_cas

    def term_on_manifest(key, *args, **kwargs):
        if key.endswith("manifest.json"):
            os.kill(os.getpid(), signal.SIGTERM)
        return orig_put(key, *args, **kwargs)

    store.put_cas = term_on_manifest
    with pytest.raises(SystemExit):
        _run_dispatch(_Worker(store, {"a": 1.0}), _cli()[0], tmp_path)
    lease, _ = work_leases.read_lease(store, "austin", "a")
    assert lease is None or lease.state != "leased"
    budget, _ = load_budget_cas(store)
    assert budget.current_ledger("kaggle", cycle="2026-12-19").inflight_count == 0
    assert all(r.status == "error" for r in kg.load_runs(store).values())

    # 2. Cancelled during cli.push: preserves leases and run so harvest/reaper can reconcile.
    store2 = MemCAS()

    def term_runner(args):
        if args[1] == "quota":
            row = {
                "resource": "GPU",
                "used": "0.00h",
                "remaining": "30.00h",
                "total": "30.00h",
                "refreshAt": "2026-12-26T00:00:00+00:00",
            }
            return _ok(json.dumps([row]))
        if args[1:3] == ["kernels", "push"]:
            os.kill(os.getpid(), signal.SIGTERM)
        return _ok()

    with pytest.raises(SystemExit):
        _run_dispatch(_Worker(store2, {"a": 1.0}), kg.KaggleCli(term_runner), tmp_path)
    lease2, _ = work_leases.read_lease(store2, "austin", "a")
    assert lease2 is not None and lease2.state == "leased"
    budget2, _ = load_budget_cas(store2)
    assert budget2.current_ledger("kaggle", cycle="2026-12-19").inflight_count == 1


def test_cancellation_after_budget_write_before_return_releases_reservation(tmp_path, monkeypatch):
    store = MemCAS()
    orig_reserve = kd.reserve_if_available

    def reserve_then_interrupt(*args, **kwargs):
        orig_reserve(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(kd, "reserve_if_available", reserve_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        _run_dispatch(_Worker(store, {"a": 1.0}), _cli()[0], tmp_path)

    lease, _ = work_leases.read_lease(store, "austin", "a")
    assert lease is None or lease.state != "leased"
    budget, _ = load_budget_cas(store)
    assert budget.current_ledger("kaggle", cycle="2026-12-19").inflight_count == 0
