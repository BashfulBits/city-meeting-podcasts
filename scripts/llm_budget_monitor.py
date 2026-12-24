#!/usr/bin/env python3
"""Report token-budget and request-shape failures from the v2 dispatch Worker.

The Worker classifies every provider reply it rejects and counts it per route and UTC day
(``/v2/stats?detail=1`` ``route_failures``). Several of those classes point at a budget or shape
that a maintainer can correct in config, and are otherwise only visible as retries:

* ``output_budget_exhausted`` -- the reply stopped at its output-token limit (finish_reason
  "length"). Jobs sent the route's own limit (``max_tokens_mode: "route_max"``) that still hit it
  are a model reasoning without end: lower that model's reasoning for the lane
  (``llm_lanes[lane].reasoning``), or drop the model from the lane.
* ``structured_output_empty`` / ``structured_output_invalid`` -- a 200 without usable JSON: the
  route's structured-output method may be wrong, or the output budget was cut first.
* ``content_policy_violation`` -- a provider refused a job for content policy. The job
  excludes that route and may use another permitted route.
* ``own_tpm`` -- our own token-rate 429s: batches or reservations sized past the route's TPM.
* ``route_input_limit`` -- requests larger than the route accepts: re-batch or record the ceiling.
* ``input_over_route_ceiling`` -- queued jobs the Worker failed without calling a provider,
  because at its learned input ratio they were over every usable route's ``hard_input_ceiling``
  even with its tolerance. The producer re-plans them; a steady count means it sizes batches
  larger than the Worker will send.
* ``job_unroutable`` -- queued jobs failed by the bounded ``__unroutable__`` sweep.
  Context and paid-route policy, retired routes, or job-specific size, quota, and timeout
  exclusions can leave no eligible route. The counter alone does not identify the cause;
  one job can increment counters for multiple configured routes.
* ``provider_response_timeout`` -- our own response deadline (the route's
  ``response_timeout_seconds``, typically 720 s) fired before a reply, or a gateway returned
  504/524. The job is requeued, but the aborted call held its route slot for the whole deadline,
  so a small count still costs a low-rpm lane wall clock. The same attempt appears in
  ``usage_today`` as a call that returned no usage (GH#2975).

It also reads ``usage_today`` (per lane and route, computed by the Worker from rows it already
writes): output above the job's reservation, output far below it (over-reservation that wastes
TPM admission), and calls near the route's own response ceiling. Reservation findings are
reported only for routes that declare a token quota (``tpm`` or ``tpd``): on a request-rate-only
route the reservation is never charged, so changing it cannot help (GH#2926).

Routes with an active learned output cap (GH#3459) are listed with their configured and current
effective cap, from ``routes.all`` in the same ``/v2/stats?detail=1`` snapshot.

The report maps each route to the lanes that can send it work (``llm_lanes``), so a finding names
the lane and the config key to change. It never changes config itself. The workflow runs it near
the end of each UTC day, because the Worker's counters reset at 00:00 UTC.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from citypods.compute.llm_lanes import load_lanes  # noqa: E402

WORKER_CATALOG = REPO_ROOT / "workers" / "llm-dispatch-v2" / "src" / "dispatch_limits.json"
ISSUE_TITLE = "LLM token-budget monitor"
# Jobs built with max_tokens_mode "route_max" (citypods/chapter_jobs.py,
# provider_chapter_titles.py, stages.py moments, tags.py): for these a length stop happened at
# the route's own limit.
ROUTE_MAX_LANES = frozenset(
    {"chapter-agenda", "chapter-locator", "chapter-titles", "r6-moments", "topic-tags:tagger"}
)
THRESHOLDS = {
    "output_budget_exhausted": 3,
    "structured_output_empty": 3,
    "structured_output_invalid": 3,
    "content_policy_violation": 1,
    "own_tpm": 20,
    "route_input_limit": 3,
    "input_over_route_ceiling": 1,
    "job_unroutable": 1,
    "provider_response_timeout": 1,
}


# usage_today thresholds: judged only once a lane/route pair has this many calls in the day.
MIN_USAGE_CALLS = 10
OVER_RESERVATION_SHARE = 0.20  # >= 20% of calls wrote more than their reservation
UNDER_USE_RATIO = 0.25  # the p90 output is below a quarter of the reservation
# Calls at or past 600 s. Most routes pin 720 s and the slowest reasoning legs 780 s, so the
# monitor reports the route's own ceiling rather than assuming either.
SLOW_CALLS = 3

# A filtered /v2/stats request is bounded twice (index.js slices `failure_class` to 10 names;
# coordinator.js returns up to FILTERED_FAILURE_LIMIT rows of the named classes, sorted by count).
# Both bounds decide whether one class can crowd another out of the report's window.
STATS_CLASS_FILTER_LIMIT = 10
STATS_FILTERED_ROW_LIMIT = 1000


def fetch_stats(url: str, token: str) -> dict[str, Any]:
    classes = sorted(THRESHOLDS)
    # The Worker truncates the filter silently, so a class past its cap would vanish from the
    # report without any sign: fail instead of under-reporting.
    if len(classes) > STATS_CLASS_FILTER_LIMIT:
        raise RuntimeError(
            f"/v2/stats accepts at most {STATS_CLASS_FILTER_LIMIT} `failure_class` names; "
            f"{len(classes)} classes need more than one request"
        )
    response = requests.get(
        urljoin(url.rstrip("/") + "/", "v2/stats"),
        # Only the classes this report acts on: a filtered request returns up to
        # STATS_FILTERED_ROW_LIMIT rows of those classes, so unrelated high-count rows cannot
        # crowd them out of the window.
        params={"detail": "1", "limit": "100", "failure_class": ",".join(classes)},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def _has_token_quota(route: Mapping[str, Any]) -> bool:
    """Whether the provider charges this route's usage to a token quota (``tpm`` or ``tpd``)."""
    return any(float(route.get(metric) or 0) > 0 for metric in ("tpm", "tpd"))


