"""One tick of the unattended Spot TPU transcription dispatcher (review/72 §16).

    python scripts/compute/tpu_dispatch.py tick [--dry-run]   # reap, then maybe create one VM
    python scripts/compute/tpu_dispatch.py log                # print the run log

A tick is stateless: it reads the TPU VMs that exist and the run log, ends and deletes VMs that are
finished, preempted or too old, and, if fewer than ``MAX_VMS`` are left and every gate passes,
creates one Spot ``v5litepod-1`` that installs the dispatching commit, transcribes and deletes
itself. It only ever touches VMs carrying its own label, never a hand-launched or diarization VM.

Creating needs ``TPU_DISPATCH_ENABLED=true``. Reaping does not.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from citypods.compute import tpu_runs
from citypods.compute.budget import load_budget_cas, policy_cycle_key
from citypods.compute.policy import backend_policy, backend_settings
from citypods.compute.tpu_runs import TpuRun
from scripts.compute import gcp_tpu

VM_NAME = "citypods-auto-v5e"
# Claims are leased and record commits merge, so workers can run side by side. Two is what the
# remaining transcripts need before the credit expires. Transcription comes first: it is offered
# capacity and budget before diarization in every tick.
VM_CLASSES = {
    VM_NAME: "transcript-asr",
    f"{VM_NAME}-2": "transcript-asr",
    f"{VM_NAME}-diarize": "transcript-diarize",
}
OWNER_LABEL = "citypods-dispatch"
OWNER_VALUE = "auto"
RUN_LABEL = "citypods-run"
BOOT_SCRIPT = Path(__file__).with_name("tpu_vm_boot.sh")
REPO_URL = "https://github.com/BashfulBits/city-meeting-podcasts"
ENABLED_ENV = "TPU_DISPATCH_ENABLED"

# The GCP credit expires 2027-01-06. No VM starts after the first time and none works after the
# second, so the last VM is gone well before the credit is.
STOP_CREATING_AT = datetime(2027, 1, 5, 18, tzinfo=UTC)
CAMPAIGN_END_AT = datetime(2027, 1, 5, 23, tzinfo=UTC)
VM_MAX_HOURS = 24
# A row is written just before its VM is created, so a young one that never started may have no VM
# yet.
CREATE_GRACE = timedelta(minutes=20)
# The VM stops itself at its deadline; the dispatcher deletes it this much later if it has not.
REAP_GRACE = timedelta(hours=2)
# After a VM finds nothing to claim, wait before paying for another install and state restore.
DRAINED_BACKOFF = timedelta(hours=6)
# A VM that drained after fewer recordings than this found only a trickle of new work, which the
# free GitHub workers cover: wait much longer before paying to look again.
SMALL_BATCH = 20
SMALL_BATCH_BACKOFF = timedelta(hours=24)
# Do not start a VM the remaining budget could not run for this long.
MIN_VM_HOURS = 0.5
# This many failed VMs in a row stops creation for a while, so a broken boot cannot keep spending.
# Kept short because an outage that has passed would otherwise idle the campaign.
FAILURE_LIMIT = 3
FAILURE_HOLD = timedelta(hours=3)
# How long a zone that took a VM away is tried only after the others.
RECLAIMED_ZONE_BACKOFF = timedelta(hours=6)


class DispatchError(RuntimeError):
    """The tick could not read or change cloud state."""


@dataclass(frozen=True)
class Vm:
    name: str
    zone: str
    state: str
    run_id: str
    created_at: datetime | None


def _gcloud(args: list[str], *, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    command = gcp_tpu.gcloud(*args)
    print("$ " + shlex.join(command), flush=True)
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout)


def _parse_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    # The API returns nanoseconds, which fromisoformat does not accept.
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", raw))


def list_vms(zones: tuple[str, ...]) -> list[Vm]:
    """The dispatcher's own VMs. A zone that cannot be listed fails the tick: treating it as empty
    would mark a running VM lost and create a second one."""
    vms: list[Vm] = []
    for zone in zones:
        done = _gcloud(["compute", "tpus", "tpu-vm", "list", f"--zone={zone}", "--format=json"])
        if done.returncode:
            raise DispatchError(f"list in {zone} failed: {done.stderr.strip()[-500:]}")
        for node in json.loads(done.stdout or "[]"):
            labels = node.get("labels") or {}
            if labels.get(OWNER_LABEL) != OWNER_VALUE:
                continue
            vms.append(
                Vm(
                    name=node["name"].rsplit("/", 1)[-1],
                    zone=zone,
                    state=str(node.get("state", "")),
                    run_id=labels.get(RUN_LABEL, ""),
                    created_at=_parse_time(node.get("createTime")),
                )
            )
    return vms


def delete_vm(vm: Vm) -> None:
    done = _gcloud(["compute", "tpus", "tpu-vm", "delete", vm.name, f"--zone={vm.zone}", "--quiet"])
    if done.returncode and "NOT_FOUND" not in done.stderr:
        raise DispatchError(f"delete {vm.name} in {vm.zone} failed: {done.stderr.strip()[-500:]}")


def reap_reason(vm: Vm, runs: dict[str, TpuRun], now: datetime) -> str | None:
    """Why *vm* should be deleted now, or ``None`` to leave it running."""
    row = runs.get(vm.run_id)
    if vm.state in ("DELETING",):
        return None
    if row is not None and not row.open:
        return row.end_reason
    if vm.state in ("PREEMPTED", "TERMINATED", "STOPPING", "STOPPED"):
        return tpu_runs.PREEMPTED
    if now >= CAMPAIGN_END_AT:
        return tpu_runs.DEADLINE
    if vm.created_at and now - vm.created_at > timedelta(hours=VM_MAX_HOURS) + REAP_GRACE:
        return tpu_runs.TIMEOUT
    return None


def reap(storage, vms: list[Vm], *, now: datetime, dry_run: bool) -> list[Vm]:
    """End and delete finished VMs, close the rows of vanished ones, return the VMs still alive."""
    runs, _dropped = tpu_runs.load_runs(storage)
    doomed = {vm: reason for vm in vms if (reason := reap_reason(vm, runs, now)) is not None}
    live_ids = {vm.run_id for vm in vms}
    lost = [
        run.run_id
        for run in runs.values()
        if run.open
        and run.run_id not in live_ids
        and (run.started_at or now - datetime.fromisoformat(run.created_at) > CREATE_GRACE)
    ]
    for vm, reason in doomed.items():
        print(f"[tpu-dispatch] deleting {vm.name} in {vm.zone}: {reason}", flush=True)
    for run_id in lost:
        print(f"[tpu-dispatch] run {run_id} has no VM and no end report: lost", flush=True)
    if dry_run:
        return [vm for vm in vms if vm not in doomed]
    for vm in doomed:
        delete_vm(vm)
    if doomed or lost:

        def close(rows: dict[str, TpuRun]) -> None:
            for vm, reason in doomed.items():
                if vm.run_id in rows:
                    rows[vm.run_id].end(now, reason)
            for run_id in lost:
                if run_id in rows:
                    rows[run_id].end(now, tpu_runs.LOST)

        tpu_runs.mutate_runs(storage, close, now=now)
    return [vm for vm in vms if vm not in doomed]


def hold_reason(
    *,
    now: datetime,
    enabled: bool,
    listed: bool,
    runs: dict[str, TpuRun],
    committed_dollars: float,
    cap_dollars: float,
    hourly_rate: float,
    work_class: str = "transcript-asr",
) -> str | None:
    """Why no VM may be created now for *work_class*, or ``None`` to create one.

    ``runs`` holds that class's rows only: one queue being empty says nothing about the other."""
    if not enabled:
        return f"{ENABLED_ENV} is not true"
    if not listed:
        return f"{work_class} is not listed under compute_backends.gcp-tpu.tasks"
    if now >= STOP_CREATING_AT:
        return f"past {STOP_CREATING_AT:%Y-%m-%d %H:%M} UTC, the last start before the credit ends"
    if cap_dollars - committed_dollars < MIN_VM_HOURS * hourly_rate:
        return f"budget spent: ${committed_dollars:.2f} of ${cap_dollars:.2f}"
    ended = _ended(runs)
    if ended:
        last = ended[-1]
        since = now - datetime.fromisoformat(last.ended_at)
        small = last.end_reason == tpu_runs.DRAINED and last.completed < SMALL_BATCH
        backoff = SMALL_BATCH_BACKOFF if small else DRAINED_BACKOFF
        if last.end_reason in (tpu_runs.DRAINED, tpu_runs.BUDGET) and since < backoff:
            return f"the last VM ended {last.end_reason}; waiting until {backoff} has passed"
        recent = ended[-FAILURE_LIMIT:]
        if (
            len(recent) == FAILURE_LIMIT
            and all(run.is_failure for run in recent)
            and since < FAILURE_HOLD
        ):
            return f"the last {FAILURE_LIMIT} VMs failed; see the run log and Cloud Logging"
    return None


