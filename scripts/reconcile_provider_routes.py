"""Reconcile LLM provider catalogs against the configured free routes (review/48 Slice 1).

Observe and propose only: this never edits config. By default it prints the would-be issue body.

    python scripts/reconcile_provider_routes.py                    # dry run, all providers
    python scripts/reconcile_provider_routes.py --provider nvidia  # one provider
    python scripts/reconcile_provider_routes.py --sync-issues      # update the rolling issue
    python scripts/reconcile_provider_routes.py --due-only --sync-issues
        # only health checks deferred until a daily-quota reset (the daily cron)
    python scripts/reconcile_provider_routes.py --evidence-report --provider gemini
        # classify configured + a few free-marked models per provider, printing status and
        # verdict only (never response bodies): how a provider plugin's signals are validated

Probes run inside a provider-scoped v2 dispatch pause when LLM_DISPATCH_V2_URL is set; without it
they still run but are reported as possibly contended by production traffic.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from citypods.compute.llm_dispatch_pause import (  # noqa: E402
    DispatchPauseClient,
    DispatchPauseError,
    Selection,
    paused,
)
from citypods.compute.llm_lanes import load_lanes  # noqa: E402
from citypods.provider_catalog.decisions import load_decisions  # noqa: E402
from citypods.provider_catalog.evidence import (  # noqa: E402
    discover_discovery_references,
    discover_discovery_retry_receipts,
    discover_rate_references,
    discovery_artifact,
    rate_artifact,
    verified_discovery_history,
    verified_rate_history,
)
from citypods.provider_catalog.issue import (  # noqa: E402
    accepted_aa_matches,
    decode_state,
    find_issue,
    render_body,
    sync_issue,
)
from citypods.provider_catalog.limits import (  # noqa: E402
    RateChange,
    availability_suspect_routes,
    configured_limit_changes,
    early_rate_routes,
    merge_observations,
    scope_recent_runs,
    stale_health_routes,
)
from citypods.provider_catalog.quality import fetch_quality_index  # noqa: E402
from citypods.provider_catalog.reconcile import (  # noqa: E402
    REMEASURE_DAILY_RPD_SHARE,
    REMEASURE_RUN_SECONDS,
    REMEASURE_SECONDS,
    NoDispatchControl,
    backtest_discovery,
    backtest_summary,
    reconcile,
)

# The daily run measures found candidates one size-search session after another while this much
# time remains (two hours), across providers and several per provider, so a backlog clears in
# days rather than weeks. The workflow's 180-minute job timeout leaves room for the catalog checks.
DAILY_DISCOVERY_SECONDS = 7_200
# Providers re-measured at once (review/54 §8.14.G); each is in its own dispatch pause.
REMEASURE_WORKERS = 3
# The daily incremental run re-measures a few caps too (review/54 §8.14.G), only on providers it
# already visits, for at most this long and this many sessions, within the daily share of each
# provider's request limit (reconcile.REMEASURE_DAILY_RPD_SHARE). Its job timeout is 180 minutes.
REMEASURE_DAILY_SECONDS = 2_400
REMEASURE_DAILY_SESSION_CEILING = 6
REMEASURE_DAILY_RUN_SECONDS = (180 - 15 - 10) * 60
# The weekly job's clock starts a few minutes before this process; re-measurement budgets from here.
SCRIPT_STARTED = time.monotonic()
LIMITS_PATH = REPO_ROOT / "config" / "provider_limits.yml"
PAUSE_SECONDS = 1200
# The Worker abandons a call after 720 s, and NVIDIA's judge calls routinely hang that long
# (2026-11-02 telemetry: 29 provider_response_timeout), so the drain must outlast one.
DRAIN_TIMEOUT_SECONDS = 780
# A transient Worker connection error must not abort a 90-minute run (2026-11-02 weekly-full).
RESERVE_ATTEMPTS = 3
RESERVE_BACKOFF_SECONDS = 5


class WorkerDispatchControl:
    """review/48 R3 on top of the v2 Worker's pause endpoints (PR A)."""

    def __init__(self, client: DispatchPauseClient) -> None:
        self.client = client

    @contextmanager
    def paused(self, provider: str) -> Iterator[Any]:
        with paused(
            Selection("provider", provider),
            seconds=PAUSE_SECONDS,
            drain_timeout=DRAIN_TIMEOUT_SECONDS,
            reason="provider catalog reconciliation",
            client=self.client,
        ) as outcome:
            yield outcome

    def route_quota(self, provider: str) -> Mapping[str, Mapping[str, Any]]:
        try:
            return self.client.status(Selection("provider", provider)).get("routes") or {}
        except DispatchPauseError:
            return {}

    def reserve(self, route_id: str, *, sleep: Any = time.sleep) -> None:
        last: DispatchPauseError | None = None
        for attempt in range(RESERVE_ATTEMPTS):
            try:
                self.client.reserve(route_id, 1)
                return
            except DispatchPauseError as exc:
                last = exc
                if attempt + 1 < RESERVE_ATTEMPTS:
                    sleep(RESERVE_BACKOFF_SECONDS * (attempt + 1))
        # A failed ledger write cannot authorize another scarce-quota method request.
        raise DispatchPauseError(f"could not reserve {route_id}: {last}") from last


