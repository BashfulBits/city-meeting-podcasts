#!/usr/bin/env python3
"""Report where packed LLM work loses items and requests (review/78 §10.4). Read-only.

Reads the packet record under ``llm_packing/`` for one UTC day and the days up to it, and the v2
Worker's per-route refusals for that day. Findings are split by who has to act: **route health**
(operational), **prompt, processing and flow** (our code) and **cannot tell**.

Needs the B2 environment (``b2_from_env``) and ``LLM_DISPATCH_V2_URL`` /
``LLM_DISPATCH_V2_AUTH_TOKEN``. ``scripts/llm_budget_monitor.py`` puts the top findings in its
issue.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from citypods.compute.llm_lanes import load_lanes  # noqa: E402
from citypods.compute.llm_packing import PREFIX  # noqa: E402
from scripts.llm_budget_monitor import (  # noqa: E402
    WORKER_CATALOG,
    fetch_stats,
    yesterday,
)

# A difference this large between routes, in completion or valid share, is the route's.
ROUTE_GAP = 0.20
# Jobs needed on each side before routes are compared.
MIN_JOBS = 20
# A loss below this share of a lane's items is noise, not a finding.
MIN_LOSS_SHARE = 0.05
# Above this share of jobs with no count, a group's valid-item measures are not shown.
MAX_UNCOUNTED_SHARE = 0.1
TIMEOUT_SHARE = 0.5
MIN_TIMEOUTS = 5
# `/v2/stats` refusals of one class on one route in a day that are worth listing.
MIN_REFUSALS = 5
MAX_ATTEMPTS_PER_COMPLETED = 1.5
# boto3 keeps 10 connections to the bucket; more workers would only open and drop extra ones.
READ_WORKERS = 10
# Refusals in /v2/stats that mean the route, not the request, needs attention.
ROUTE_CLASSES = ("own_tpm", "provider_response_timeout", "job_unroutable")
# Lanes whose producer records how many items it accepted.
COUNTED_LANES = frozenset(
    {"judge:anchor", "judge:sibling", "judge:adjudicator", "chapter-titles", "chapter-locator"}
)
# Lanes that fill a packet from a shared queue. The others send one meeting's work, whatever size.
QUEUE_PACKED_LANES = frozenset({"judge:anchor", "judge:sibling", "judge:adjudicator"})
# Not checked per item: a chapter may rightly get no tag.
ASSUMED_LANES = frozenset({"topic-tags:tagger"})
BUCKETS = ((1, "1"), (5, "2-5"), (15, "6-15"), (25, "16-25"), (50, "26-50"))
SECTIONS = (
    ("route", "Route health (operational)"),
    ("flow", "Prompt, processing and flow (our code)"),
    ("unknown", "Cannot tell"),
)


def read_rows(storage: Any, first: date, last: date) -> list[dict[str, Any]]:
    """Every row written in the day folders ``first`` to ``last``.

    A day holds thousands of small objects, so they are read ``READ_WORKERS`` at a time: one at a
    time took the daily report past its job's time limit (2026-12-30).
    """
    keys = [
        key
        for n in range((last - first).days + 1)
        for key, _modified in storage.list_objects(
            f"{PREFIX}{(first + timedelta(days=n)).isoformat()}/"
        )
    ]

    def read(key: str) -> bytes:
        found = storage.get_bytes(key)
        if found is None:
            raise FileNotFoundError(key)
        return found[0]

    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        return [
            json.loads(line)
            for body in pool.map(read, keys)
            for line in body.decode("utf-8").splitlines()
            if line.strip()
        ]


def bucket_of(items: Any) -> str:
    count = items if isinstance(items, int) else 1
    return next((label for top, label in BUCKETS if count <= top), "51+")


def jobs_from_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One record per job, with its accepted items (``None`` where nothing counted them)."""
    jobs: dict[str, Mapping[str, Any]] = {}
    parts: dict[str, dict[str, int]] = defaultdict(dict)
    abstained: dict[str, dict[str, int]] = defaultdict(dict)
    for row in sorted(rows, key=lambda row: str(row.get("at"))):
        if row.get("kind") == "valid":
            parts[str(row.get("recipe_hash"))].update(row.get("parts") or {})
            abstained[str(row.get("recipe_hash"))].update(row.get("abstained") or {})
        elif not row.get("kind") and row.get("job_id"):
            jobs[str(row["job_id"])] = row
    # A recipe's counts belong to its latest completed job.
    owner = {
        str(row.get("recipe_hash")): job_id
        for job_id, row in sorted(jobs.items(), key=lambda item: str(item[1].get("at")))
        if row.get("result") == "completed"
    }
    result = []
    for job_id, row in jobs.items():
        lane = str(row.get("purpose") or "(unknown)")
        items = row.get("items") if isinstance(row.get("items"), int) else None
        size = items if items is not None else 1
        recipe = str(row.get("recipe_hash"))
        passed = 0
        if row.get("result") != "completed":
            valid: int | None = 0
        elif owner.get(recipe) == job_id and recipe in parts:
            valid = min(sum(parts[recipe].values()), size)
            passed = sum(abstained[recipe].values())
        elif lane in COUNTED_LANES:
            valid = None
        else:
            valid = size
        result.append(
            {
                "day": str(row.get("at"))[:10],
                "lane": lane,
                "rung": row.get("rung"),
                "route": str(row.get("route_id") or "(none)"),
                "bucket": bucket_of(items),
                "items": size,
                "valid": valid,
                "abstained": passed,
                "result": row.get("result"),
                "attempts": max(int(row.get("attempts") or 1), 1),
                "busy_ms": row.get("busy_ms"),
                "input_tokens": row.get("input_tokens"),
                "output_tokens": row.get("output_tokens"),
                "timeouts": list(row.get("response_timeout_routes") or []),
                "oversize": bool(row.get("size_excluded_routes"))
                or row.get("terminal_reason") == "split_required",
            }
        )
    return result