def _ended(runs: dict[str, TpuRun]) -> list[TpuRun]:
    """Finished VMs, oldest first. A failed creation says nothing about how VMs behave."""
    return sorted(
        (r for r in runs.values() if not r.open and r.end_reason != tpu_runs.CREATE_FAILED),
        key=lambda run: run.ended_at or "",
    )


def order_zones(zones: tuple[str, ...], runs: dict[str, TpuRun], now: datetime) -> tuple[str, ...]:
    """*zones* with those that recently took a VM away last, the longest ago first.

    A new VM needs 5 to 7 minutes before it works, so going straight back to a zone that has just
    reclaimed one tends to pay for a start and get nothing."""
    lost_at: dict[str, datetime] = {}
    for run in _ended(runs):  # oldest first, so the latest loss stays
        ended = datetime.fromisoformat(run.ended_at)
        if (
            run.end_reason in (tpu_runs.PREEMPTED, tpu_runs.LOST)
            and now - ended < RECLAIMED_ZONE_BACKOFF
        ):
            lost_at[run.zone] = ended
    never = datetime.min.replace(tzinfo=now.tzinfo)
    return tuple(sorted(zones, key=lambda zone: lost_at.get(zone, never)))


def is_failing(runs: dict[str, TpuRun]) -> bool:
    recent = _ended(runs)[-FAILURE_LIMIT:]
    return len(recent) == FAILURE_LIMIT and all(run.is_failure for run in recent)


