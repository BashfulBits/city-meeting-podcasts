from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import pytest

from citypods.compute import tpu_runs
from citypods.compute.tpu_runs import TpuRun
from citypods.config import load_site_config
from citypods.storage import CASConflict
from citypods.storage.routing import COORDINATION_PREFIXES
from scripts.compute import gcp_tpu, tpu_dispatch, tpu_vm_agent

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
ZONES = ("zone-a", "zone-b")


class MemoryStorage:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.writes = 0

    def get_bytes(self, key):
        return self.objects.get(key)

    def put_cas(self, key, body, content_type, *, if_match=None, if_none_match=None):
        current = self.objects.get(key)
        if (if_none_match and current) or (if_match and (not current or current[1] != if_match)):
            raise CASConflict(key)
        self.writes += 1
        self.objects[key] = (body, f"etag-{self.writes}")


def _row(run_id, *, age_hours=1.0, reason=None, started=True):
    created = NOW - timedelta(hours=age_hours)
    row = TpuRun(run_id, "vm", "zone-a", "abc", created.isoformat())
    if started:
        row.started_at = created.isoformat()
    if reason:
        row.end(NOW - timedelta(hours=age_hours / 2), reason)
    return row


def _store(*rows):
    storage = MemoryStorage()
    if rows:
        tpu_runs.mutate_runs(storage, lambda d: d.update({r.run_id: r for r in rows}), now=NOW)
    return storage


class FakeGcloud:
    """Stands in for ``_gcloud``; ``nodes`` maps a zone to the nodes it lists."""

    def __init__(self, nodes=None, create_errors=()):
        self.nodes = nodes or {}
        self.create_errors = list(create_errors)
        self.calls: list[list[str]] = []
        self.scripts: list[str] = []

    def __call__(self, args, *, timeout=900):
        self.calls.append(args)
        verb = args[3]
        zone = next(a.split("=", 1)[1] for a in args if a.startswith("--zone="))
        out, err, code = "", "", 0
        if verb == "list":
            out = json.dumps(self.nodes.get(zone, []))
        elif verb == "create":
            path = next(a.split("startup-script=")[1] for a in args if "startup-script=" in a)
            self.scripts.append(open(path).read())
            if self.create_errors:
                err, code = self.create_errors.pop(0), 1
        return subprocess.CompletedProcess(args, code, out, err)

    def verbs(self):
        return [c[3] for c in self.calls]