def usage_findings(
    usage: list[Mapping[str, Any]],
    routes: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Reservation and latency findings from the Worker's per lane/route usage for the day."""
    findings = []
    for row in usage:
        calls = int(row.get("calls") or 0)
        # Calls that returned a usage figure; older Workers did not report it separately.
        measured = int(row.get("measured_calls", calls) or 0)
        lane, route_id = row.get("purpose"), row.get("route_id")
        route = (routes or {}).get(str(route_id))
        reserved = int(row.get("reserved_output_mean") or 0)
        p90 = int(row.get("output_tokens_p90") or 0)
        base = {
            "lane": lane,
            "route_id": route_id,
            "calls": calls,
            "measured": measured,
            "reserved": reserved,
            "p90": p90,
        }
        if int(row.get("slow_calls") or 0) >= SLOW_CALLS:
            # Calls that returned no usage include every attempt aborted at the deadline: their
            # duration is recorded but no reply arrived to measure (GH#2975).
            unmeasured = max(calls - measured, 0)
            # The deadline is the route's own: the slow reasoning legs pin 780 s, so never print a
            # global 720 s, and claim no ceiling when the catalog declares none.
            timeout = (route or {}).get("response_timeout_seconds")
            ceiling = f"; route ceiling {timeout} s" if timeout else ""
            detail = (
                f"{row['slow_calls']} calls took >= 600 s (max "
                f"{int(row.get('max_duration_ms') or 0) // 1000} s{ceiling}); "
                f"{unmeasured} of {calls} calls returned no usage"
            )
            suggestion = (
                f"Lower this model's reasoning for `{lane}` "
                "(`llm_lanes[<lane>].reasoning`) or move the lane off this route."
            )
            if unmeasured:
                detail += " (a call aborted at the deadline is one of them)"
                suggestion += (
                    " A slow call with no usage was aborted at the deadline and is reported as "
                    "`provider_response_timeout`; it held its route slot for the whole wait."
                )
            findings.append(
                {
                    **base,
                    "kind": "slow_calls",
                    "detail": detail,
                    "suggestion": suggestion,
                }
            )
        # A reservation is only spent from a provider token bucket (tpm/tpd). A request-rate-only
        # route has no token quota for it to protect, so a large or small reservation changes
        # nothing: judge:sibling's Nemotron legs reported 19,101-token p90 replies against 2,048
        # (reasoning counts as output) on routes with neither limit (GH#2926).
        if route is not None and not _has_token_quota(route):
            continue
        if measured < MIN_USAGE_CALLS or not reserved:
            continue
        over = int(row.get("over_reservation_calls") or 0)
        if over >= OVER_RESERVATION_SHARE * measured:
            findings.append(
                {
                    **base,
                    "kind": "reservation_too_small",
                    "detail": f"{over} of {measured} calls wrote more than the {reserved}-token "
                    f"reservation (p90 {p90})",
                    "suggestion": "Check whether this route or its provider has an "
                    f"output-counting token quota before changing `{lane}`'s reservation. "
                    "If it does, consider "
                    f"the p90 ({p90}) and verify that any increase preserves route eligibility.",
                }
            )
        elif p90 < UNDER_USE_RATIO * reserved:
            findings.append(
                {
                    **base,
                    "kind": "reservation_too_large",
                    "detail": f"p90 output {p90} vs a {reserved}-token reservation",
                    "suggestion": "Check whether this route or its provider has an "
                    f"output-counting token quota before changing `{lane}`'s reservation. "
                    "If it does, consider "
                    f"{max(p90, 1024)}; with route_max the route's own limit is still sent.",
                }
            )
    return findings


def output_cap_findings(
    route_inventory: list[Mapping[str, Any]],
    routes: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Active learned output caps from the Worker's route inventory (GH#3459)."""
    findings = []
    for row in route_inventory or []:
        if not isinstance(row, Mapping):
            continue
        learned = int(row.get("output_cap_learned") or 0)
        if learned <= 0:
            continue
        route_id = str(row.get("route_id") or "")
        configured = row.get("output_cap_configured")
        effective = row.get("output_cap_effective")
        if effective is None and configured:
            effective = min(int(configured), learned)
        findings.append(
            {
                "kind": "output_cap_learned",
                "route_id": route_id,
                "model": (routes or {}).get(route_id, {}).get("model"),
                "configured_cap": configured,
                "learned_cap": learned,
                "effective_cap": effective,
                "counted_timeouts": int(row.get("output_cap_evidence_count") or 0),
                "suggestion": (
                    "Sustained near-deadline timeouts lowered this route's output cap "
                    "(`max_tokens_mode: route_max` sends it; admission uses the min with the "
                    "configured limit). It recovers after 3 fast full-cap successes or expires "
                    "after 7 quiet days."
                ),
            }
        )
    findings.sort(key=lambda f: f["route_id"])
    return findings


def _lanes_for_model(model: str, lanes: Mapping[str, Any]) -> list[str]:
    return sorted(
        purpose for purpose, lane in lanes.items() if model in (*lane.models, *lane.backup_models)
    )


def _suggestion(failure_class: str, route: Mapping[str, Any], lanes: list[str]) -> str:
    """The config change a maintainer can make for one failure class on one route."""
    model = route.get("model", "?")
    if failure_class == "output_budget_exhausted":
        levels = sorted((route.get("reasoning_controls") or {}).keys())
        at_max = [lane for lane in lanes if lane in ROUTE_MAX_LANES]
        capped = [lane for lane in lanes if lane not in ROUTE_MAX_LANES]
        parts = []
        if at_max:
            fix = (
                f'set `llm_lanes[<lane>].reasoning["{model}"]` to one of {levels}'
                if levels
                else "this route declares no `reasoning_controls`; verify one (e.g. a thinking "
                "switch) or drop the model from the lane"
            )
            parts.append(
                f"{', '.join(at_max)} already send the route's limit, so the model reasoned to it: "
                f"{fix}."
            )
        if capped:
            parts.append(
                f"{', '.join(capped)} send a fixed budget: raise it or opt the job into "
                '`max_tokens_mode: "route_max"`.'
            )
        return " ".join(parts) or "No lane uses this model; check for stray jobs."
    if failure_class in {"structured_output_empty", "structured_output_invalid"}:
        return (
            f"Verify the route's structured-output method (now "
            f"`{route.get('structured_output_method', '?')}`) with a live canary; if replies are "
            "reasoning-only with finish_reason stop, change `structured_output_method`. A reply "
            "cut by its budget is reported as output_budget_exhausted instead."
        )
    if failure_class == "own_tpm":
        return (
            f"Our own token-rate limit (route tpm {route.get('tpm')}): shrink the lane's batches "
            "or output reservation, or correct the route's `tpm` if the provider allows more."
        )
    if failure_class == "content_policy_violation":
        return (
            "The provider refused a job for content policy. The job excludes this route and "
            "can try another permitted route; inspect the terminal reason if none remains."
        )
    if failure_class == "route_input_limit":
        return "Requests exceed what the route accepts: re-batch the lane or record the ceiling."
    if failure_class == "input_over_route_ceiling":
        return (
            f"Queued jobs were over this route's `hard_input_ceiling` "
            f"({route.get('hard_input_ceiling')}) at the Worker's learned input ratio and were "
            "failed for the producer to re-plan: size the lane's batches from "
            "`GET /v2/calibration` or lower them."
        )
    if failure_class == "provider_response_timeout":
        timeout = route.get("response_timeout_seconds")
        limit = f" (route `response_timeout_seconds` {timeout})" if timeout else ""
        return (
            f"The Worker's own response deadline fired before a reply{limit}; the job is "
            "requeued. Each abort held its route slot for the whole wait, so even a few cost "
            "wall clock on a low-rpm route: prefer a faster route for this lane, or check "
            "whether the model reasoned without end (see `output_budget_exhausted`)."
        )
    if failure_class == "job_unroutable":
        return (
            "The unroutable sweep found no eligible route. Inspect the job's terminal reason, "
            "route exclusions, policy, and current catalog to distinguish context or policy "
            "limits, retired routes, and exhausted size, quota, or timeout recovery. The same "
            "job can increment multiple route counters; do not add them as distinct jobs."
        )
    return ""


def build_report(
    failures: list[Mapping[str, Any]],
    routes: Mapping[str, Mapping[str, Any]],
    lanes: Mapping[str, Any],
    usage: list[Mapping[str, Any]] | None = None,
    route_inventory: list[Mapping[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    findings = []
    for row in failures:
        failure_class = str(row.get("failure_class") or "")
        threshold = THRESHOLDS.get(failure_class)
        if threshold is None or int(row.get("count") or 0) < threshold:
            continue
        route = routes.get(str(row.get("route_id")), {})
        lane_names = _lanes_for_model(str(route.get("model", "")), lanes)
        findings.append(
            {
                "utc_day": row.get("utc_day"),
                "route_id": row.get("route_id"),
                "model": route.get("model"),
                "failure_class": failure_class,
                "count": int(row.get("count") or 0),
                "last_status": row.get("last_status"),
                "lanes": lane_names,
                "suggestion": _suggestion(failure_class, route, lane_names),
            }
        )
    findings.sort(key=lambda f: (f["failure_class"], -f["count"]))
    usage_rows = usage_findings(usage or [], routes)
    output_cap_rows = output_cap_findings(route_inventory or [], routes)
    if not findings and not usage_rows and not output_cap_rows:
        return "No token-budget or request-shape findings today.\n", []
    if not findings:
        sections = []
        if usage_rows:
            sections.append(_usage_section(usage_rows).rstrip("\n"))
        if output_cap_rows:
            sections.append(_output_cap_section(output_cap_rows).rstrip("\n"))
        return "\n\n".join(sections) + "\n", usage_rows + output_cap_rows
    lines = [
        f"Findings for UTC day {findings[0]['utc_day']} from the v2 Worker's `route_failures` "
        "(thresholds: " + ", ".join(f"{k} ≥ {v}" for k, v in THRESHOLDS.items()) + ").",
        "",
        "| Class | Route | Model | Count | Lanes | Suggested correction |",
        "|---|---|---|---|---|---|",
    ]
    for f in findings:
        lines.append(
            f"| `{f['failure_class']}` | `{f['route_id']}` | `{f['model']}` | {f['count']} | "
            f"{', '.join(f['lanes']) or '-'} | {f['suggestion']} |"
        )
    if usage_rows:
        lines += ["", _usage_section(usage_rows)]
    if output_cap_rows:
        lines += ["", _output_cap_section(output_cap_rows)]
    lines += [
        "",
        "Evidence for a finding: the AI Gateway logs for the route's model on this day show the "
        "reply's `finish_reason`, output tokens and reasoning tokens. Corrections are config "
        "changes made by a maintainer; this report never edits config.",
    ]
    return "\n".join(lines) + "\n", findings + usage_rows + output_cap_rows


def _usage_section(rows: list[Mapping[str, Any]]) -> str:
    lines = [
        "**Reservations and latency** (the Worker's `usage_today`, from rows it already writes):",
        "",
        "| Finding | Lane | Route | Calls | Detail | Suggested correction |",
        "|---|---|---|---|---|---|",
    ]
    for f in rows:
        lines.append(
            f"| `{f['kind']}` | `{f['lane']}` | `{f['route_id']}` | {f['calls']} | "
            f"{f['detail']} | {f['suggestion']} |"
        )
    return "\n".join(lines) + "\n"


def _output_cap_section(rows: list[Mapping[str, Any]]) -> str:
    lines = [
        "**Learned output caps** (the Worker's route ledger; current effective cap is the min "
        "with the configured limit):",
        "",
        "| Route | Model | Configured cap | Current effective cap | Counted timeouts 72 h | Note |",
        "|---|---|---|---|---|---|",
    ]
    for f in rows:
        lines.append(
            f"| `{f['route_id']}` | {f['model'] or '-'} | {f['configured_cap']} | "
            f"{f['effective_cap']} | {f['counted_timeouts']} | {f['suggestion']} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, help="write report.md and has_findings here")
    parser.add_argument("--stats-json", type=Path, help="read /v2/stats output from a file")
    args = parser.parse_args(argv)
    if args.stats_json:
        stats = json.loads(args.stats_json.read_text())
    else:
        stats = fetch_stats(
            os.environ["LLM_DISPATCH_V2_URL"], os.environ["LLM_DISPATCH_V2_AUTH_TOKEN"]
        )
    failures = list(stats.get("route_failures") or [])
    routes = json.loads(WORKER_CATALOG.read_text())["routes_by_id"]
    report, findings = build_report(
        failures,
        routes,
        load_lanes(),
        list(stats.get("usage_today") or []),
        list((stats.get("routes") or {}).get("all") or []),
    )
    print(report)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.md").write_text(report, encoding="utf-8")
        (args.out / "has_findings").write_text("true" if findings else "false", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