def unspent_dollars(runs: dict[str, TpuRun], now: datetime, hourly_rate: float) -> float:
    """What the running VMs may still spend before their deadlines, on top of what is committed."""
    total = 0.0
    for run in runs.values():
        if not run.open:
            continue
        deadline = (
            datetime.fromisoformat(run.deadline)
            if run.deadline
            else datetime.fromisoformat(run.created_at) + timedelta(hours=VM_MAX_HOURS)
        )
        total += max(timedelta(0), deadline - now).total_seconds() / 3600 * hourly_rate
    return total


def startup_script(env: dict[str, str]) -> str:
    """``tpu_vm_boot.sh`` with this run's settings written in as shell variables."""
    shebang, body = BOOT_SCRIPT.read_text().split("\n", 1)
    exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in env.items())
    return f"{shebang}\n{exports}{body}"


def create_vm(
    storage,
    *,
    zones: tuple[str, ...],
    sha: str,
    now: datetime,
    budget_hours: float,
    name: str = VM_NAME,
    work_class: str = "transcript-asr",
    max_claims: int | None = None,
    max_iterations: int | None = None,
) -> str | None:
    """Create one Spot VM in the first zone with capacity. Returns its zone, or ``None``."""
    hours = min(VM_MAX_HOURS, budget_hours)
    deadline = min(now + timedelta(hours=hours), CAMPAIGN_END_AT)
    for index, zone in enumerate(zones):
        # Each VM of a tick needs its own id: a zone's index alone repeats for the next VM.
        slot = list(VM_CLASSES).index(name)
        run_id = f"auto-{now:%Y%m%dt%H%M%S}z-{index}" + (f"-{slot}" if slot else "")
        env = {
            "CITYPODS_SHA": sha,
            "CITYPODS_REPO_URL": REPO_URL,
            "CITYPODS_TPU_RUN_ID": run_id,
            "CITYPODS_TPU_VM_NAME": name,
            "CITYPODS_TPU_ZONE": zone,
            "CITYPODS_GCP_PROJECT": gcp_tpu.PROJECT,
            "CITYPODS_TPU_DEADLINE": deadline.isoformat(),
            "CITYPODS_WORKER_WORK_CLASS": work_class,
        }
        if max_claims:
            env["CITYPODS_WORKER_MAX_CLAIMS"] = str(max_claims)
        if max_iterations:
            env["CITYPODS_TPU_MAX_ITERATIONS"] = str(max_iterations)
        row = TpuRun(
            run_id,
            name,
            zone,
            sha,
            now.isoformat(),
            deadline=deadline.isoformat(),
            work_class=work_class,
        )
        # Recorded before the VM exists, so no VM can run unrecorded.
        tpu_runs.mutate_runs(storage, lambda rows, row=row: rows.update({row.run_id: row}), now=now)
        attempted = time.monotonic()
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "startup.sh"
            script.write_text(startup_script(env))
            command = [
                arg
                for arg in gcp_tpu.vm_create_command(name, zone)[1:]  # _gcloud adds "gcloud"
                if not arg.startswith(("--project=", "--labels="))
            ]
            command += [
                f"--labels=campaign={gcp_tpu.CAMPAIGN_LABEL},"
                f"{OWNER_LABEL}={OWNER_VALUE},{RUN_LABEL}={run_id}",
                f"--metadata-from-file=startup-script={script}",
            ]
            try:
                done = _gcloud(command)
                error = done.stderr.strip() if done.returncode else ""
            except subprocess.TimeoutExpired:
                error = "create timed out"
        if not error:
            print(f"[tpu-dispatch] created {name} in {zone} as {run_id}", flush=True)
            return zone
        print(f"[tpu-dispatch] create in {zone} failed: {error[-500:]}", flush=True)
        ended_at = now + timedelta(seconds=time.monotonic() - attempted)
        _discard_failed(storage, run_id, zone, now=ended_at)
        if "PERMISSION_DENIED" in error:
            raise DispatchError(f"create in {zone} was refused: {error[-500:]}")
    return None