def _node(run_id, *, state="READY", age_hours=1.0, owner="auto"):
    return {
        "name": f"projects/p/locations/zone-a/nodes/{tpu_dispatch.VM_NAME}",
        "state": state,
        "createTime": (NOW - timedelta(hours=age_hours)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z"),
        "labels": {"citypods-dispatch": owner, "citypods-run": run_id},
    }


def _tick(monkeypatch, storage, gcloud, *, classes=("transcript-asr",), **kwargs):
    monkeypatch.setattr(tpu_dispatch, "_gcloud", gcloud)
    vms = {n: c for n, c in tpu_dispatch.VM_CLASSES.items() if c in classes}
    monkeypatch.setattr(tpu_dispatch, "VM_CLASSES", vms)
    options = {"now": NOW, "sha": "abc123", "enabled": True, "zones": ZONES, **kwargs}
    return tpu_dispatch.tick(storage, load_site_config("config/site_config.yml"), **options)


def test_run_log_is_a_cas_object_on_the_coordination_backend():
    assert tpu_runs.RUN_LOG_KEY in COORDINATION_PREFIXES


def test_unreadable_run_log_fails_rather_than_forgetting_hours():
    storage = MemoryStorage()
    storage.objects[tpu_runs.RUN_LOG_KEY] = (b"not json", "e")
    with pytest.raises(ValueError):
        tpu_runs.load_runs(storage)


def test_hours_of_dropped_rows_are_kept(monkeypatch):
    monkeypatch.setattr(tpu_runs, "MAX_ROWS", 1)
    storage = _store(_row("old", age_hours=4, reason="drained"), _row("new", reason="drained"))
    runs, dropped = tpu_runs.load_runs(storage)
    assert list(runs) == ["new"]
    assert dropped.hours == pytest.approx(2.0)


def test_tick_creates_one_labelled_vm_with_a_startup_script(monkeypatch):
    storage, gcloud = _store(), FakeGcloud()
    assert _tick(monkeypatch, storage, gcloud) == 0
    create = next(c for c in gcloud.calls if c[3] == "create")
    assert "--spot" in create and "--zone=zone-a" in create
    labels = next(a for a in create if a.startswith("--labels="))
    assert "citypods-dispatch=auto" in labels
    runs, _ = tpu_runs.load_runs(storage)
    (row,) = runs.values()
    assert row.open and row.zone == "zone-a" and f"citypods-run={row.run_id}" in labels
    script = gcloud.scripts[0]
    assert script.startswith("#!/usr/bin/env bash\nexport CITYPODS_SHA=abc123\n")
    assert "export CITYPODS_TPU_ZONE=zone-a" in script
    assert "trap finish EXIT" in script
    assert subprocess.run(["bash", "-n"], input=script, text=True).returncode == 0


def test_a_zone_that_just_took_a_vm_is_tried_last():
    def run(run_id, zone, hours_ago, reason):
        ended = NOW - timedelta(hours=hours_ago)
        row = TpuRun(run_id, "vm", zone, "abc", (ended - timedelta(hours=1)).isoformat())
        row.end(ended, reason)
        return row

    rows = [
        run("r1", "a", 1, tpu_runs.PREEMPTED),
        run("r2", "b", 2, tpu_runs.LOST),
        run("r3", "c", 1, tpu_runs.DRAINED),
        run("r4", "d", 7, tpu_runs.PREEMPTED),  # long enough ago
    ]
    runs = {row.run_id: row for row in rows}
    ordered = tpu_dispatch.order_zones(("a", "b", "c", "d", "e"), runs, NOW)
    assert ordered == ("c", "d", "e", "b", "a")


def test_tick_falls_back_to_the_next_zone(monkeypatch):
    storage = _store()
    gcloud = FakeGcloud(create_errors=["no capacity"])
    assert _tick(monkeypatch, storage, gcloud) == 0
    # Nothing was allocated, so there is nothing to delete or account for.
    assert gcloud.verbs().count("create") == 2 and "delete" not in gcloud.verbs()
    runs, _ = tpu_runs.load_runs(storage)
    assert [r.zone for r in runs.values()] == ["zone-b"]


@pytest.mark.parametrize("ours", [True, False])
def test_failed_create_deletes_only_its_own_half_made_vm(monkeypatch, ours):
    storage, gcloud = _store(), FakeGcloud(create_errors=["create operation failed"])
    run_id = f"auto-{NOW:%Y%m%dt%H%M%S}z-0"
    node = _node(run_id) if ours else _node("", owner="someone")
    fake = gcloud.__call__

    def call(args, *, timeout=900):
        done = fake(args, timeout=timeout)
        if args[3] == "create" and "--zone=zone-a" in args:
            gcloud.nodes["zone-a"] = [node]
        return done

    _tick(monkeypatch, storage, call, zones=("zone-a",))
    assert ("delete" in gcloud.verbs()) == ours
    rows = tpu_runs.load_runs(storage)[0]
    assert (run_id in rows) == ours
    if ours:
        assert rows[run_id].end_reason == "create-failed"


def test_vm_deadline_is_bounded_by_the_remaining_budget(monkeypatch):
    # $158 spendable at $0.396/h is 399 VM-hours; 397 spent leaves about two.
    storage, gcloud = _store(_row("a", age_hours=794, reason="preempted")), FakeGcloud()
    _tick(monkeypatch, storage, gcloud)
    line = next(ln for ln in gcloud.scripts[0].splitlines() if "TPU_DEADLINE=" in ln)
    deadline = datetime.fromisoformat(line.split("=", 1)[1].strip("'"))
    assert timedelta(hours=1) < deadline - NOW < timedelta(hours=3)


def test_hand_launched_spend_and_vm_overhead_add_up():
    row = _row("a", age_hours=20, reason="drained")  # ten VM-hours
    row.spend_dollars = 3.0
    assert tpu_runs.overhead_dollars({"a": row}, tpu_runs.Dropped(), NOW, 0.4) == pytest.approx(1.0)


def test_tick_raises_when_creation_is_refused(monkeypatch):
    with pytest.raises(tpu_dispatch.DispatchError):
        _tick(monkeypatch, _store(), FakeGcloud(create_errors=["PERMISSION_DENIED: no"]))


def test_tick_adds_a_second_vm_beside_a_running_one(monkeypatch):
    storage = _store(_row("r1"))
    gcloud = FakeGcloud({"zone-a": [_node("r1")]})
    _tick(monkeypatch, storage, gcloud)
    create = next(c for c in gcloud.calls if c[3] == "create")
    assert create[4] == f"{tpu_dispatch.VM_NAME}-2"
    assert "export CITYPODS_TPU_VM_NAME=citypods-auto-v5e-2" in gcloud.scripts[0]
    assert "delete" not in gcloud.verbs()


def test_tick_does_nothing_with_two_vms_running(monkeypatch):
    second = {**_node("r2"), "name": f"x/nodes/{tpu_dispatch.VM_NAME}-2"}
    storage = _store(_row("r1"), _row("r2"))
    gcloud = FakeGcloud({"zone-a": [_node("r1"), second]})
    _tick(monkeypatch, storage, gcloud)
    assert set(gcloud.verbs()) == {"list"}


def test_second_vm_deadline_leaves_room_for_the_first(monkeypatch):
    # About 101 VM-hours spent of $158 at $0.396/h leaves 298; a running VM holds 290 of them.
    first = _row("r1", age_hours=1)
    first.deadline = (NOW + timedelta(hours=290)).isoformat()
    past = _row("a", age_hours=200, reason="preempted")
    storage, gcloud = _store(first, past), FakeGcloud({"zone-a": [_node("r1")]})
    _tick(monkeypatch, storage, gcloud)
    line = next(ln for ln in gcloud.scripts[0].splitlines() if "TPU_DEADLINE=" in ln)
    deadline = datetime.fromisoformat(line.split("=", 1)[1].strip("'"))
    assert deadline - NOW < timedelta(hours=12)


def test_tick_ignores_vms_it_does_not_own(monkeypatch):
    gcloud = FakeGcloud({"zone-a": [_node("", owner="someone", state="PREEMPTED")]})
    _tick(monkeypatch, _store(), gcloud, enabled=False)
    assert set(gcloud.verbs()) == {"list"}


@pytest.mark.parametrize(
    ("node", "row", "reason"),
    [
        (_node("r1", state="PREEMPTED"), _row("r1"), "preempted"),
        (_node("r1", age_hours=27), _row("r1", age_hours=27), "timeout"),
        (_node("r1"), _row("r1", reason="drained"), "drained"),
    ],
)
def test_reaps_even_when_disabled(monkeypatch, node, row, reason):
    storage, gcloud = _store(row), FakeGcloud({"zone-a": [node]})
    _tick(monkeypatch, storage, gcloud, enabled=False)
    assert "delete" in gcloud.verbs() and "create" not in gcloud.verbs()
    assert tpu_runs.load_runs(storage)[0]["r1"].end_reason == reason


def test_a_vanished_vm_is_recorded_lost(monkeypatch):
    storage = _store(_row("r1"))
    _tick(monkeypatch, storage, FakeGcloud(), enabled=False)
    assert tpu_runs.load_runs(storage)[0]["r1"].end_reason == "lost"


def test_a_started_vm_that_vanishes_is_lost_at_once(monkeypatch):
    storage = _store(_row("r1", age_hours=0.1))
    _tick(monkeypatch, storage, FakeGcloud(), enabled=False)
    assert tpu_runs.load_runs(storage)[0]["r1"].end_reason == "lost"


def test_a_row_still_being_created_is_not_lost(monkeypatch):
    storage = _store(_row("r1", age_hours=0.1, started=False))
    _tick(monkeypatch, storage, FakeGcloud(), enabled=False)
    assert tpu_runs.load_runs(storage)[0]["r1"].open


def test_boot_script_enforces_the_deadline_before_installing():
    script = tpu_dispatch.BOOT_SCRIPT.read_text()
    assert script.index('date -d "$CITYPODS_TPU_DEADLINE"') < script.index("apt-get update")


def test_boot_script_packs_what_the_launcher_packs():
    assert " ".join(gcp_tpu.SOURCE_PATHS) in tpu_dispatch.BOOT_SCRIPT.read_text()


def test_worker_run_streams_output_and_returns_the_summary(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tpu_vm_agent, "_state_dir", lambda: tmp_path / "state")
    real = subprocess.Popen
    code = """print('working'); print('{"claimed": 2}')"""
    monkeypatch.setattr(
        tpu_vm_agent.subprocess,
        "Popen",
        lambda args, **kwargs: real([sys.executable, "-c", code], **kwargs),
    )
    assert tpu_vm_agent.run_worker_once(60) == (0, {"claimed": 2})
    assert "working" in capsys.readouterr().out


def test_a_worker_about_to_exhaust_memory_is_stopped(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tpu_vm_agent, "_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(tpu_vm_agent, "MEMORY_CHECK_SECONDS", 0.01)
    ready = tmp_path / "helper-started"
    left = iter([8 * 1024**3, None])
    # The helper holds the output open; it has to go too, or the agent would wait for it.
    code = (
        "import pathlib, subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(ready)!r}).touch(); time.sleep(60)"
    )

    def available():
        return next(left, None) if not ready.exists() else 1024**3

    monkeypatch.setattr(tpu_vm_agent, "_available_memory", available)
    real = subprocess.Popen
    monkeypatch.setattr(
        tpu_vm_agent.subprocess,
        "Popen",
        lambda args, **kwargs: real([sys.executable, "-c", code], **kwargs),
    )
    started = time.monotonic()
    status, summary = tpu_vm_agent.run_worker_once(60)
    assert status != 0 and summary == {} and time.monotonic() - started < 30
    assert "1.0 GiB of memory left" in capsys.readouterr().out


def test_available_memory_is_read_from_meminfo(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 49000000 kB\nMemAvailable:   2048 kB\n")
    assert tpu_vm_agent._available_memory(str(meminfo)) == 2048 * 1024
    assert tpu_vm_agent._available_memory(str(tmp_path / "missing")) is None


def test_failed_listing_changes_nothing(monkeypatch):
    storage = _store(_row("r1"))

    def broken(args, *, timeout=900):
        return subprocess.CompletedProcess(args, 1, "", "boom")

    with pytest.raises(tpu_dispatch.DispatchError):
        _tick(monkeypatch, storage, broken)
    assert tpu_runs.load_runs(storage)[0]["r1"].open


def test_dry_run_changes_nothing(monkeypatch):
    storage = _store(_row("r1"))
    writes, gcloud = storage.writes, FakeGcloud()
    _tick(monkeypatch, storage, gcloud, dry_run=True)
    assert storage.writes == writes and set(gcloud.verbs()) == {"list"}


def _hold(**kwargs):
    options = {
        "now": NOW,
        "enabled": True,
        "listed": True,
        "runs": {},
        "committed_dollars": 0.0,
        "cap_dollars": 100.0,
        "hourly_rate": 0.4,
        **kwargs,
    }
    return tpu_dispatch.hold_reason(**options)


def test_gates():
    assert _hold() is None
    assert "TPU_DISPATCH_ENABLED" in _hold(enabled=False)
    assert "not listed" in _hold(listed=False)
    assert "last start" in _hold(now=datetime(2027, 1, 5, 18, tzinfo=UTC))
    assert "budget" in _hold(committed_dollars=99.9)
    assert "drained" in _hold(runs={"a": _row("a", reason="drained")})
    small = _row("a", age_hours=20, reason="drained")
    assert "1 day" in _hold(runs={"a": small})
    assert _hold(runs={"a": _row("a", age_hours=60, reason="drained")}) is None
    busy = _row("a", age_hours=20, reason="drained")
    busy.completed = tpu_dispatch.SMALL_BATCH
    assert _hold(runs={"a": busy}) is None
    # Preemption is normal: go again at once.
    assert _hold(runs={k: _row(k, reason="preempted") for k in "abc"}) is None


def test_repeated_boot_failures_hold_creation_for_a_while():
    failed = {k: _row(k, reason="lost", started=False) for k in "abc"}
    assert "failed" in _hold(runs=failed)
    assert tpu_dispatch.is_failing(failed)
    assert _hold(runs=failed, now=NOW + tpu_dispatch.FAILURE_HOLD * 2) is None


def test_spent_vm_hours_stop_creation_before_the_ledger_notices(monkeypatch):
    storage, gcloud = _store(_row("a", age_hours=900, reason="preempted")), FakeGcloud()
    _tick(monkeypatch, storage, gcloud)
    assert "create" not in gcloud.verbs()


def _work(results, *, deadline_hours=10, slept=None, **kwargs):
    storage = _store(_row("r1", started=False))
    remaining = list(results)
    clock = [NOW]

    def run_once(timeout):
        clock[0] += timedelta(hours=1)
        return remaining.pop(0)

    reason = tpu_vm_agent.work(
        storage,
        run_id="r1",
        deadline=NOW + timedelta(hours=deadline_hours),
        run_once=run_once,
        clock=lambda: clock[0],
        sleep=slept.append if slept is not None else lambda seconds: None,
        **kwargs,
    )
    return reason, tpu_runs.load_runs(storage)[0]["r1"]


def _ok(claimed=32, completed=32, **extra):
    return 0, {"claimed": claimed, "completed": completed, "actual_spend_dollars": 0.5, **extra}


def test_agent_runs_until_drained_and_records_totals():
    reason, row = _work([_ok(), _ok(), _ok(claimed=0, completed=0)])
    assert reason == row.end_reason == "drained"
    assert (row.iterations, row.claimed, row.completed) == (3, 64, 64)
    assert row.spend_dollars == pytest.approx(1.5)
    assert row.started_at


@pytest.mark.parametrize(
    ("results", "kwargs", "reason"),
    [
        ([(2, {"claimed": 1, "aborted": True})] * 4, {}, "error"),
        ([(1, {})] * 4, {}, "error"),
        ([_ok(completed=0), _ok(completed=0)], {}, "error"),
        ([_ok(claimed=0, completed=0, budget_declined=1)] * 4, {}, "budget"),
        ([_ok()], {"max_iterations": 1}, "iteration-limit"),
        # Too little time is left to be worth restoring the state again.
        ([_ok()], {"deadline_hours": 1.5}, "deadline"),
    ],
)
def test_agent_stop_reasons(results, kwargs, reason):
    assert _work(results, **kwargs)[0] == reason


def test_agent_retries_a_refused_first_claim():
    refused = _ok(claimed=0, completed=0, budget_declined=1)
    empty = _ok(claimed=0, completed=0)
    # The count starts over once a run claims something.
    reason, row = _work([refused] * 3 + [_ok()] + [refused] * 3 + [empty])
    assert reason == "drained"
    assert (row.iterations, row.completed) == (8, 32)


def test_agent_rides_out_failed_runs():
    slept = []
    empty = _ok(claimed=0, completed=0)
    # The waits start over after a run that works.
    reason, row = _work([(1, {})] * 3 + [_ok()] + [(1, {}), empty], slept=slept)
    assert reason == "drained"
    assert slept == [300, 600, 1200, 300]
    assert (row.iterations, row.completed) == (6, 32)


def test_agent_retry_wait_stops_at_the_deadline():
    slept = []
    # The run takes one hour, leaving 20 seconds.
    _work(
        [_ok(claimed=0, completed=0, budget_declined=1)],
        deadline_hours=1 + 20 / 3600,
        slept=slept,
    )
    assert slept == [pytest.approx(20)]


@pytest.mark.parametrize(("given", "expected"), [(None, "512"), ("4", "4")])
def test_agent_claims_more_per_run_unless_capped(monkeypatch, tmp_path, given, expected):
    monkeypatch.setattr(tpu_vm_agent.os, "environ", {"CITYPODS_TPU_RUN_ID": "r1"})
    if given:
        tpu_vm_agent.os.environ["CITYPODS_WORKER_MAX_CLAIMS"] = given
    monkeypatch.setattr(tpu_vm_agent.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        tpu_vm_agent.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "value", ""),
    )

    tpu_vm_agent.load_environment()

    assert tpu_vm_agent.os.environ["CITYPODS_WORKER_MAX_CLAIMS"] == expected
    # The environment beats the backend's configured max_claims_per_run.
    from citypods.compute.external_worker import config_from_env

    config = config_from_env("gcp-tpu", site_config=load_site_config("config/site_config.yml"))
    assert config.max_claims == int(expected)


BOTH = ("transcript-asr", "transcript-diarize")


def test_each_class_gets_its_own_vm(monkeypatch):
    storage, gcloud = _store(), FakeGcloud()
    _tick(monkeypatch, storage, gcloud, classes=BOTH)
    created = [c[4] for c in gcloud.calls if c[3] == "create"]
    assert created == ["citypods-auto-v5e", "citypods-auto-v5e-diarize"]
    assert "export CITYPODS_WORKER_WORK_CLASS=transcript-asr\n" in gcloud.scripts[0]
    assert "export CITYPODS_WORKER_WORK_CLASS=transcript-diarize\n" in gcloud.scripts[1]
    rows = tpu_runs.load_runs(storage)[0]
    assert sorted(row.work_class for row in rows.values()) == list(BOTH)


def test_a_drained_queue_holds_only_its_own_class(monkeypatch):
    storage, gcloud = _store(_row("a", reason="drained")), FakeGcloud()
    _tick(monkeypatch, storage, gcloud, classes=BOTH)
    assert [c[4] for c in gcloud.calls if c[3] == "create"] == ["citypods-auto-v5e-diarize"]


def test_an_older_run_log_row_is_a_transcription_vm():
    raw = {
        k: v for k, v in _row("a").to_dict().items() if k not in ("work_class", "running_dollars")
    }
    assert TpuRun.from_dict(raw).work_class == "transcript-asr"


def test_spending_already_in_the_ledger_is_not_counted_again():
    row = _row("a", age_hours=2, reason="preempted")  # one hour
    row.running_dollars = 0.3
    overhead = tpu_runs.overhead_dollars({"a": row}, tpu_runs.Dropped(), NOW, 0.4)
    assert overhead == pytest.approx(0.1)


def test_a_finished_run_replaces_its_running_charge():
    storage = _store(_row("r1", started=False))
    results = [(1, {}), _ok(), _ok(claimed=0, completed=0)]

    def run_once(timeout):
        tpu_runs.mutate_runs(
            storage, lambda rows: setattr(rows["r1"], "running_dollars", 0.2), now=NOW
        )
        return results.pop(0)

    tpu_vm_agent.work(
        storage,
        run_id="r1",
        deadline=NOW + timedelta(hours=10),
        run_once=run_once,
        clock=lambda: NOW,
        sleep=lambda seconds: None,
    )
    row = tpu_runs.load_runs(storage)[0]["r1"]
    # 0.2 from the run that died, then 0.5 reported by each of the others.
    assert (row.spend_dollars, row.running_dollars) == (pytest.approx(1.2), 0.0)


def test_agent_runs_the_class_its_vm_was_created_for(monkeypatch, tmp_path):
    env = {"CITYPODS_TPU_RUN_ID": "r1", "CITYPODS_WORKER_WORK_CLASS": "transcript-diarize"}
    monkeypatch.setattr(tpu_vm_agent.os, "environ", env)
    monkeypatch.setattr(tpu_vm_agent.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(
        tpu_vm_agent.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "value", ""),
    )
    tpu_vm_agent.load_environment()
    assert env["CITYPODS_WORKER_WORK_CLASS"] == "transcript-diarize"
    assert env["CITYPODS_DIARIZE_ENGINE"] == "tpu-jax" and "CITYPODS_ASR_ENGINE" not in env
    assert env["CITYPODS_WORKER_MAX_CLAIMS"] == "20000"
