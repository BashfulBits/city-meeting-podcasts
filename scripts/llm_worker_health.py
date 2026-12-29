#!/usr/bin/env python3
"""Report Cloudflare LLM dispatch Worker health for a scheduled remediation agent.

Reads ``GET /v2/stats?health=1`` from the v2 dispatch Worker and renders:

* a one-line status plus counts of queued jobs and route categories;
* each finding with its evidence and concrete actions (Worker API requests, waits,
  config changes, or human steps) including safety notes and verification;
* the routes in backoff, exhausted, paused, half-open, misconfigured, stood down or
  healthy;
* stuck-job evidence: queued age per lane, last empty-claim diagnostics, expired
  bundles/leases, decision-batch queues and recovery counters;
* today's bounded route-failure counters and admission/row-budget state.

The Worker report is read-only and bounded by the live queue and static catalog; it
does not scan retained job history. This script never changes anything either: it
only prints the report and, with ``--out``, writes ``report.md``, ``report.json`` and
``has_findings`` for a workflow or agent to consume.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

from citypods.security import validate_source_url

SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}
EVIDENCE_LIMIT = 4000


def fetch_health(url: str, token: str, limit: int = 100) -> dict[str, Any]:
    """Fetch the categorized health report from the v2 dispatch Worker."""
    target = urljoin(url.rstrip("/") + "/", "v2/stats")
    validate_source_url(target)
    response = requests.get(
        target,
        params={"health": "1", "limit": str(limit)},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
        allow_redirects=False,
    )
    if 300 <= response.status_code < 400:
        raise RuntimeError(
            f"health request was redirected (HTTP {response.status_code}); refusing redirects"
        )
    response.raise_for_status()
    data = response.json()
    validate_report(data)
    return data


def validate_report(data: Any) -> None:
    """Refuse an old Worker that answers with ordinary stats instead of a health report."""
    if not isinstance(data, Mapping):
        raise RuntimeError("health report is not a JSON object")
    if data.get("health_version") != 1:
        raise RuntimeError(
            "Worker did not return a health report; deploy the Worker with /v2/stats?health=1"
        )
    if not isinstance(data.get("status"), str):
        raise RuntimeError("health report is missing status")
    if not isinstance(data.get("findings"), list):
        raise RuntimeError("health report is missing findings")
    routes = data.get("routes")
    if not isinstance(routes, Mapping) or not isinstance(routes.get("counts"), Mapping):
        raise RuntimeError("health report is missing route categories")


def _iso_ms(value: Any) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "-"
    return datetime.fromtimestamp(value / 1000, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _duration_ms(value: Any) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "-"
    seconds = max(0.0, value / 1000)
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = seconds / 60
    if minutes < 60:
        return f"{minutes:.1f}m"
    return f"{minutes / 60:.1f}h"


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _json_block(value: Any, limit: int = EVIDENCE_LIMIT) -> str:
    text = json.dumps(value, indent=2, sort_keys=True, default=str)
    if len(text) > limit:
        text = text[: limit - 60] + "\n... (truncated; see report.json for the full evidence)"
    return f"```json\n{text}\n```"


def _lane_models(lane: Mapping[str, Any]) -> str:
    parts: list[str] = []
    models = lane.get("models")
    if isinstance(models, list):
        for item in models:
            if not isinstance(item, Mapping):
                continue
            model = f"`{_cell(item.get('model'))}`"
            jobs = _cell(item.get("queued"))
            routes = item.get("healthy_routes")
            if item.get("healthy_route_serves"):
                names = (
                    ", ".join(f"`{_cell(route)}`" for route in routes)
                    if isinstance(routes, list) and routes
                    else "a healthy route"
                )
                coverage = f"healthy route: {names}"
            else:
                coverage = "NO healthy route"
            parts.append(f"{model} x{jobs} ({coverage})")
    unknown = lane.get("models_unknown_jobs")
    if isinstance(unknown, int) and not isinstance(unknown, bool) and unknown > 0:
        parts.append(f"unknown model x{unknown}")
    unroutable = lane.get("unroutable_jobs")
    if isinstance(unroutable, int) and not isinstance(unroutable, bool) and unroutable > 0:
        parts.append(f"unroutable x{unroutable}")
    return "; ".join(parts) if parts else "-"


def _action_lines(action: Mapping[str, Any]) -> list[str]:
    lines = [f"- **{action.get('kind', 'action')}** — {action.get('description', '')}"]
    lines.append(f"  - safe to automate: {'yes' if action.get('safe_to_automate') else 'no'}")
    request = action.get("request")
    if isinstance(request, Mapping):
        body = request.get("body")
        suffix = f" body `{json.dumps(body, sort_keys=True)}`" if body is not None else ""
        method = request.get("method", "GET")
        path = request.get("path", "")
        lines.append(f"  - request: `{method} {path}`{suffix}")
    if action.get("wait_until") is not None:
        lines.append(f"  - wait until: {_iso_ms(action.get('wait_until'))}")
    preconditions = action.get("preconditions")
    if isinstance(preconditions, list) and preconditions:
        lines.append("  - preconditions: " + " ".join(f"({item})" for item in preconditions))
    if action.get("verify"):
        lines.append(f"  - verify: {action['verify']}")
    return lines


def _route_table(routes: list[Mapping[str, Any]], *, healthy: bool = False) -> list[str]:
    if not routes:
        return ["None."]
    if healthy:
        lines = [
            "| Route | Model | Provider | Capacity | In flight | RPD used/limit |",
            "|---|---|---|---|---|---|",
        ]
        for route in routes:
            rpd = (
                f"{route.get('rpd_used')}/{route.get('rpd_limit')}"
                if route.get("rpd_limit") is not None
                else "-"
            )
            lines.append(
                f"| `{_cell(route.get('route_id'))}` | `{_cell(route.get('model'))}` | "
                f"`{_cell(route.get('provider'))}` | {_cell(route.get('capacity'))} | "
                f"{_cell(route.get('in_flight'))} | {_cell(rpd)} |"
            )
        return lines
    lines = [
        "| Route | Model | Provider | Reason | Blocked until | Resets at | "
        "Rung/class | In flight | Status |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for route in routes:
        rung = route.get("health_rung") or 0
        health = f"{rung}/{route.get('health_class') or '-'}" if rung else "-"
        lines.append(
            f"| `{_cell(route.get('route_id'))}` | `{_cell(route.get('model'))}` | "
            f"`{_cell(route.get('provider'))}` | `{_cell(route.get('reason'))}` | "
            f"{_iso_ms(route.get('blocked_until'))} | {_iso_ms(route.get('resets_at'))} | "
            f"{_cell(health)} | {_cell(route.get('in_flight'))} | "
            f"{_cell(route.get('last_provider_status'))} |"
        )
    return lines


def build_report(data: Mapping[str, Any]) -> tuple[str, bool]:
    """Render the health report to Markdown and say whether it has actionable findings."""
    validate_report(data)
    summary = data.get("summary") if isinstance(data.get("summary"), Mapping) else {}
    routes = data["routes"]
    counts = routes.get("counts") or {}
    findings = sorted(
        (item for item in data["findings"] if isinstance(item, Mapping)),
        key=lambda item: SEVERITY_RANK.get(str(item.get("severity")), 3),
    )
    status = str(data.get("status", "unknown"))
    queued = data.get("queued") if isinstance(data.get("queued"), Mapping) else {}
    lines = [
        f"# LLM dispatch Worker health: {status.upper()}",
        "",
        f"- Report time: {_iso_ms(data.get('now'))}",
        f"- Queued jobs: {_cell(queued.get('total', 0))} "
        f"(oldest {_duration_ms(queued.get('oldest_age_ms'))})",
        f"- Routes: {_cell(counts.get('total', 0))} total — "
        f"{_cell(counts.get('healthy', 0))} healthy, "
        f"{_cell(counts.get('backoff', 0))} backoff, "
        f"{_cell(counts.get('exhausted', 0))} exhausted, "
        f"{_cell(counts.get('half_open', 0))} half-open, "
        f"{_cell(counts.get('paused', 0))} paused, "
        f"{_cell(counts.get('misconfigured', 0))} misconfigured, "
        f"{_cell(counts.get('stood_down', 0))} stood down",
        f"- Findings: {_cell(summary.get('error_findings', 0))} error, "
        f"{_cell(summary.get('warning_findings', 0))} warning",
        f"- Next automatic recovery: {_iso_ms(routes.get('next_auto_recovery_at'))}",
        "",
        "## Findings and actions",
        "",
    ]
    if not findings:
        lines.append("No health findings. No action needed.")
    for index, finding in enumerate(findings, start=1):
        severity = str(finding.get("severity", "info")).upper()
        lines += [
            f"### {index}. [{severity}] `{_cell(finding.get('code'))}` — "
            f"{finding.get('summary', '')}",
            "",
        ]
        if finding.get("evidence") is not None:
            lines += ["Evidence:", "", _json_block(finding["evidence"]), ""]
        actions = finding.get("actions")
        if isinstance(actions, list) and actions:
            lines.append("Actions (in order):")
            lines.append("")
            for action in actions:
                if isinstance(action, Mapping):
                    lines += _action_lines(action)
            lines.append("")
        shared = finding.get("shared_actions_with")
        if isinstance(shared, list) and shared:
            codes = ", ".join(f"`{_cell(code)}`" for code in shared)
            lines += [f"Duplicate actions collapsed; see findings: {codes}.", ""]
    lines += ["## Route categories", "", "| Category | Count |", "|---|---|"]
    for key in (
        "healthy",
        "backoff",
        "exhausted",
        "half_open",
        "paused",
        "misconfigured",
        "stood_down",
    ):
        lines.append(f"| {key} | {_cell(counts.get(key, 0))} |")
    for title, key, healthy in (
        ("Routes in backoff", "backoff", False),
        ("Exhausted routes", "exhausted", False),
        ("Half-open routes (one probe allowed)", "half_open", False),
        ("Paused routes", "paused", False),
        ("Misconfigured routes", "misconfigured", False),
        ("Healthy routes", "healthy", True),
    ):
        entries = routes.get(key) or []
        lines += ["", f"### {title} ({len(entries)})", ""]
        lines += _route_table(entries, healthy=healthy)
    stood = routes.get("stood_down") or []
    retired = routes.get("retired") or []
    lines += [
        "",
        "### Stood-down and retired routes",
        "",
        "Stood down (config `rpd: 0`): "
        + (", ".join(f"`{_cell(item.get('route_id'))}`" for item in stood) or "none"),
        "",
        "Ledger rows no longer in catalog: "
        + (", ".join(f"`{_cell(item.get('route_id'))}`" for item in retired) or "none"),
        "",
        "## Stuck jobs and queue",
        "",
        f"- Queued jobs: {_cell(queued.get('total', 0))}; oldest "
        f"{_duration_ms(queued.get('oldest_age_ms'))}.",
        "",
    ]
    lanes = queued.get("lanes") or []
    if lanes:
        lines += [
            "| Lane | Category | Queued | Oldest age | Daily quota | Percent used | "
            "Queued models (healthy route coverage) |",
            "|---|---|---|---|---|---|---|",
        ]
        for lane in lanes:
            lines.append(
                f"| `{_cell(lane.get('purpose'))}` | {_cell(lane.get('category') or '-')} | "
                f"{_cell(lane.get('queued'))} | "
                f"{_duration_ms(lane.get('oldest_pending_age_ms'))} | "
                f"{_cell(lane.get('daily_quota'))} | {_cell(lane.get('percent_used'))} | "
                f"{_cell(_lane_models(lane))} |"
            )
        lines.append("")
    claim = data.get("claim") if isinstance(data.get("claim"), Mapping) else {}
    lines += [
        "### Last claim",
        "",
        f"- Last claim: {_iso_ms(claim.get('last_at'))} — result "
        f"`{_cell(claim.get('last_result'))}`, reason `{_cell(claim.get('last_reason'))}`.",
        f"- Empty claims today: {_cell(claim.get('empty_count_today', 0))}; reasons: "
        f"`{json.dumps(claim.get('reason_counts_today') or {}, sort_keys=True)}`",
        "",
    ]
    diagnostics = claim.get("last_empty_diagnostics")
    if isinstance(diagnostics, Mapping) and diagnostics:
        lines += ["Last empty-claim diagnostics:", "", _json_block(diagnostics), ""]
    decision_batches = data.get("decision_batches")
    if isinstance(decision_batches, Mapping) and decision_batches.get("by_model"):
        lines += [
            "### Decision batches",
            "",
            "| Model | Purpose | Queued | In flight | Oldest age (s) |",
            "|---|---|---|---|---|",
        ]
        for model, info in sorted(decision_batches["by_model"].items()):
            by_purpose = info.get("by_purpose") if isinstance(info, Mapping) else {}
            if not isinstance(by_purpose, Mapping):
                continue
            for purpose, values in by_purpose.items():
                if not isinstance(values, Mapping):
                    continue
                lines.append(
                    f"| `{_cell(model)}` | `{_cell(purpose)}` | {_cell(values.get('queued'))} | "
                    f"{_cell(values.get('in_flight'))} | "
                    f"{_cell(values.get('oldest_queued_age_seconds'))} |"
                )
        lines.append("")
    leases = data.get("leases") if isinstance(data.get("leases"), Mapping) else {}
    lines += [
        "### Leases and recovery",
        "",
        f"- Active bundles: {_cell(leases.get('active_bundles', 0))} "
        f"(calls {_cell(leases.get('active_calls', 0))}, expired "
        f"{_cell(leases.get('expired_bundles', 0))}); expired leased jobs: "
        f"{_cell(leases.get('expired_leases', 0))}.",
        "- In flight by route: "
        f"`{json.dumps(leases.get('in_flight_by_route') or {}, sort_keys=True)}`",
        f"- In flight by provider: "
        f"`{json.dumps(leases.get('in_flight_by_provider') or {}, sort_keys=True)}`",
        "",
        "Recovery counters:",
        "",
        _json_block(data.get("recovery") or {}),
        "",
    ]
    failures = data.get("failures_today")
    lines += ["## Route failures today", ""]
    if isinstance(failures, Mapping):
        rows = failures.get("rows") or []
        lines.append(
            f"UTC day `{_cell(failures.get('utc_day'))}`; "
            f"{len(rows)} row(s), truncated: {_cell(failures.get('truncated'))}."
        )
        if rows:
            lines += [
                "",
                "| Route | Class | Count | Last status | Last seen |",
                "|---|---|---|---|---|",
            ]
            for row in rows:
                lines.append(
                    f"| `{_cell(row.get('route_id'))}` | `{_cell(row.get('failure_class'))}` | "
                    f"{_cell(row.get('count'))} | {_cell(row.get('last_status'))} | "
                    f"{_iso_ms(row.get('last_seen_at'))} |"
                )
    else:
        lines.append("No failure data.")
    lines += ["", "## Admission, row budget and Worker state", ""]
    ingress = data.get("ingress") if isinstance(data.get("ingress"), Mapping) else {}
    lines += [
        f"- Ingress open: {_cell(ingress.get('open'))}; enqueue open: "
        f"{_cell(ingress.get('enqueue_open'))}; reasons: "
        f"`{json.dumps(ingress.get('reasons') or [], sort_keys=True)}`",
        f"- Row budget: `{json.dumps(data.get('row_budget') or {}, sort_keys=True)}`",
        f"- Scheduler: `{json.dumps(data.get('scheduler') or {}, sort_keys=True)}`",
        f"- Authority: `{json.dumps(data.get('authority') or {}, sort_keys=True)}`",
        f"- Catalog rescue: `{json.dumps(data.get('catalog_rescue') or {}, sort_keys=True)}`",
        f"- Dispatch pauses: `{json.dumps(data.get('dispatch_pauses') or [], sort_keys=True)}`",
    ]
    unconfigured = data.get("unconfigured_accounts") or []
    lines.append(
        "- Unconfigured provider accounts: "
        + (f"`{json.dumps(unconfigured, sort_keys=True)}`" if unconfigured else "none")
    )
    lines.append("")
    actionable = any(str(item.get("severity")) in {"error", "warning"} for item in findings)
    return "\n".join(lines) + "\n", actionable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--out", type=Path, help="write report.md, report.json and has_findings here"
    )
    parser.add_argument(
        "--stats-json", type=Path, help="read /v2/stats?health=1 output from a file"
    )
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    if args.stats_json:
        data = json.loads(args.stats_json.read_text(encoding="utf-8"))
        validate_report(data)
    else:
        data = fetch_health(
            os.environ["LLM_DISPATCH_V2_URL"],
            os.environ["LLM_DISPATCH_V2_AUTH_TOKEN"],
            args.limit,
        )
    report, actionable = build_report(data)
    print(report)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.md").write_text(report, encoding="utf-8")
        (args.out / "report.json").write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        (args.out / "has_findings").write_text("true" if actionable else "false", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