def _discard_failed(storage, run_id: str, zone: str, *, now: datetime) -> None:
    """Clean up after a failed creation. A half-made node bills, so it is deleted and its row
    kept. Only a node carrying this run's label counts: a same-named VM made by someone else is
    left alone."""
    half_made = [vm for vm in list_vms((zone,)) if vm.run_id == run_id]
    for vm in half_made:
        delete_vm(vm)

    def settle(rows: dict[str, TpuRun]) -> None:
        if half_made and run_id in rows:
            rows[run_id].end(now, tpu_runs.CREATE_FAILED)
        else:
            rows.pop(run_id, None)

    tpu_runs.mutate_runs(storage, settle, now=now)


def _site_config() -> dict:
    from citypods.config import load_site_config

    return load_site_config("config/site_config.yml")


def _storage(site_config: dict):
    from citypods.storage import make_storage

    storage = make_storage(site_config, site_config.get("base_url", ""), Path("docs"))
    if storage is None or not getattr(storage, "cas_capable", False):
        raise DispatchError("the dispatcher needs CAS-capable routing storage")
    return storage


def tick(
    storage,
    site_config: dict,
    *,
    now: datetime,
    sha: str,
    enabled: bool,
    zones: tuple[str, ...] = gcp_tpu.DEFAULT_ZONES,
    max_claims: int | None = None,
    max_iterations: int | None = None,
    dry_run: bool = False,
) -> int:
    live = reap(storage, list_vms(zones), now=now, dry_run=dry_run)
    runs, dropped = tpu_runs.load_runs(storage)
    for vm in live:
        print(f"[tpu-dispatch] {vm.name} in {vm.zone} is {vm.state}")
    held: set[str] = set()
    for name, work_class in VM_CLASSES.items():
        # One new VM per class and tick, so a broken boot is seen before it is repeated.
        if name in {vm.name for vm in live} or work_class in held:
            continue
        held.add(work_class)
        runs, dropped = tpu_runs.load_runs(storage)
        _maybe_create(
            storage,
            site_config,
            runs,
            dropped,
            name=name,
            work_class=work_class,
            now=now,
            sha=sha,
            enabled=enabled,
            zones=zones,
            max_claims=max_claims,
            max_iterations=max_iterations,
            dry_run=dry_run,
        )
    runs, _dropped = tpu_runs.load_runs(storage)
    # A red run is how a broken dispatcher gets noticed.
    failing = any(is_failing(_of_class(runs, name)) for name in held)
    return 1 if enabled and failing else 0


