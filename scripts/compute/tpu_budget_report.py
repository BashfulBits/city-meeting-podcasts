"""Report what the TPU campaign has spent, what is left to do, and what finishing it would cost.

Read-only. ``python -m scripts.compute.tpu_budget_report`` prints JSON (review/80 §7). The budget
ledger counts VM time only, but uploads draw on the same Google credit, so both are estimated here.
Neither is the invoice: Google's billing page is.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from citypods.compute import tpu_runs
from citypods.compute.budget import load_budget_cas, policy_cycle_key
from citypods.compute.policy import backend_policy
from citypods.config import load_site_config
from citypods.statesync import pull_state
from citypods.storage import make_storage
from scripts.compute import gcp_tpu
from scripts.compute.tpu_dispatch import CAMPAIGN_END_AT, STOP_CREATING_AT

# The credit left as read off the billing page, and when. Pass newer values when you have them.
CREDIT_DOLLARS = 234.0
CREDIT_AT = "2026-12-24T00:00:00+00:00"
VM_DOLLARS_PER_HOUR = 0.3773  # Spot v5litepod-1
PREMIUM_DOLLARS_PER_GIB = 0.12
STANDARD_DOLLARS_PER_GIB = 0.085
STANDARD_FREE_GIB = 200.0  # per calendar month, Pacific time
# Audio hours one VM finishes per hour, measured 2026-12-31.
DIARIZE_SPEED = 1435.0
ASR_SPEED = 293.0
OVERHEAD = 1.2  # start-up and reclaimed VMs
UPLOAD_GIB_PER_AUDIO_HOUR = 0.0013  # both kinds of work, measured the same day
UNKNOWN_HOURS = 2.0  # a recording's length when no queued one of its kind has a known length
# Transcripts of an older recipe, redone by the same VMs once everything else is finished.
REFRESH = "transcript-asr-refresh"
PACIFIC = ZoneInfo("America/Los_Angeles")
SPEED = {
    "transcript-diarize": DIARIZE_SPEED,
    "transcript-asr": ASR_SPEED,
    "transcript-asr-comparison": ASR_SPEED,
    REFRESH: ASR_SPEED,
    # Transcribing these for comparison, without waiting for their alignment (review/80 §7).
    "provider-transcript-align": ASR_SPEED,
}


def remaining_work(items: Iterable[dict]) -> dict[str, dict[str, float]]:
    """Queued recordings per work class, with VM hours and dollars to finish them."""
    lengths: dict[str, list[float]] = defaultdict(list)
    for item in items:
        work_class = item.get("work_class")
        if work_class == "transcript-asr" and item.get("refresh"):
            work_class = REFRESH
        elif item.get("state") != "queued":
            continue
        if work_class in SPEED:
            lengths[work_class].append(float(item.get("duration_hours") or 0.0))
    out = {}
    for work_class, hours in lengths.items():
        known = [h for h in hours if h > 0]
        mean = sum(known) / len(known) if known else UNKNOWN_HOURS
        audio = sum(known) + mean * (len(hours) - len(known))  # unknown lengths count as average
        vm_hours = audio / SPEED[work_class] * OVERHEAD
        out[work_class] = {
            "recordings": len(hours),
            "audio_hours": round(audio, 1),
            "vm_hours": round(vm_hours, 1),
            "dollars": round(vm_hours * VM_DOLLARS_PER_HOUR, 2),
            "upload_gib": round(audio * UPLOAD_GIB_PER_AUDIO_HOUR, 1),
        }
    return out


def vm_hours_since(runs: dict[str, tpu_runs.TpuRun], start: datetime, now: datetime) -> float:
    total = 0.0
    for run in runs.values():
        if run.end_reason == "create-failed":
            continue
        begin = max(start, datetime.fromisoformat(run.created_at))
        end = datetime.fromisoformat(run.ended_at) if run.ended_at else now
        total += max(0.0, (end - begin).total_seconds() / 3600)
    return total


def sent_gib(start: datetime, now: datetime) -> float:
    """GiB the project sent to the internet, from Cloud Monitoring."""
    token = subprocess.run(
        ["gcloud", "auth", "print-access-token"], capture_output=True, text=True, check=True
    ).stdout.strip()
    query = urllib.parse.urlencode(
        {
            "filter": 'metric.type="networking.googleapis.com/vm_flow/egress_bytes_count" '
            'AND metric.labels.remote_location_type="EXTERNAL"',
            "interval.startTime": start.isoformat(),
            "interval.endTime": now.replace(minute=0, second=0, microsecond=0).isoformat(),
            "aggregation.alignmentPeriod": "3600s",
            "aggregation.perSeriesAligner": "ALIGN_SUM",
            "aggregation.crossSeriesReducer": "REDUCE_SUM",
        }
    )
    request = urllib.request.Request(
        f"https://monitoring.googleapis.com/v3/projects/{gcp_tpu.PROJECT}/timeSeries?{query}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - fixed https host
        series = json.load(response).get("timeSeries", [])
    return gib_from(series, start)


def standard_dollars(start: datetime, now: datetime, sent=None) -> tuple[float, float]:
    """GiB sent on the Standard tier since *start* and their price, month by month."""
    sent = sent or sent_gib
    gib = dollars = 0.0
    while start < now:
        local = start.astimezone(PACIFIC)
        month = (local.replace(day=1) + timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        end = min(now, month.astimezone(UTC))
        used = sent(start, end)
        gib += used
        dollars += max(0.0, used - STANDARD_FREE_GIB) * STANDARD_DOLLARS_PER_GIB
        start = end
    return gib, dollars


def gib_from(series: list[dict], start: datetime) -> float:
    """Sum the hourly points that begin at or after *start*; the API also returns earlier ones."""
    return (
        sum(
            int(point["value"]["int64Value"])
            for row in series
            for point in row["points"]
            if datetime.fromisoformat(point["interval"]["startTime"]) >= start
        )
        / 2**30
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--credit", type=float, default=CREDIT_DOLLARS)
    parser.add_argument("--credit-at", default=CREDIT_AT, help="when --credit was read (ISO time)")
    parser.add_argument("--standard-since", default="2026-12-31T08:00:00+00:00")
    args = parser.parse_args(argv)
    now = datetime.now(UTC)
    site_config = load_site_config("config/site_config.yml")
    storage = make_storage(site_config, site_config.get("base_url", ""), Path("docs"))

    policy = backend_policy(site_config, "gcp-tpu")
    budget, _etag = load_budget_cas(storage)
    ledger = budget.current_ledger("gcp-tpu", cycle=policy_cycle_key(policy.budget, now))
    runs, dropped = tpu_runs.load_runs(storage)
    rate = policy.budget.estimated_dollars_per_runtime_second * 3600
    committed = ledger.used_units + tpu_runs.overhead_dollars(runs, dropped, now, rate)
    cap = policy.budget.monthly_dollars - policy.budget.reserve_dollars

    with tempfile.TemporaryDirectory() as tmp:
        pull_state(storage, Path(tmp), only_paths=["work.json"])
        listed_at = max(modified for _key, modified in storage.list_objects("state/work.json"))
        work = remaining_work(json.loads((Path(tmp) / "work.json").read_text())["items"])
    nothing = {"recordings": 0, "dollars": 0.0, "upload_gib": 0.0}
    unaligned = work.pop("provider-transcript-align", nothing)
    refresh = work.pop(REFRESH, nothing)
    to_finish = sum(row["dollars"] for row in work.values())

    credit_at = datetime.fromisoformat(args.credit_at)
    standard = datetime.fromisoformat(args.standard_since)
    vm_dollars = vm_hours_since(runs, credit_at, now) * VM_DOLLARS_PER_HOUR
    try:
        premium = sent_gib(credit_at, standard) if credit_at < standard else 0.0
        # Counted from the switch to Standard: an earlier reading does not restart the allowance.
        free, _all = standard_dollars(standard, now)
        charged = _all if credit_at <= standard else _all - standard_dollars(standard, credit_at)[1]
    except Exception as exc:  # noqa: BLE001 - the rest of the report is still useful
        print(f"network use unknown: {type(exc).__name__}: {exc}", file=sys.stderr)
        premium = free = charged = None
    credit_left = None
    if premium is not None:
        credit_left = args.credit - vm_dollars - premium * PREMIUM_DOLLARS_PER_GIB - charged
    cap_left = cap - committed

    def room(*extra: dict) -> float | None:
        """Dollars left after the new work and *extra*: the smaller of cap (VMs) and credit (all).
        Unknown when the network's share is, since the cap alone would look affordable."""
        if credit_left is None:
            return None
        rows = [*work.values(), *extra]
        vms = sum(row["dollars"] for row in rows)
        # As if all of it fell in the month that has used the allowance so far.
        over = max(0.0, free + sum(row["upload_gib"] for row in rows) - STANDARD_FREE_GIB)
        uploads = over * STANDARD_DOLLARS_PER_GIB
        return round(min(cap_left - vms, credit_left - vms - uploads), 2)

    json.dump(
        {
            "at": now.isoformat(timespec="minutes"),
            "budget": {
                "cap": cap,
                "committed": round(committed, 2),
                "left": round(cap_left, 2),
            },
            "credit": {
                "read": args.credit,
                "read_at": args.credit_at,
                "vm_dollars_since": round(vm_dollars, 2),
                "premium_gib_since": None if premium is None else round(premium, 1),
                "standard_gib": None if free is None else round(free, 1),
                "left_estimate": None if credit_left is None else round(credit_left, 2),
            },
            "running_vms": [
                {"name": r.vm_name, "zone": r.zone, "since": r.created_at, "class": r.work_class}
                for r in runs.values()
                if r.open
            ],
            "ended_last_12h": [
                {"name": r.vm_name, "reason": r.end_reason, "hours": round(r.hours(now), 1)}
                for r in runs.values()
                if r.ended_at
                and r.end_reason != "create-failed"
                and (now - datetime.fromisoformat(r.ended_at)).total_seconds() < 12 * 3600
            ],
            "work_listed_at": listed_at.isoformat(timespec="minutes"),
            "run_rows_dropped_hours": round(dropped.hours, 1),  # not in vm_dollars_since
            "work_left": work,
            "dollars_to_finish": round(to_finish, 2),
            "unaligned_provider_meetings": unaligned,
            "old_recipe_transcripts": refresh,
            "room_after": {
                "new_work": room(),
                "new_work_and_unaligned": room(unaligned),
                "new_work_and_old_recipe": room(refresh),
                "everything": room(unaligned, refresh),
            },
            "hours_until_no_new_vms": round((STOP_CREATING_AT - now).total_seconds() / 3600, 1),
            "hours_until_all_vms_end": round((CAMPAIGN_END_AT - now).total_seconds() / 3600, 1),
        },
        sys.stdout,
        indent=2,
    )
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
