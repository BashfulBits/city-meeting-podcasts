"""The Worker health report turns the bounded /v2/stats?health=1 view into agent-ready actions."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import llm_worker_health as health  # noqa: E402

NOW = 1_797_854_400_000  # 2026-12-24T12:00:00Z


def _report(*, findings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "health_version": 1,
        "now": NOW,
        "status": "critical" if findings else "healthy",
        "summary": {
            "error_findings": sum(1 for item in findings or [] if item["severity"] == "error"),
            "warning_findings": sum(1 for item in findings or [] if item["severity"] == "warning"),
        },
        "findings": findings or [],
        "queued": {
            "total": 12,
            "oldest_age_ms": 2_700_000,
            "lanes": [
                {
                    "purpose": "chapter-agenda",
                    "category": "batch",
                    "queued": 12,
                    "daily_quota": 50,
                    "percent_used": 24.0,
                    "oldest_pending_age_ms": 2_700_000,
                    "models": [
                        {
                            "model": "model/ok",
                            "canonical_model": "model/ok",
                            "queued": 9,
                            "healthy_route_serves": True,
                            "healthy_routes": ["route-ok"],
                        },
                        {
                            "model": "model/capped",
                            "canonical_model": "model/capped",
                            "queued": 2,
                            "healthy_route_serves": False,
                            "healthy_routes": [],
                        },
                    ],
                    "models_unknown_jobs": 1,
                    "unroutable_jobs": 2,
                }
            ],
        },
        "claim": {
            "last_at": NOW - 60_000,
            "last_result": "empty",
            "last_reason": "no_eligible_route",
            "empty_count_today": 5,
            "reason_counts_today": {"no_eligible_route": 5},
            "last_empty_diagnostics": {
                "at": NOW - 60_000,
                "rejections": {"route_capacity": 4},
                "candidate_frontiers": {},
                "routes": {"route_health": {}, "route_capacity": {}, "route_concurrency": {}},
            },
        },
        "decision_batches": {
            "by_model": {
                "karpo-9b-fp8": {
                    "by_purpose": {
                        "judge:anchor": {
                            "queued": 4,
                            "in_flight": 0,
                            "oldest_queued_age_seconds": 3600,
                        }
                    }
                }
            }
        },
        "leases": {
            "active_bundles": 0,
            "active_calls": 0,
            "expired_bundles": 1,
            "expired_leases": 0,
            "in_flight_by_route": {},
            "in_flight_by_provider": {},
        },
        "recovery": {"last_results": {}},
        "routes": {
            "total": 3,
            "counts": {
                "total": 3,
                "healthy": 1,
                "backoff": 1,
                "exhausted": 1,
                "paused": 0,
                "stood_down": 0,
                "misconfigured": 0,
                "half_open": 0,
            },
            "next_auto_recovery_at": NOW + 600_000,
            "healthy": [
                {
                    "route_id": "route-ok",
                    "model": "model/ok",
                    "provider": "pa",
                    "capacity": 1,
                    "in_flight": 0,
                    "rpd_used": 10,
                    "rpd_limit": 500,
                }
            ],
            "backoff": [
                {
                    "route_id": "route-blocked",
                    "model": "model/blocked",
                    "provider": "pb",
                    "reason": "route_gone",
                    "blocked_until": NOW + 600_000,
                    "last_provider_status": 410,
                    "health_rung": 0,
                    "health_class": None,
                    "in_flight": 0,
                }
            ],
            "exhausted": [
                {
                    "route_id": "route-capped",
                    "model": "model/capped",
                    "provider": "pc",
                    "reason": "rpd_exhausted",
                    "resets_at": NOW + 1_800_000,
                    "in_flight": 0,
                }
            ],
            "half_open": [
                {
                    "route_id": "route-probe",
                    "model": "model/probe",
                    "provider": "pd",
                    "reason": "health_ladder_half_open",
                    "health_rung": 1,
                    "health_class": "timeout",
                    "in_flight": 0,
                }
            ],
            "paused": [],
            "misconfigured": [],
            "stood_down": [],
            "retired": [{"route_id": "old-route"}],
        },
        "failures_today": {
            "utc_day": "2026-12-24",
            "rows": [
                {
                    "route_id": "route-blocked",
                    "failure_class": "route_gone",
                    "count": 2,
                    "last_status": 410,
                    "last_seen_at": NOW - 120_000,
                }
            ],
            "truncated": False,
        },
        "ingress": {
            "open": True,
            "enqueue_open": True,
            "reasons": [],
            "reserved_jobs_total": 0,
            "lanes": [],
        },
        "row_budget": {
            "rows_written_today": 100,
            "enqueue_stop": 90000,
            "claim_stop": 97000,
            "optional_stop": 99000,
            "account_safe_stop": 90000,
            "enqueue_open": True,
            "claims_open": True,
        },
        "scheduler": {"utc_day": "2026-12-24", "next_maintenance_alarm_at": NOW + 60_000},
        "authority": {"packed_state_active": False},
        "catalog_rescue": {"complete": True},
        "dispatch_pauses": [],
        "unconfigured_accounts": [],
    }


def _action() -> dict[str, Any]:
    return {
        "kind": "request",
        "description": "Unblock the route after confirming the provider still serves it.",
        "safe_to_automate": False,
        "request": {
            "method": "POST",
            "path": "/v2/routes:unblock",
            "body": {"route_id": "route-blocked", "confirm": "unblock-route-blocked"},
        },
        "preconditions": ["The Worker must have the unblock endpoint deployed."],
        "verify": "Re-run the health report and confirm the route is healthy or in backoff.",
    }


def test_validate_report_refuses_plain_stats_from_an_old_worker():
    plain_stats = {"ok": True, "tasks": {}, "routes": {"total": 0, "routes": []}}
    with pytest.raises(RuntimeError, match="not return a health report|health report"):
        health.validate_report(plain_stats)
    with pytest.raises(RuntimeError, match="health_version|not return a health report"):
        health.validate_report({**_report(), "health_version": 2})


def test_build_report_renders_findings_actions_routes_queue_and_diagnostics():
    finding = {
        "code": "route_cooldown_route_gone",
        "severity": "error",
        "summary": "Route route-blocked is blocked on HTTP 410.",
        "evidence": {"route_id": "route-blocked", "last_provider_status": 410},
        "actions": [_action()],
        "shared_actions_with": ["claims_empty_with_queue"],
    }
    report, actionable = health.build_report(_report(findings=[finding]))
    assert actionable is True
    assert report.startswith("# LLM dispatch Worker health: CRITICAL")
    assert "[ERROR] `route_cooldown_route_gone`" in report
    assert "POST /v2/routes:unblock" in report
    assert "unblock-route-blocked" in report
    assert "safe to automate: no" in report
    assert "The Worker must have the unblock endpoint deployed." in report
    assert "Re-run the health report" in report
    # Route categories and their concrete route tables.
    assert "| healthy | 1 |" in report
    assert "| backoff | 1 |" in report
    assert "`route-ok`" in report and "10/500" in report
    assert "`route-blocked`" in report and "`route_gone`" in report
    assert "`route-capped`" in report and "`rpd_exhausted`" in report
    assert "`route-probe`" in report and "1/timeout" in report
    assert "`old-route`" in report
    # Stuck queue, claim diagnostics, decision batches, leases and failures.
    assert "Queued jobs: 12" in report
    assert "`chapter-agenda`" in report
    assert "| `chapter-agenda` | batch |" in report
    assert "`model/ok` x9 (healthy route: `route-ok`)" in report
    assert "`model/capped` x2 (NO healthy route)" in report
    assert "unknown model x1" in report
    assert "unroutable x2" in report
    assert "Duplicate actions collapsed; see findings: `claims_empty_with_queue`." in report
    assert "Last empty-claim diagnostics" in report
    assert "route_capacity" in report
    assert "`judge:anchor`" in report
    assert "expired 1" in report
    assert "`route_gone`" in report and "410" in report
    assert "In-flight" not in report  # snake_case field names stay out of prose
    assert '"rows_written_today": 100' in report


def test_build_report_with_no_findings_is_not_actionable():
    report, actionable = health.build_report(_report())
    assert actionable is False
    assert "# LLM dispatch Worker health: HEALTHY" in report
    assert "No health findings. No action needed." in report
    assert "## Route categories" in report


def test_info_findings_only_do_not_make_the_workflow_open_an_issue():
    info = {
        "code": "routes_degraded",
        "severity": "info",
        "summary": "One route is in backoff.",
        "evidence": {},
        "actions": [{"kind": "wait", "description": "Wait for recovery.", "wait_until": NOW}],
    }
    report, actionable = health.build_report(_report(findings=[info]))
    assert actionable is False
    assert "[INFO] `routes_degraded`" in report
    assert "wait until:" in report


def test_main_stats_json_writes_artifacts_without_network(tmp_path, monkeypatch):
    def fail_network(*_args, **_kwargs):
        raise AssertionError("network must not be called with --stats-json")

    monkeypatch.setattr(health.requests, "get", fail_network)
    data = _report(
        findings=[
            {
                "code": "row_budget_exhausted",
                "severity": "warning",
                "summary": "Daily rows reached the stop.",
                "evidence": {"rows_written_today": 100},
                "actions": [],
            }
        ]
    )
    source = tmp_path / "health.json"
    source.write_text(json.dumps(data), encoding="utf-8")
    out = tmp_path / "out"
    assert health.main(["--stats-json", str(source), "--out", str(out)]) == 0
    assert (out / "has_findings").read_text(encoding="utf-8") == "true"
    saved = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert saved["health_version"] == 1
    assert "row_budget_exhausted" in (out / "report.md").read_text(encoding="utf-8")


def test_fetch_health_requests_the_health_mode_with_bearer_auth(monkeypatch):
    captured: dict[str, Any] = {}
    validated: list[str] = []

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return _report()

    def fake_get(url, *, params, headers, timeout, allow_redirects):
        captured.update(
            url=url,
            params=params,
            headers=headers,
            timeout=timeout,
            allow_redirects=allow_redirects,
        )
        return Response()

    monkeypatch.setattr(health.requests, "get", fake_get)
    monkeypatch.setattr(health, "validate_source_url", validated.append)
    data = health.fetch_health("https://worker.example/", "token", limit=50)
    assert data["health_version"] == 1
    assert validated == ["https://worker.example/v2/stats"]
    assert captured["url"] == "https://worker.example/v2/stats"
    assert captured["params"] == {"health": "1", "limit": "50"}
    assert captured["headers"] == {"Authorization": "Bearer token"}
    assert captured["allow_redirects"] is False


def test_fetch_health_refuses_redirects(monkeypatch):
    class Redirect:
        status_code = 302

    monkeypatch.setattr(health.requests, "get", lambda *_args, **_kwargs: Redirect())
    monkeypatch.setattr(health, "validate_source_url", lambda _url: None)
    with pytest.raises(RuntimeError, match="redirect"):
        health.fetch_health("https://worker.example/", "token")
