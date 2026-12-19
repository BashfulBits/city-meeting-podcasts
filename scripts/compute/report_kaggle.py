"""Report the Kaggle backend: this week's quota ledger and the recent runs (review/73).

Read-only. Prints a markdown section for ``$GITHUB_STEP_SUMMARY`` (or JSON with ``--json``). The
daily ASR worker report covers the other backends; this one stays separate so the Kaggle lane can
change without touching that report.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from citypods.compute import kaggle as kg
from citypods.compute.budget import load_budget_cas, policy_cycle_key
from citypods.compute.policy import backend_policy
from citypods.config import load_site_config
from citypods.storage import make_storage

BACKEND = "kaggle"
RECENT_RUNS = 5


def build_report(storage, site_config: dict, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    policy = backend_policy(site_config, BACKEND)
    cycle = policy_cycle_key(policy.budget, now)
    ledger = load_budget_cas(storage)[0].current_ledger(BACKEND, cycle=cycle)
    runs = sorted(kg.load_runs(storage).values(), key=lambda r: r.created_at, reverse=True)
    recent = []
    for run in runs[:RECENT_RUNS]:
        outcomes = Counter(o.split(":", 1)[0] for o in run.outcomes.values())
        recent.append(
            {
                "run_id": run.run_id,
                "status": run.status,
                "created_at": run.created_at,
                "items": len(run.items),
                "audio_hours": round(sum(i.duration_s for i in run.items) / 3600, 1),
                "outcomes": dict(outcomes),
                "quota_seconds_used": run.quota_seconds_used,
            }
        )
    return {
        "cycle": cycle,
        "weekly_units": policy.budget.monthly_dollars,
        "reserve_units": policy.budget.reserve_units,
        "used_units": round(ledger.used_units, 1),
        "inflight": len(ledger.inflight),
        "active_runs": sum(1 for r in runs if r.active),
        "recent_runs": recent,
    }


def markdown(report: dict) -> str:
    hours = lambda seconds: f"{float(seconds) / 3600:.2f}h"  # noqa: E731
    lines = [
        "## Kaggle T4 x2",
        "",
        f"- weekly cycle `{report['cycle']}`: `{hours(report['used_units'])}` of "
        f"`{hours(report['weekly_units'])}` planned/used, "
        f"reserve `{hours(report['reserve_units'])}`, "
        f"`{report['inflight']}` reservation(s) in flight",
        f"- active runs: `{report['active_runs']}`",
    ]
    for run in report["recent_runs"]:
        used = run["quota_seconds_used"]
        lines.append(
            f"- `{run['run_id']}` {run['status']}: `{run['items']}` items, "
            f"`{run['audio_hours']}` audio-h, outcomes `{run['outcomes']}`"
            + (f", kernel wall `{hours(used)}`" if used else "")
        )
    if not report["recent_runs"]:
        lines.append("- no runs yet")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-config", default="config/site_config.yml")
    parser.add_argument("--output-dir", default="docs")
    parser.add_argument("--base-url")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    site_config = load_site_config(args.site_config)
    storage = make_storage(
        site_config, args.base_url or site_config.get("base_url", ""), Path(args.output_dir)
    )
    if storage is None or not getattr(storage, "cas_capable", False):
        print("kaggle report needs CAS-capable routing storage")
        return 1
    report = build_report(storage, site_config)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