def _control(no_pause: bool) -> Any:
    if no_pause or not (
        os.environ.get("LLM_DISPATCH_V2_URL") or os.environ.get("CITYPODS_LLM_DISPATCH_V2_URL")
    ):
        return NoDispatchControl()
    return WorkerDispatchControl(DispatchPauseClient())


def evidence_report(limits: Mapping[str, Any], providers: set[str], control: Any) -> int:
    """Use the production planner so evidence checks obey spacing, quota and JSON verification."""
    from citypods.provider_catalog.quality import QualityIndex

    report = reconcile(
        limits,
        load_lanes(),
        load_decisions(),
        QualityIndex(),
        {},
        session=requests.Session(),
        control=control,
        today=datetime.now(UTC).date(),
        providers=providers or None,
    )
    for observation in report.observations:
        print(observation)
    for anomaly in report.anomalies:
        print(f"{anomaly.route_id}: {anomaly.verdict}: {anomaly.reason}")
    for candidate in report.candidates:
        print(f"{candidate.key}: proven; JSON method {candidate.structured_output_method}")
    return 0


def _context_history_offers(limits):
    """The context-probe cap offers ``/apply`` would rebuild now, or None if history is unread."""
    from citypods.provider_catalog.evidence import (
        discover_context_references,
        verified_context_history,
    )
    from citypods.provider_catalog.limits import context_cap_changes

    now = datetime.now(UTC)
    try:
        repository = os.environ["GITHUB_REPOSITORY"]
        references = discover_context_references(repository=repository, now=now)
        history, _accepted, deferred = verified_context_history(
            references, limits, repository=repository, now=now
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.CalledProcessError,
        zipfile.BadZipFile,
        zlib.error,
    ) as exc:
        print(f"cap offers not rebuilt: context history unavailable ({type(exc).__name__})")
        return None
    return None if deferred else context_cap_changes(history, limits, now=now)


def _apply_remeasure_review(report, discovery_history, limits, older=None):
    """Offer review/54 §8.14 cap changes from history plus this run's sessions; record state."""
    from citypods.provider_catalog.limits import merge_context_changes, remeasure_review
    from citypods.provider_catalog.reconcile import _history_with_run_sessions

    review = remeasure_review(
        _history_with_run_sessions(discovery_history, report.discovery_sessions),
        limits,
        now=datetime.now(UTC),
    )
    older = report.context_changes if older is None else older
    report.context_changes = list(merge_context_changes(older, review.changes))
    report.state.setdefault("last_full", {})["context_changes"] = list(report.context_changes)
    report.state["remeasure"] = {
        "details": review.details,
        "pending": [
            {
                "route_id": rid,
                "axis": axis,
                "cap": cap,
                "date": observation.day.isoformat(),
                "candidate": observation.candidate,
            }
            for rid, axis, cap, observation in review.pending
        ],
        "sessions": list(report.remeasure_sessions),
    }


def _carry_rate_state(report, previous_state):
    """Retain advisory offers on manual scans or unavailable history; writers reauthenticate."""
    for key in ("rate_evidence_refs", "rate_observations", "rate_changes"):
        report.state[key] = previous_state.get(key, [])
    prior = (previous_state.get("last_full") or {}).get(
        "rate_changes", previous_state.get("rate_changes", [])
    )
    try:
        report.rate_changes = [RateChange(**c) for c in prior or []]
    except (TypeError, ValueError):
        report.rate_changes = []
    report.state["last_full"]["rate_changes"] = [asdict(c) for c in report.rate_changes]
    report.state["rate_changes"] = [asdict(c) for c in report.rate_changes]