def _of_class(runs: dict[str, TpuRun], work_class: str) -> dict[str, TpuRun]:
    return {run_id: run for run_id, run in runs.items() if run.work_class == work_class}


def _maybe_create(
    storage,
    site_config: dict,
    runs: dict[str, TpuRun],
    dropped: tpu_runs.Dropped,
    *,
    name: str,
    work_class: str,
    now: datetime,
    sha: str,
    enabled: bool,
    zones: tuple[str, ...],
    max_claims: int | None,
    max_iterations: int | None,
    dry_run: bool,
) -> None:
    policy = backend_policy(site_config, "gcp-tpu")
    budget, _etag = load_budget_cas(storage)
    ledger = budget.current_ledger("gcp-tpu", cycle=policy_cycle_key(policy.budget, now))
    # The ledger is charged per claim, by dispatcher and hand-launched VMs alike. The run log adds
    # what the dispatcher's VMs cost on top of their claims.
    rate = policy.budget.estimated_dollars_per_runtime_second * 3600
    committed = ledger.used_units + tpu_runs.overhead_dollars(runs, dropped, now, rate)
    cap = policy.budget.monthly_dollars - policy.budget.reserve_dollars
    tasks = backend_settings(site_config, "gcp-tpu").get("tasks") or {}
    ahead = unspent_dollars(runs, now, rate)
    print(f"[tpu-dispatch] ${committed:.2f} of ${cap:.2f} committed, ${ahead:.2f} still ahead")
    committed += ahead
    reason = hold_reason(
        now=now,
        enabled=enabled,
        listed=work_class in tasks,
        runs=_of_class(runs, work_class),
        committed_dollars=committed,
        cap_dollars=cap,
        hourly_rate=rate,
        work_class=work_class,
    )
    if reason:
        print(f"[tpu-dispatch] not creating a {work_class} VM: {reason}")
        return
    if dry_run:
        print(f"[tpu-dispatch] dry run: would create {name} for {work_class}")
        return
    zone = create_vm(
        storage,
        zones=order_zones(zones, runs, now),
        sha=sha,
        now=now,
        budget_hours=(cap - committed) / rate,
        name=name,
        work_class=work_class,
        max_claims=max_claims,
        max_iterations=max_iterations,
    )
    if zone is None:
        print("[tpu-dispatch] no zone had capacity; the next tick tries again")


def _head_sha() -> str:
    done = subprocess.run(
        ["git", "-C", str(gcp_tpu.REPO_ROOT), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("tick", "log"))
    parser.add_argument("--dry-run", action="store_true", help="change nothing")
    parser.add_argument("--sha", help="pushed commit the VM installs (default: HEAD)")
    parser.add_argument("--zones", type=gcp_tpu._parse_zones, default=gcp_tpu.DEFAULT_ZONES)
    parser.add_argument("--max-claims", type=int, help="cap items per worker run (testing)")
    parser.add_argument("--max-iterations", type=int, help="cap worker runs per VM (testing)")
    args = parser.parse_args(argv)
    site_config = _site_config()
    storage = _storage(site_config)
    if args.step == "log":
        runs, dropped = tpu_runs.load_runs(storage)
        print(
            json.dumps(
                {
                    "dropped": asdict(dropped),
                    "runs": [run.to_dict() for _id, run in sorted(runs.items())],
                },
                indent=2,
            )
        )
        return 0
    return tick(
        storage,
        site_config,
        now=datetime.now(UTC),
        sha=args.sha or _head_sha(),
        enabled=os.environ.get(ENABLED_ENV, "").strip().lower() == "true",
        zones=args.zones,
        max_claims=args.max_claims,
        max_iterations=args.max_iterations,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