def _percentile(values: Sequence[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)) - 1, 0)]


def _ratio(top: float, bottom: float) -> float | None:
    return round(top / bottom, 3) if bottom else None


def measure(jobs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The §10.2 measures for one group of jobs.

    Uncounted completed jobs are left out of ratios; where there are many, the valid-item measures
    are ``None``, since only the failures would be left in them.
    """
    known = [job for job in jobs if job["valid"] is not None]
    done = [job for job in known if job["result"] == "completed"]
    valid = sum(job["valid"] for job in known)
    busy = [job["busy_ms"] / 1000 for job in jobs if job["busy_ms"] is not None]
    tokens = {
        name: _ratio(
            sum(job[name] for job in done if job[name] is not None),
            sum(job["valid"] for job in done if job[name] is not None),
        )
        for name in ("input_tokens", "output_tokens")
    }
    result = {
        "jobs": len(jobs),
        "uncounted": len(jobs) - len(known),
        "valid_items": valid,
        "abstained": sum(job["abstained"] for job in known),
        "valid_per_attempt": _ratio(valid, sum(job["attempts"] for job in known)),
        "valid_share": _ratio(sum(job["valid"] for job in done), sum(job["items"] for job in done)),
        "completion": _ratio(sum(job["result"] == "completed" for job in jobs), len(jobs)),
        "busy_p50_s": _percentile(busy, 0.5),
        "busy_p90_s": _percentile(busy, 0.9),
        "input_tokens_per_valid": tokens["input_tokens"],
        "output_tokens_per_valid": tokens["output_tokens"],
    }
    if len(jobs) - len(known) > MAX_UNCOUNTED_SHARE * len(jobs):
        for name in ("valid_items", "valid_per_attempt", "valid_share"):
            result[name] = None
    return result


def _lost(jobs: Iterable[Mapping[str, Any]]) -> int:
    return sum(job["items"] - job["valid"] for job in jobs if job["valid"] is not None)


def _wasted(jobs: Iterable[Mapping[str, Any]]) -> int:
    return sum(job["attempts"] - 1 for job in jobs)


def _finding(section: str, lane: str, detail: str, *, lost=0, wasted=0, route=None) -> dict:
    return {
        "section": section,
        "lane": lane,
        "route": route,
        "detail": detail,
        "items_lost": lost,
        "attempts_wasted": wasted,
    }


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def lane_findings(lane: str, jobs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The findings one lane's jobs support for a day."""
    findings: list[dict[str, Any]] = []
    by_route: dict[str, list] = defaultdict(list)
    for job in jobs:
        by_route[job["route"]].append(job)

    # Routes are compared only on work of the same size.
    gaps: dict[str, list[str]] = defaultdict(list)
    gap_jobs: dict[str, list] = defaultdict(list)
    compared: dict[str, list] = defaultdict(list)
    for bucket in dict.fromkeys(job["bucket"] for job in jobs):
        here = {
            route: [job for job in routed if job["bucket"] == bucket]
            for route, routed in by_route.items()
            if route != "(none)"
        }
        here = {route: group for route, group in here.items() if len(group) >= MIN_JOBS}
        if len(here) < 2:
            continue
        for route, group in here.items():
            compared[route] += group
            mine = measure(group)
            others = measure([j for other, g in here.items() if other != route for j in g])
            for key, label in (("completion", "completion"), ("valid_share", "valid share")):
                if mine[key] is None or others[key] is None:
                    continue
                # Rounded so a gap of exactly 20 points is not lost to floating point.
                if round(others[key] - mine[key], 6) >= ROUTE_GAP:
                    gaps[route].append(
                        f"{label} {_pct(mine[key])} against {_pct(others[key])} at size {bucket}"
                    )
                    gap_jobs[route] += [j for j in group if j not in gap_jobs[route]]
    for route, reasons in gaps.items():
        findings.append(
            _finding(
                "route",
                lane,
                "; ".join(reasons),
                lost=_lost(gap_jobs[route]),
                wasted=_wasted(gap_jobs[route]),
                route=route,
            )
        )

    timeouts = Counter(route for job in jobs for route in job["timeouts"])
    total = sum(timeouts.values())
    # ``by_route`` holds only each job's last route, so the timed-out routes count too.
    if total >= MIN_TIMEOUTS and len({*by_route, *timeouts}) > 1:
        route, count = timeouts.most_common(1)[0]
        if count > TIMEOUT_SHARE * total:
            findings.append(
                _finding(
                    "route",
                    lane,
                    f"{count} of the lane's {total} response timeouts",
                    wasted=count,
                    route=route,
                )
            )

    # Over all items sent, so uncounted completed jobs cannot make the loss look total. A shared
    # loss speaks only for the jobs that were compared; the rest cannot be told apart.
    in_both = [job for group in compared.values() for job in group]
    others = [job for job in jobs if job not in in_both]
    if not gaps and len(compared) >= 2:
        sent, lost = sum(job["items"] for job in in_both), _lost(in_both)
        if lost >= MIN_LOSS_SHARE * sent:
            findings.append(
                _finding(
                    "flow",
                    lane,
                    f"{_pct(lost / sent)} of items lost, alike on {len(compared)} routes",
                    lost=lost,
                    wasted=_wasted(in_both),
                )
            )
    sent, lost = sum(job["items"] for job in others), _lost(others)
    if sent and lost >= MIN_LOSS_SHARE * sent:
        why = "one route" if len(by_route) == 1 else f"under {MIN_JOBS} jobs on a second route"
        findings.append(
            _finding(
                "unknown",
                lane,
                f"{_pct(lost / sent)} of items lost, with {why} to compare",
                lost=lost,
                wasted=_wasted(others),
            )
        )

    if len(jobs) < MIN_JOBS:
        return findings
    oversize = [job for job in jobs if job["oversize"]]
    if len(oversize) >= MIN_LOSS_SHARE * len(jobs):
        findings.append(
            _finding(
                "flow",
                lane,
                f"{len(oversize)} of {len(jobs)} jobs were too large for a route or had to split",
                lost=_lost(oversize),
                wasted=_wasted(oversize),
            )
        )
    completed = sum(job["result"] == "completed" for job in jobs)
    attempts = sum(job["attempts"] for job in jobs)
    if completed and attempts / completed > MAX_ATTEMPTS_PER_COMPLETED:
        findings.append(
            _finding(
                "flow",
                lane,
                f"{attempts / completed:.1f} attempts per completed job",
                wasted=_wasted(jobs),
            )
        )
    sizes = [job["items"] for job in jobs]
    usual, median = _percentile(sizes, 0.9), _percentile(sizes, 0.5)
    if lane in QUEUE_PACKED_LANES and usual >= 4 and median < usual / 2:
        findings.append(
            _finding(
                "flow",
                lane,
                f"half the packets hold {median} items or fewer; a tenth hold {usual} or more",
            )
        )
    return findings


def stats_findings(
    failures: Iterable[Mapping[str, Any]], routes: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    findings = []
    for row in failures:
        name, count = str(row.get("failure_class") or ""), int(row.get("count") or 0)
        if name not in ROUTE_CLASSES or count < MIN_REFUSALS:
            continue
        route = str(row.get("route_id"))
        model = routes.get(route, {}).get("model", "?")
        findings.append(
            _finding("route", "", f"`{name}` {count} times ({model})", wasted=count, route=route)
        )
    return findings


def build_report(
    rows: Sequence[Mapping[str, Any]],
    day: date,
    days: int,
    *,
    failures: Sequence[Mapping[str, Any]] = (),
    routes: Mapping[str, Mapping[str, Any]] | None = None,
    lanes: Iterable[str] = (),
) -> dict[str, Any]:
    first = (day - timedelta(days=days - 1)).isoformat()
    window = [job for job in jobs_from_rows(rows) if first <= job["day"] <= day.isoformat()]
    today = [job for job in window if job["day"] == day.isoformat()]
    summary, detail, findings = [], [], []
    for lane in sorted({*lanes, *(job["lane"] for job in window)}):
        mine = [job for job in today if job["lane"] == lane]
        # The period average covers only the days the lane ran and was counted, so neither a young
        # record nor the days before counting began reads as a slow lane.
        by_day: dict[str, list] = defaultdict(list)
        for job in window:
            if job["lane"] == lane:
                by_day[job["day"]].append(job)
        counted = [group for group in by_day.values() if measure(group)["valid_items"] is not None]
        period = measure([job for group in counted for job in group])
        per_day = round(period["valid_items"] / len(counted)) if counted else None
        summary.append(
            {
                "lane": lane,
                "assumed": lane in ASSUMED_LANES,
                **measure(mine),
                "valid_items_per_day_period": per_day,
                "valid_per_attempt_period": period["valid_per_attempt"],
            }
        )
        if not mine:
            continue
        findings += lane_findings(lane, mine)
        groups: dict[tuple[str, str], list] = defaultdict(list)
        for job in mine:
            groups[(job["route"], job["bucket"])].append(job)
        detail += [
            {"lane": lane, "route": route, "bucket": bucket, **measure(group)}
            for (route, bucket), group in sorted(groups.items())
        ]
    findings += stats_findings(failures, routes or {})
    findings.sort(key=lambda f: (-f["items_lost"], -f["attempts_wasted"], f["lane"]))
    return {
        "day": day.isoformat(),
        "days": days,
        "lanes": summary,
        "arms": arm_measures(window),
        "detail": detail,
        "findings": findings,
    }


def arm_measures(jobs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The measures of each size arm over the whole period (review/78 §11)."""
    groups: dict[tuple[str, str], list] = defaultdict(list)
    for job in jobs:
        if job["rung"]:
            groups[(job["lane"], job["rung"])].append(job)
    return [
        {
            "lane": lane,
            "arm": arm,
            "items_per_packet": _ratio(sum(job["items"] for job in group), len(group)),
            **measure(group),
        }
        for (lane, arm), group in sorted(groups.items())
    ]


def _lines(findings: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = []
    for f in findings:
        names = (f["lane"], f["route"])
        where = " on ".join(f"`{name}`" for name in names if name)
        cost = []
        if f["items_lost"]:
            cost.append(f"{f['items_lost']} items lost")
        if f["attempts_wasted"]:
            cost.append(f"{f['attempts_wasted']} extra attempts")
        lines.append(f"- {where}: {f['detail']}" + (f" ({', '.join(cost)})" if cost else ""))
    return lines or ["- None."]


def summary_section(report: Mapping[str, Any], top: int = 3) -> str:
    """The short section for the budget issue: the top findings of each list."""
    lines = [f"**Packed work, {report['day']}** (`scripts/llm_packing_report.py`)"]
    for key, title in SECTIONS[:2]:
        chosen = [f for f in report["findings"] if f["section"] == key]
        lines += ["", f"{title}:", *_lines(chosen[:top])]
        if len(chosen) > top:
            lines.append(f"- and {len(chosen) - top} more")
    return "\n".join(lines) + "\n"


def _shown(value: float | None) -> str:
    return "-" if value is None else str(value)


def render(report: Mapping[str, Any]) -> str:
    days = report["days"]
    lines = [
        f"# Packed work, {report['day']} (and the {days} days ending then)",
        "",
        "| Lane | Jobs | Valid items | Per attempt | Valid share | Completion "
        f"| Per counted day, {days}d | Per attempt, {days}d |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in report["lanes"]:
        name = f"`{row['lane']}`" + (" (assumed)" if row["assumed"] else "")
        lines.append(
            f"| {name} | {row['jobs']} | {_shown(row['valid_items'])} "
            f"| {_shown(row['valid_per_attempt'])} | {_pct(row['valid_share'])} "
            f"| {_pct(row['completion'])} | {_shown(row['valid_items_per_day_period'])} "
            f"| {_shown(row['valid_per_attempt_period'])} |"
        )
    abstentions = [f"`{r['lane']}` {r['abstained']}" for r in report["lanes"] if r["abstained"]]
    if abstentions:
        lines += ["", f"Abstentions (not counted as valid): {', '.join(abstentions)}."]
    uncounted = sum(row["uncounted"] for row in report["lanes"])
    if uncounted:
        lines += ["", f"{uncounted} completed jobs have no valid-item count and are left out."]
    if report["arms"]:
        lines += [
            "",
            f"## Size arms, the {days} days",
            "",
            "| Lane | Arm | Jobs | Items per packet | Valid per attempt | Valid share "
            "| Completion | Busy s, p50 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        lines += [
            f"| `{r['lane']}` | {r['arm']} | {r['jobs']} | {r['items_per_packet']} "
            f"| {_shown(r['valid_per_attempt'])} | {_pct(r['valid_share'])} "
            f"| {_pct(r['completion'])} | {_shown(r['busy_p50_s'])} |"
            for r in report["arms"]
        ]
    if report["detail"]:
        lines += [
            "",
            f"## By route and size, {report['day']}",
            "",
            "| Lane | Route | Size | Jobs | Valid items | Per attempt | Completion "
            "| Busy s, p50/p90 | Tokens per valid item, in/out |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        lines += [
            f"| `{r['lane']}` | `{r['route']}` | {r['bucket']} | {r['jobs']} "
            f"| {_shown(r['valid_items'])} | {_shown(r['valid_per_attempt'])} "
            f"| {_pct(r['completion'])} | {_shown(r['busy_p50_s'])}/{_shown(r['busy_p90_s'])} "
            f"| {_shown(r['input_tokens_per_valid'])}/{_shown(r['output_tokens_per_valid'])} |"
            for r in report["detail"]
        ]
    for key, title in SECTIONS:
        chosen = [f for f in report["findings"] if f["section"] == key]
        lines += ["", f"## {title}", "", *_lines(chosen)]
    return "\n".join(lines) + "\n"


def collect(day: date, days: int, storage: Any, failures: Sequence[Mapping[str, Any]]) -> dict:
    """Read the record and build the report for ``day``.

    Counts can be written after the day of their job, so the folders up to tomorrow are read.
    """
    first = day - timedelta(days=days - 1)
    rows = read_rows(storage, first, max(day, date.today()) + timedelta(days=1))
    return build_report(
        rows,
        day,
        days,
        failures=failures,
        routes=json.loads(WORKER_CATALOG.read_text())["routes_by_id"],
        lanes=load_lanes(),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--day", help="UTC day, YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--days", type=int, default=7, help="days to compare against (default 7)")
    parser.add_argument("--out", type=Path, help="write report.md and report.json here")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")

    from citypods.storage.s3 import b2_from_env

    storage = b2_from_env()
    if storage is None:
        print("B2 environment absent: cannot read the packet record.", file=sys.stderr)
        return 1
    day = args.day or yesterday()
    stats = fetch_stats(
        os.environ["LLM_DISPATCH_V2_URL"], os.environ["LLM_DISPATCH_V2_AUTH_TOKEN"], day
    )
    report = collect(
        date.fromisoformat(day), args.days, storage, list(stats.get("route_failures") or [])
    )
    text = render(report)
    print(text)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.md").write_text(text, encoding="utf-8")
        (args.out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