def manual_context_canary(args, limits, control):
    """Run only selected, server-approved contexts; never discover models or publish choices."""
    import time

    from citypods.llm_rate_probe import RateProbeRunner
    from citypods.provider_catalog.evidence import (
        _context_catalog_digest,
        context_artifact,
        digest,
        discover_context_references,
        verified_context_history,
    )
    from citypods.provider_catalog.probe import build_context_request
    from citypods.provider_catalog.reconcile import Report, _measure_context_routes
    from citypods.provider_catalog.registry import rules_for
    from citypods.provider_catalog.rules import context_parser_support

    if (
        os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or os.environ.get("GITHUB_REF") != "refs/heads/main"
        or args.due_only
        or args.sync_issues
        or args.no_pause
        or args.provider
        or args.rate_evidence
        or args.backtest
        or args.evidence_report
        or not isinstance(control, WorkerDispatchControl)
    ):
        raise ValueError(
            "manual context requires isolated workflow_dispatch on main with Worker control"
        )
    route_ids = args.context_routes.split(",")
    if (
        not 1 <= len(route_ids) <= 8
        or len(set(route_ids)) != len(route_ids)
        or any(not rid or rid != rid.strip() for rid in route_ids)
        or not 0 < args.context_calls <= 8
        or not 0 < args.context_input <= 524288
        or not 0 < args.context_output <= 32768
        or not 0 < args.context_input_budget <= 2097152
        or not 0 < args.context_output_budget <= 131072
        or not 0 < len(args.context_purpose.strip()) <= 256
    ):
        raise ValueError("invalid manual context selection or limits")
    dimensions = (
        ["input", "output"] if args.context_dimension == "both" else [args.context_dimension]
    )
    now = datetime.now(UTC)
    repository = os.environ["GITHUB_REPOSITORY"]
    run_id, head_sha = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_SHA"]
    from citypods.provider_catalog.evidence import _gh_json

    run = _gh_json(f"repos/{repository}/actions/runs/{run_id}")
    workflow = _gh_json(f"repos/{repository}/actions/workflows/provider-catalog-reconcile.yml")
    if (
        str(run.get("id")) != run_id
        or run.get("event") != "workflow_dispatch"
        or run.get("head_sha") != head_sha
        or run.get("head_branch") != "main"
        or run.get("workflow_id") != workflow.get("id")
        or workflow.get("path") != ".github/workflows/provider-catalog-reconcile.yml"
        or (run.get("head_repository") or {}).get("full_name") != repository
        or run.get("status") != "in_progress"
    ):
        raise ValueError("untrusted manual context workflow")
    compiled = json.loads(
        (REPO_ROOT / "workers/llm-dispatch-v2/src/dispatch_limits.json").read_text()
    )
    status = control.client.context_status(Selection("global"))
    if _context_catalog_digest(compiled) != status["catalog_digest"]:
        raise ValueError("deployed context catalog differs from checkout")
    routes = {route["route_id"]: route for route in limits["routes"]}
    selected = []
    for rid in route_ids:
        route = routes.get(rid)
        ready = status["routes"].get(rid) or {}
        if (
            not route
            or route.get("free") is not True
            or route.get("rpd") == 0
            or not ready.get("enabled")
            or ready.get("quota_scope")
            != f"{route['provider']}:{route['account_id']}:{route['upstream_model']}"
        ):
            raise ValueError("manual context route not approved or quota unknown")
        if "input" in dimensions:
            manual_ceilings = status.get("manual_input_ceilings")
            if not isinstance(manual_ceilings, dict):
                # Compatibility with a Worker deployed before the manual-only ceiling field.
                manual_ceilings = status.get("input_ceilings", {})
            if args.context_input > manual_ceilings.get(rid, 524288):
                raise ValueError("manual input ceiling exceeds approved route authority")
        if dimensions == ["input"] and args.context_output > 256:
            raise ValueError("input canary output reservation cannot exceed 256")
        if "output" in dimensions and not status.get("output_enabled"):
            raise ValueError("manual output is not approved")
        cfg, rules = limits["providers"][route["provider"]], rules_for(route["provider"])
        for dimension in dimensions:
            request = build_context_request(
                route,
                cfg,
                rules,
                dimension=dimension,
                target=1000,
                ratio=route.get("input_token_ratio") or 1,
                attempt_ordinal=1,
                nonce="offline-identity-" * 4,
            )
            if not context_parser_support(rules, request)[0]:
                raise ValueError("manual context parser unsupported")
        selected.append(route)
    references = discover_context_references(repository=repository, now=now, manual=True)
    history, _accepted, gaps = verified_context_history(
        references, limits, repository=repository, now=now, manual=True
    )
    if gaps:
        raise ValueError("manual context history unavailable")
    authority = {
        "route_ids": route_ids,
        "dimensions": dimensions,
        "max_requests": args.context_calls,
        "max_input": args.context_input_budget,
        "max_output": args.context_output_budget,
        "per_call_input": args.context_input,
        "per_call_output": args.context_output,
        "purpose": args.context_purpose.strip(),
    }
    opened = control.client.start_manual_context(run_id, status["catalog_digest"], **authority)
    report = Report()
    context = {
        "manual": True,
        "run_id": run_id,
        "head_sha": head_sha,
        "deadline_ms": opened.deadline_ms,
        "history": history,
        "rotation": {},
        "catalog_digest": status["catalog_digest"],
        "readiness": status["routes"],
        "dimensions": dimensions,
        "per_call_input": args.context_input,
        "per_call_output": args.context_output,
        "budget": {
            "remaining_input": opened.remaining_input,
            "remaining_output": opened.remaining_output,
            "remaining_requests": opened.remaining_requests,
        },
    }
    before = None
    failure = None
    errors = []
    pause_evidence = []
    try:
        before = control.client.context_status(Selection("global")).get("manual_session")
        for provider in dict.fromkeys(route["provider"] for route in selected):
            cfg, rules = limits["providers"][provider], rules_for(provider)
            runner = RateProbeRunner(
                apply=True,
                max_requests_total=args.context_calls,
                max_requests_per_route=args.context_calls,
            )
            pause = None
            try:
                with control.paused(provider) as pause, requests.Session() as session:
                    _measure_context_routes(
                        report,
                        context,
                        [route for route in selected if route["provider"] == provider],
                        cfg,
                        rules,
                        runner,
                        pause,
                        control,
                        session,
                        sleep=time.sleep,
                        cooldown=rules.canary_interval_seconds,
                    )
            finally:
                if pause is not None:
                    pause_evidence.append(
                        {
                            "provider": provider,
                            "drained": pause.drained,
                            "in_flight_at_start": pause.in_flight_at_start,
                            "waited_ms": round(pause.waited_seconds * 1000),
                            "pause_expired": pause.pause_expired,
                            "contended": pause.contended,
                        }
                    )
    except Exception as exc:
        failure = exc
        errors.append({"stage": "measurement", "type": type(exc).__name__})
    finally:
        try:
            control.client.finish_manual_context(run_id, status["catalog_digest"])
        except Exception as exc:
            failure = failure if failure is not None else exc
            errors.append({"stage": "cleanup", "type": type(exc).__name__})
    after = None
    try:
        after = control.client.context_status(Selection("global")).get("manual_session")
    except Exception as exc:
        failure = failure if failure is not None else exc
        errors.append({"stage": "status", "type": type(exc).__name__})
    try:
        artifact = context_artifact(
            report.context_observations,
            limits,
            repository=repository,
            run_id=run_id,
            head_sha=head_sha,
            now=datetime.now(UTC),
            catalog_digest=status["catalog_digest"],
            attempted_routes=report.context_attempted_routes,
            states=report.context_states,
            pause_evidence=pause_evidence,
        )
        artifact["payload"].update(
            {
                "kind": "manual_context",
                "authority": authority,
                "accounting_before": before,
                "accounting_after": after,
                "run_status": "failed" if failure is not None else "success",
                "errors": errors,
            }
        )
        artifact["payload_digest"] = digest(artifact["payload"])
        args.context_evidence.write_text(json.dumps(artifact, sort_keys=True, indent=2) + "\n")
    except Exception:
        if failure is not None:
            raise failure from None
        raise
    if failure is not None:
        raise failure
    for observation in report.observations:
        print(observation)
    for observation in report.context_observations:
        print(
            "context diagnostic: "
            f"route={observation.route_id} dimension={observation.dimension} "
            f"outcome={observation.outcome} reason={observation.diagnostic_code} "
            f"http={observation.http_status} http_class={observation.http_error_class} "
            f"provider_class={observation.provider_error_class} "
            f"reserved_input={observation.reserved_input} "
            f"actual_input={observation.reported_input} "
            f"actual_output={observation.reported_output} "
            f"duration_ms={observation.duration_ms} "
            f"first_byte_ms={observation.first_byte_ms} "
            f"rate_limit_requests={observation.rate_limit_limit_requests} "
            f"rate_remaining_requests={observation.rate_limit_remaining_requests} "
            f"rate_reset_requests_ms={observation.rate_limit_reset_requests_ms} "
            f"rate_limit={observation.rate_limit_limit_tokens} "
            f"rate_remaining={observation.rate_limit_remaining_tokens} "
            f"rate_reset_ms={observation.rate_limit_reset_tokens_ms} "
            f"retry_after_ms={observation.retry_after_ms}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--provider", action="append", default=[])
    parser.add_argument("--sync-issues", action="store_true")
    parser.add_argument("--due-only", action="store_true")
    parser.add_argument(
        "--state-artifact",
        type=Path,
        help="write bulk reconcile memory here (uploaded as an artifact) instead of the issue",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="with --due-only: also health-check the least recently checked share of routes",
    )
    parser.add_argument(
        "--weekly-full",
        action="store_true",
        help=(
            "run the weekly full path (new-route discovery, configured-route re-measure) from a "
            "manual main dispatch; needs --discovery-evidence and no other mode"
        ),
    )
    parser.add_argument("--no-pause", action="store_true")
    parser.add_argument("--rate-evidence", type=Path)
    parser.add_argument("--discovery-enabled", action="store_true")
    parser.add_argument("--discovery-axis", choices=("all", "input", "output"), default="all")
    parser.add_argument(
        "--discovery-candidate",
        help="exact provider/model identity for a one-route manual discovery canary",
    )
    parser.add_argument("--discovery-evidence", type=Path)
    parser.add_argument("--context-evidence", type=Path)
    parser.add_argument("--manual-context", action="store_true")
    parser.add_argument("--context-routes", default="")
    parser.add_argument("--context-dimension", choices=("input", "output", "both"), default="input")
    parser.add_argument("--context-calls", type=int, default=2)
    parser.add_argument("--context-input", type=int, default=8192)
    parser.add_argument("--context-output", type=int, default=256)
    parser.add_argument("--context-input-budget", type=int, default=2097152)
    parser.add_argument("--context-output-budget", type=int, default=131072)
    parser.add_argument("--context-purpose", default="")
    parser.add_argument("--evidence-report", action="store_true")
    parser.add_argument(
        "--backtest",
        action="store_true",
        help="would discovery re-find each configured model? (catalog reads only, no canaries)",
    )
    args = parser.parse_args(argv)

    limits = yaml.safe_load(LIMITS_PATH.read_text(encoding="utf-8"))
    if args.sync_issues and args.provider:
        parser.error("--sync-issues rewrites the whole issue; run it without --provider")
    unknown = set(args.provider) - set(limits.get("providers") or {})
    if unknown:
        parser.error(f"unknown provider(s): {', '.join(sorted(unknown))}")
    control = _control(args.no_pause)
    if args.manual_context:
        if args.context_evidence is None:
            parser.error("manual context requires an evidence path")
        return manual_context_canary(args, limits, control)
    if args.evidence_report:
        return evidence_report(limits, set(args.provider), control)

    from citypods.provider_catalog.reconcile import (
        DISCOVERY_ACTIVATION_ENABLED,
        DISCOVERY_SCHEDULED_ENABLED,
    )

    if args.discovery_enabled and not DISCOVERY_ACTIVATION_ENABLED:
        parser.error("manual request-cap discovery is disabled by the activation gate")
    if args.discovery_candidate and not args.discovery_enabled:
        parser.error("a discovery candidate requires manual request-cap discovery")
    if args.discovery_axis != "all" and not (args.discovery_enabled and args.discovery_candidate):
        parser.error("axis selection requires an exact manual discovery candidate")
    if args.discovery_candidate:
        provider, separator, model = args.discovery_candidate.partition("/")
        if (
            not separator
            or not provider
            or not model
            or provider not in limits.get("providers", {})
        ):
            parser.error("discovery candidate must be an exact provider/model catalog identity")
        if os.environ.get("GITHUB_EVENT_NAME") not in {None, "workflow_dispatch"}:
            parser.error("an exact discovery candidate is only valid for manual dispatch")
    if args.weekly_full and (
        args.due_only
        or args.incremental
        or args.provider
        or args.no_pause
        or args.discovery_enabled
        or args.manual_context
        or args.context_evidence
        or args.rate_evidence
        or args.discovery_evidence is None
        or not isinstance(control, WorkerDispatchControl)
        or os.environ.get("GITHUB_REF") != "refs/heads/main"
        or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
    ):
        parser.error(
            "--weekly-full is a manual main dispatch with a Worker pause and discovery evidence, "
            "and no other mode"
        )
    if args.discovery_enabled and (
        args.due_only
        or args.provider
        or args.no_pause
        or args.manual_context
        or args.context_evidence
        or not isinstance(control, WorkerDispatchControl)
        or os.environ.get("GITHUB_REF") not in {None, "refs/heads/main"}
        or os.environ.get("GITHUB_EVENT_NAME") not in {None, "schedule", "workflow_dispatch"}
        or args.discovery_evidence is None
    ):
        parser.error("request-cap discovery requires a full run, Worker pause and evidence path")
    if args.backtest:
        session = requests.Session()
        rows = backtest_discovery(
            limits,
            load_lanes(),
            fetch_quality_index(session),
            session=session,
            providers=set(args.provider) or None,
        )
        found = sum(r.gate == "discoverable" for r in rows)
        print(f"discovery recall: {found}/{len(rows)} configured models")
        for r in rows:
            score = f"{r.score:g}" if r.score is not None else "-"
            missed = (
                sorted(set(r.lanes_actual) - set(r.lanes_offered))
                if r.gate == "discoverable"
                else []
            )
            print(
                f"  {r.provider:10} {r.model:48} {r.gate:26} AA={score:5} "
                f"lanes={','.join(r.lanes_actual) or '-'}"
                + (f" NOT-OFFERED={','.join(missed)}" if missed else "")
            )
        return 0

    today = datetime.now(UTC).date()
    existing = find_issue() if args.sync_issues else None
    previous_state: dict[str, Any] = {}
    if args.sync_issues and os.environ.get("GITHUB_REPOSITORY"):
        from citypods.provider_catalog.evidence import _gh_download, _gh_json
        from citypods.provider_catalog.state_store import restore_latest_state

        loaded, note = restore_latest_state(
            repository=os.environ["GITHUB_REPOSITORY"],
            now=datetime.now(UTC),
            api=_gh_json,
            download=_gh_download,
        )
        print(f"state: {note}")
        if loaded is not None:
            previous_state = loaded
    if not previous_state and args.sync_issues:
        # One-time migration or local fallback: read state from open (or legacy closed) issue.
        seed_issue = existing or find_issue(include_closed=True)
        previous_state = decode_state((seed_issue or {}).get("body") or "")
        if previous_state.get("bulk_ref") and os.environ.get("GITHUB_REPOSITORY"):
            from citypods.provider_catalog.evidence import _gh_download, _gh_json
            from citypods.provider_catalog.state_store import restore_bulk

            previous_state, note = restore_bulk(
                previous_state,
                repository=os.environ["GITHUB_REPOSITORY"],
                api=_gh_json,
                download=_gh_download,
            )
            print(f"state: {note}")
    rate_run_id = ""
    early = set()
    if args.rate_evidence:
        if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
            parser.error("rate artifacts require a scheduled workflow run")
        rate_run_id = os.environ["GITHUB_RUN_ID"]
        if isinstance(control, WorkerDispatchControl) and args.due_only:
            try:
                stats = control.client.rate_failures()
                early = early_rate_routes(
                    stats.get("route_failures") or [], limits, previous_state, today=today
                )
            except DispatchPauseError:
                print("early rate checks deferred: Worker telemetry unavailable")
    if args.incremental:
        if not args.due_only:
            parser.error("--incremental requires --due-only")
        # Each daily run checks the stalest seventh of the routes, so all are seen within a week
        # without the full run's cost, and a dead route is found within days instead of at the
        # next weekly run.
        stale = stale_health_routes(limits, previous_state, today=today)
        print(f"incremental: health-checking {len(stale)} least recently checked route(s)")
        early = early | stale
        if isinstance(control, WorkerDispatchControl):
            try:
                rows = control.client.availability_failures().get("route_failures") or []
                suspects = availability_suspect_routes(rows, limits, previous_state, today=today)
                print(f"incremental: {len(suspects)} route(s) failing as unavailable today")
                early = early | suspects
            except DispatchPauseError:
                print("availability signals unavailable: Worker telemetry unavailable")
    context_run = None
    context_status = None
    discovery_history = ()
    discovery_history_gaps = ()
    discovery_history_unavailable = False
    discovery_history_calls = {}
    discovery_successful_input_evidence = set()
    retry_receipts = {}
    if args.discovery_evidence:
        now = datetime.now(UTC)
        repository = os.environ.get("GITHUB_REPOSITORY")
        if not repository:
            parser.error("request-cap discovery requires repository provenance")
        try:
            references = discover_discovery_references(repository=repository, now=now)
            discovery_history, accepted, discovery_history_gaps = verified_discovery_history(
                references, repository=repository, now=now
            )
            # Gaps in the artifact history (not in the retry-receipt scan below) mean a recent
            # session may be missing, so a measured axis could look due.
            discovery_history_unavailable = bool(discovery_history_gaps)
            for accepted_run in accepted:
                for identity, calls in accepted_run.get("call_counts", {}).items():
                    discovery_history_calls[identity] = (
                        discovery_history_calls.get(identity, 0) + calls
                    )
                discovery_successful_input_evidence.update(
                    accepted_run.get("successful_input_evidence", [])
                )
            if args.due_only:
                receipt_rows, receipt_gaps = discover_discovery_retry_receipts(
                    repository=repository, now=now
                )
                discovery_history_gaps += receipt_gaps
                consumed = {
                    receipt_id for run in accepted for receipt_id in run.get("receipt_ids", [])
                }
                configured = {
                    f"{route.get('provider')}/{route.get('upstream_model')}"
                    for route in limits.get("routes") or []
                }
                used_providers = set()
                # A partially enumerated receipt set can hide a second authorization for
                # the same route. Do not spend provider calls unless the bounded scan closed.
                if receipt_gaps:
                    receipt_rows = ()
                for receipt in sorted(
                    receipt_rows, key=lambda row: (row["earliest_date"], row["comment_id"])
                ):
                    key = receipt["candidate_key"]
                    provider, separator, model = key.partition("/")
                    if (
                        receipt["earliest_date"] > today.isoformat()
                        or receipt["receipt_id"] in consumed
                        or key in configured
                        or provider in used_providers
                        or not separator
                        or not model
                        or provider not in limits.get("providers", {})
                        or len(retry_receipts) >= 2
                    ):
                        continue
                    retry_receipts[key] = receipt["receipt_id"]
                    used_providers.add(provider)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            subprocess.CalledProcessError,
            zipfile.BadZipFile,
            zlib.error,
        ) as exc:
            discovery_history_unavailable = True
            discovery_history_gaps = (
                f"request-cap history or retry receipts unavailable ({type(exc).__name__})",
            )
    if (
        args.due_only
        and not args.incremental
        and not previous_state.get("deferred")
        and not early
        and not retry_receipts
    ):
        print("due-only: no deferred checks or request-cap retries; nothing to do")
        return 0
    if args.context_evidence:
        if (
            os.environ.get("GITHUB_EVENT_NAME") != "schedule"
            or args.due_only
            or args.provider
            or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or os.environ.get("GITHUB_EVENT_SCHEDULE") != "07 10 * * 1"
        ):
            parser.error("context evidence is weekly scheduled main only")
        # Review/54 §8.14 replaced the scheduled context pilot (#2221): its Worker session expired
        # 60 minutes after opening, before the run reached the provider, so it never measured.
        # Configured caps are re-measured inside each provider's drain instead. The manual context
        # trigger keeps its own path (manual_context_canary).
        print("context calibration: scheduled session not opened (review/54 §8.14 re-measures)")
    session = requests.Session()
    quality = fetch_quality_index(session)
    # AA entries the maintainer accepted as a model's match (ticked under Decisions) apply now.
    aa_matches = accepted_aa_matches((existing or {}).get("body") or "", previous_state)
    if quality is not None:
        quality.aliases = dict(aa_matches)
    # The weekly full run and the daily incremental run (scheduled, or repeated by hand with the
    # `incremental` dispatch input) measure candidates; the daily run measures for up to two hours.
    activated_schedule = (
        DISCOVERY_ACTIVATION_ENABLED
        and DISCOVERY_SCHEDULED_ENABLED
        and (
            args.weekly_full
            or (
                os.environ.get("GITHUB_EVENT_NAME") == "schedule"
                and os.environ.get("GITHUB_EVENT_SCHEDULE") == "07 10 * * 1"
            )
            or (
                args.incremental
                and os.environ.get("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}
                and not args.discovery_enabled
                and os.environ.get("GITHUB_REF") in {None, "refs/heads/main"}
            )
        )
    )
    # A queued receipt is not itself live-call authority. A reviewed activation change must
    # authorize scheduled sessions and retries alike.
    discovery_enabled = DISCOVERY_ACTIVATION_ENABLED and (
        args.discovery_enabled or activated_schedule or bool(retry_receipts)
    )
    discovery_automatic = bool(activated_schedule and not args.discovery_enabled)
    if args.discovery_enabled and not args.discovery_candidate and not retry_receipts:
        parser.error("manual request-cap discovery requires one exact new-route candidate")
    if args.discovery_candidate and retry_receipts:
        parser.error("select either a new candidate or an authenticated retry, not both")
    if discovery_enabled and (
        args.provider
        or args.no_pause
        or not isinstance(control, WorkerDispatchControl)
        or args.discovery_evidence is None
    ):
        parser.error("request-cap discovery requires Worker pause and an evidence path")
    if retry_receipts and not discovery_enabled:
        print("request-cap retries deferred until the reviewed discovery activation is enabled")
        retry_receipts = {}

    def write_evidence(sessions):
        # Rewritten after every session so a run that later crashes still leaves its
        # authenticated results (the 2026-11-02 weekly-full lost them when it aborted).
        if sessions:
            args.discovery_evidence.write_text(
                json.dumps(
                    discovery_artifact(
                        sessions,
                        repository=os.environ.get("GITHUB_REPOSITORY", "local/local"),
                        run_id=os.environ.get("GITHUB_RUN_ID", "local"),
                        head_sha=os.environ.get("GITHUB_SHA", "0" * 40),
                        now=datetime.now(UTC),
                    ),
                    indent=2,
                )
                + "\n"
            )

    weekly_full = args.weekly_full or (
        os.environ.get("GITHUB_EVENT_NAME") == "schedule"
        and os.environ.get("GITHUB_EVENT_SCHEDULE") == "07 10 * * 1"
        and not args.due_only
        and not args.incremental
        and not args.provider
    )
    remeasure = weekly_full and bool(args.discovery_evidence) and not discovery_history_gaps
    if weekly_full and not remeasure:
        why = f" ({discovery_history_gaps[0]})" if discovery_history_gaps else ""
        print(
            f"configured-route re-measure skipped: authenticated discovery history unavailable{why}"
        )
    # The daily slice: an incremental run that also writes discovery evidence (so its sessions
    # count as history for the two-day reduction rule) and has authenticated history.
    daily_remeasure = (
        args.incremental
        and args.due_only
        and bool(args.discovery_evidence)
        and not args.discovery_enabled
        and not args.provider
        # A gap in the retry-receipt scan does not make history unreliable; a failed history
        # load does (every route would look due).
        and not discovery_history_unavailable
    )
    report = reconcile(
        limits,
        load_lanes(),
        load_decisions(),
        quality,
        previous_state,
        session=session,
        control=control,
        today=today,
        providers=set(args.provider) or None,
        due_only=args.due_only,
        rate_run_id=rate_run_id,
        early_rate_checks=early,
        new_models=args.incremental,
        measure_pending=args.incremental,
        discovery_time_budget_seconds=DAILY_DISCOVERY_SECONDS if args.incremental else None,
        discovery_sessions_sink=write_evidence if args.discovery_evidence else None,
        context_run=context_run,
        discovery_enabled=discovery_enabled,
        discovery_automatic=discovery_automatic,
        discovery_axis=args.discovery_axis,
        discovery_history=discovery_history,
        discovery_history_calls=discovery_history_calls,
        discovery_successful_input_evidence=discovery_successful_input_evidence,
        discovery_run_id=os.environ.get("GITHUB_RUN_ID", ""),
        discovery_receipt_ids=retry_receipts,
        retry_candidate_keys=set(retry_receipts) if retry_receipts else None,
        candidate_keys={args.discovery_candidate} if args.discovery_candidate else None,
        remeasure_time_budget_seconds=(
            REMEASURE_SECONDS if remeasure else REMEASURE_DAILY_SECONDS if daily_remeasure else None
        ),
        remeasure_workers=REMEASURE_WORKERS if remeasure or daily_remeasure else 1,
        remeasure_session_factory=requests.Session,
        remeasure_run_seconds=(
            REMEASURE_RUN_SECONDS - (time.monotonic() - SCRIPT_STARTED)
            if remeasure
            else REMEASURE_DAILY_RUN_SECONDS - (time.monotonic() - SCRIPT_STARTED)
            if daily_remeasure
            else None
        ),
        **(
            {
                "remeasure_session_ceiling": REMEASURE_DAILY_SESSION_CEILING,
                "remeasure_daily_rpd_share": REMEASURE_DAILY_RPD_SHARE,
            }
            if daily_remeasure
            else {}
        ),
    )
    report.observations.extend(discovery_history_gaps)
    _carry_rate_state(report, previous_state)
    report.state["aa_matches"] = {key: list(value) for key, value in aa_matches.items()}
    if args.rate_evidence:
        now = datetime.now(UTC)
        repository = os.environ["GITHUB_REPOSITORY"]
        envelope = rate_artifact(
            report.rate_observations,
            limits,
            repository=repository,
            run_id=rate_run_id,
            head_sha=os.environ["GITHUB_SHA"],
            now=now,
            attempted_routes=report.rate_attempted_routes,
        )
        args.rate_evidence.write_text(json.dumps(envelope, indent=2) + "\n")
        try:
            references = discover_rate_references(repository=repository, now=now)
            history, accepted, deferred = verified_rate_history(
                references,
                limits,
                repository=repository,
                now=now,
            )
            # Current observations may offer advisory choices; only a completed successful
            # artifact can authorize the subsequent trusted writer.
            current = {
                "run_id": rate_run_id,
                "payload_digest": envelope["payload_digest"],
                "observed_at": now.isoformat(),
                "attempted_routes": sorted(report.rate_attempted_routes),
            }
            accepted = (*accepted, current)
            recent = scope_recent_runs(accepted, limits)
            merged = merge_observations(history, report.rate_observations, now=now)
            changes, mismatch = configured_limit_changes(
                merged, limits, now=now, recent_runs=recent
            )
            report.rate_changes = list(changes)
            report.observations.extend((*deferred, *mismatch))
            report.state["rate_evidence_refs"] = list(accepted)
            report.state["rate_observations"] = [asdict(o) for o in merged]
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            subprocess.CalledProcessError,
            zipfile.BadZipFile,
            zlib.error,
        ):
            report.observations.append("rate history unavailable; offers deferred")
        report.state["last_full"]["rate_changes"] = [asdict(c) for c in report.rate_changes]
        report.state["rate_changes"] = [asdict(c) for c in report.rate_changes]
    if args.context_evidence:
        from citypods.provider_catalog.evidence import context_artifact
        from citypods.provider_catalog.limits import context_cap_changes

        envelope = context_artifact(
            report.context_observations,
            limits,
            repository=os.environ["GITHUB_REPOSITORY"],
            run_id=os.environ["GITHUB_RUN_ID"],
            head_sha=os.environ["GITHUB_SHA"],
            now=datetime.now(UTC),
            catalog_digest=(context_status or {}).get("catalog_digest", "0" * 64),
            attempted_routes=report.context_attempted_routes,
            states=report.context_states,
        )
        args.context_evidence.write_text(json.dumps(envelope, indent=2) + "\n")
        if context_run:
            report.context_changes = list(
                # Advisory until this run succeeds; /apply independently authenticates its artifact.
                context_cap_changes(
                    (*context_run["history"], *report.context_observations),
                    limits,
                    now=datetime.now(UTC),
                )
            )
        report.state["last_full"]["context_changes"] = list(report.context_changes)
    if previous_state.get("remeasure"):
        report.state["remeasure"] = previous_state["remeasure"]
    if remeasure or daily_remeasure:
        # Rebuild rather than carry: the issue then lists what /apply can actually do.
        # The scheduled context-probe run leaves context history alone when probing is off;
        # the next daily run rebuilds what it offered.
        older = None
        if context_run:
            older = report.context_changes
        elif not args.context_evidence:
            older = _context_history_offers(limits)
        if older is not None:
            _apply_remeasure_review(report, discovery_history, limits, older)
            report.context_authoritative = True
        elif remeasure:
            _apply_remeasure_review(report, discovery_history, limits)
    if args.discovery_evidence and report.discovery_sessions:
        # An evidence envelope that fails its own schema must not also lose the run's state and
        # issue update (2026-11-03: a 4th daily session tripped the old 3-session cap here).
        try:
            envelope = discovery_artifact(
                report.discovery_sessions,
                repository=os.environ.get("GITHUB_REPOSITORY", "local/local"),
                run_id=os.environ.get("GITHUB_RUN_ID", "local"),
                head_sha=os.environ.get("GITHUB_SHA", "0" * 40),
                now=datetime.now(UTC),
            )
        except ValueError as exc:
            print(f"::error::discovery evidence not written ({exc}); state is still saved")
        else:
            args.discovery_evidence.write_text(json.dumps(envelope, indent=2) + "\n")
    if not args.due_only and not args.provider:
        # Self-check (catalog reads only): would discovery re-find what is already configured?
        # A drop here means a plugin gate drifted from how routes are actually chosen.
        report.observations.append(
            backtest_summary(backtest_discovery(limits, load_lanes(), quality, session=session))
        )
        report.state["last_full"]["observations"] = list(report.observations)
    if args.state_artifact and os.environ.get("GITHUB_RUN_ID"):
        import hashlib

        from citypods.provider_catalog.state_store import encode_full_state

        full_bytes = encode_full_state(report.state)
        args.state_artifact.write_bytes(full_bytes)
        report.state["bulk_ref"] = {
            "run_id": str(os.environ["GITHUB_RUN_ID"]),
            "sha256": hashlib.sha256(full_bytes).hexdigest(),
        }
    print(
        f"reconciliation: {len(report.candidates)} candidate(s), "
        f"{len(report.anomalies)} anomaly(ies), {len(report.observations)} observation(s)"
    )
    if args.sync_issues:
        print(
            sync_issue(
                report,
                run_date=today.isoformat(),
                limits=limits,
                lanes=load_lanes(),
                decisions=load_decisions(),
                today=today,
            )
        )
    else:
        print(render_body(report, run_date=today.isoformat()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
