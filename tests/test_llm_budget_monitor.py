"""The token-budget monitor turns Worker failure counts into actionable, lane-named findings."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import llm_budget_monitor as mon  # noqa: E402

LANES = {
    "r6-moments": SimpleNamespace(models=("zai/glm-5.3-flash",), backup_models=()),
    "tournament:tag": SimpleNamespace(models=("zai/glm-5.3-flash",), backup_models=()),
    "topic-tags:prelabeler": SimpleNamespace(models=("google/gemma-4-31b-it",), backup_models=()),
}
ROUTES = {
    "glm": {"model": "zai/glm-5.3-flash", "reasoning_controls": {"off": {"x": 1}, "low": {"y": 2}}},
    "gemma": {"model": "google/gemma-4-31b-it", "tpm": 14400},
}


def _row(route_id, failure_class, count):
    return {
        "utc_day": "2026-09-25",
        "route_id": route_id,
        "failure_class": failure_class,
        "count": count,
    }


def test_a_length_stop_at_the_route_limit_suggests_lowering_reasoning_for_that_lane():
    report, findings = mon.build_report([_row("glm", "output_budget_exhausted", 5)], ROUTES, LANES)
    [finding] = findings
    assert finding["lanes"] == ["r6-moments", "tournament:tag"]
    # r6-moments sends the route's limit: the model reasoned to it -> lower its reasoning there.
    assert 'reasoning["zai/glm-5.3-flash"]' in finding["suggestion"]
    assert "['low', 'off']" in finding["suggestion"]
    # tournament:tag sends a fixed budget -> raise it or opt into route_max.
    assert "tournament:tag send a fixed budget" in finding["suggestion"]
    assert "`output_budget_exhausted`" in report


def test_counts_below_threshold_and_unknown_classes_are_not_findings():
    rows = [
        _row("glm", "output_budget_exhausted", 2),
        _row("gemma", "own_tpm", 19),
        _row("gemma", "server_error", 500),
    ]
    report, findings = mon.build_report(rows, ROUTES, LANES)
    assert findings == [] and report.startswith("No token-budget")


def test_own_tpm_names_the_route_tpm_and_the_lanes():
    _report, [finding] = mon.build_report([_row("gemma", "own_tpm", 125)], ROUTES, LANES)
    assert finding["lanes"] == ["topic-tags:prelabeler"]
    assert "tpm 14400" in finding["suggestion"]


def test_jobs_failed_over_the_route_ceiling_name_the_ceiling_and_the_lanes():
    """The Worker's claim-time oversize failures name the route ceiling and the affected lanes."""
    routes = {"gemma": {**ROUTES["gemma"], "hard_input_ceiling": 14400}}
    report, [finding] = mon.build_report(
        [_row("gemma", "input_over_route_ceiling", 1)], routes, LANES
    )
    assert finding["lanes"] == ["topic-tags:prelabeler"]
    assert "`hard_input_ceiling` (14400)" in finding["suggestion"]
    assert "`input_over_route_ceiling`" in report


def test_unroutable_advice_does_not_assume_a_cause_or_sum_route_counters():
    routes = {"gemma": {**ROUTES["gemma"], "hard_input_ceiling": 1800}}
    report, [finding] = mon.build_report([_row("gemma", "job_unroutable", 1)], routes, LANES)
    assert finding["lanes"] == ["topic-tags:prelabeler"]
    advice = finding["suggestion"]
    assert "terminal reason" in advice
    assert "quota" in advice and "timeout" in advice and "size" in advice
    assert "multiple route counters" in advice
    assert "hard_input_ceiling" not in advice
    assert "`job_unroutable`" in report


def test_route_max_lanes_match_the_job_builders_that_set_the_flag():
    # The monitor's advice depends on which lanes send the route's limit; keep it in step with code.
    flagged = {
        "chapter-agenda": ROOT / "citypods/chapter_jobs.py",
        "chapter-locator": ROOT / "citypods/chapter_jobs.py",
        "chapter-titles": ROOT / "citypods/provider_chapter_titles.py",
        "r6-moments": ROOT / "citypods/stages.py",
        "topic-tags:tagger": ROOT / "citypods/tags.py",
    }
    for path in set(flagged.values()):
        assert '"max_tokens_mode": "route_max"' in path.read_text(), path
    assert set(flagged) == mon.ROUTE_MAX_LANES


def _usage(**over):
    row = {
        "purpose": "chapter-agenda",
        "route_id": "nemotron",
        "calls": 40,
        "reserved_output_mean": 16384,
        "output_tokens_p90": 12000,
        "over_reservation_calls": 0,
        "slow_calls": 0,
        "max_duration_ms": 90_000,
    }
    return {**row, **over}


def test_usage_flags_reservations_that_are_too_small_or_too_large_and_slow_calls():
    kinds = lambda rows: sorted(f["kind"] for f in mon.usage_findings(rows))  # noqa: E731
    assert kinds([_usage()]) == []  # a healthy reservation
    assert kinds([_usage(over_reservation_calls=10)]) == ["reservation_too_small"]
    assert kinds([_usage(output_tokens_p90=2000)]) == ["reservation_too_large"]
    assert kinds([_usage(slow_calls=3, max_duration_ms=700_000)]) == ["slow_calls"]
    assert kinds([_usage(calls=5, output_tokens_p90=10)]) == []  # too few calls to judge


def test_usage_findings_appear_in_the_report_even_without_failures():
    report, findings = mon.build_report([], ROUTES, LANES, [_usage(output_tokens_p90=2000)])
    assert [f["kind"] for f in findings] == ["reservation_too_large"]
    assert "reservation_too_large" in report and "Reservations and latency" in report


def test_reservation_advice_checks_token_quota_and_route_eligibility_before_changes():
    [over] = mon.usage_findings([_usage(over_reservation_calls=10)])
    [under] = mon.usage_findings([_usage(output_tokens_p90=2000)])
    assert "output-counting token quota" in over["suggestion"]
    assert "route eligibility" in over["suggestion"]
    assert "output-counting token quota" in under["suggestion"]
    assert "route_max" in under["suggestion"]


def test_a_deadline_abort_is_a_failure_and_names_the_route_timeout():
    """GH#2975: a call aborted at the 720 s deadline must not look like a missing signal."""
    routes = {"glm": {**ROUTES["glm"], "response_timeout_seconds": 720}}
    report, [finding] = mon.build_report(
        [_row("glm", "provider_response_timeout", 8)], routes, LANES
    )
    assert finding["failure_class"] == "provider_response_timeout"
    assert finding["lanes"] == ["r6-moments", "tournament:tag"]
    assert "`response_timeout_seconds` 720" in finding["suggestion"]
    assert "requeued" in finding["suggestion"]
    # The class is fetched from the Worker: a filter without it never sees these rows.
    assert "provider_response_timeout" in mon.THRESHOLDS
    assert "provider_response_timeout" in report


def test_one_deadline_abort_is_enough_to_report():
    # Each abort held a route slot for the whole deadline, so a single one is worth naming.
    _report, [finding] = mon.build_report(
        [_row("glm", "provider_response_timeout", 1)], ROUTES, LANES
    )
    assert finding["count"] == 1


def test_slow_calls_report_how_many_returned_no_usage():
    # 8 of 644 calls took >= 600 s and returned no usage: the aborts at the 720 s deadline.
    [slow] = mon.usage_findings(
        [
            _usage(
                calls=644,
                measured_calls=636,
                slow_calls=8,
                max_duration_ms=720_000,
            )
        ]
    )
    assert slow["kind"] == "slow_calls"
    assert "8 of 644 calls returned no usage" in slow["detail"]
    assert "provider_response_timeout" in slow["suggestion"]


def test_a_slow_call_that_returned_usage_is_not_called_an_abort():
    [slow] = mon.usage_findings([_usage(calls=40, slow_calls=4, max_duration_ms=700_000)])
    assert "0 of 40 calls returned no usage" in slow["detail"]
    assert "provider_response_timeout" not in slow["suggestion"]


def test_a_route_without_a_token_quota_cannot_act_on_its_reservation():
    # judge:sibling's Nemotron legs are request-rate-only (GH#2926): the reservation is never
    # charged to a token bucket, so neither a large nor a small one changes anything.
    routes = {"nemotron": {"model": "nvidia/nemotron-3.5-super-vl-120b-a12b", "tpm": None}}
    assert mon.usage_findings([_usage(over_reservation_calls=10)], routes) == []
    assert mon.usage_findings([_usage(output_tokens_p90=2000)], routes) == []
    # Latency still has a real per-call cause, so it is reported on the same route.
    [slow] = mon.usage_findings([_usage(slow_calls=3, max_duration_ms=700_000)], routes)
    assert slow["kind"] == "slow_calls"


def test_a_token_quota_of_either_kind_keeps_reservation_findings():
    for route in ({"tpm": 14_400}, {"tpd": 5_000}):
        findings = mon.usage_findings([_usage(over_reservation_calls=10)], {"nemotron": route})
        assert [f["kind"] for f in findings] == ["reservation_too_small"], route


def test_build_report_passes_the_catalog_into_usage_findings():
    routes = {"nemotron": {"model": "zai/glm-5.3-flash", "tpm": None, "tpd": None}}
    report, findings = mon.build_report([], routes, LANES, [_usage(over_reservation_calls=10)])
    assert findings == [] and report.startswith("No token-budget")


def test_unmeasured_calls_do_not_make_a_lane_look_over_reserved():
    # 30 calls, but only 5 returned usage: too few measurements to judge the reservation.
    row = _usage(calls=30, measured_calls=5, output_tokens_p90=10)
    assert mon.usage_findings([row]) == []


def test_learned_output_caps_are_reported_with_configured_and_effective_caps():
    inventory = [
        {
            "route_id": "glm",
            "output_cap_configured": 65536,
            "output_cap_learned": 55705,
            "output_cap_effective": 55705,
            "output_cap_evidence_count": 3,
        },
        {
            "route_id": "gemma",
            "output_cap_configured": 4096,
            "output_cap_learned": 0,
            "output_cap_effective": 4096,
        },
    ]
    report, findings = mon.build_report([], ROUTES, LANES, [], inventory)
    [finding] = findings
    assert finding["kind"] == "output_cap_learned"
    assert finding["route_id"] == "glm"
    assert finding["model"] == "zai/glm-5.3-flash"
    assert (finding["configured_cap"], finding["effective_cap"]) == (65536, 55705)
    assert finding["counted_timeouts"] == 3
    assert "Learned output caps" in report
    assert "| `glm` | zai/glm-5.3-flash | 65536 | 55705 | 3 |" in report
    assert "gemma" not in report


def test_the_stats_request_names_only_the_classes_the_report_acts_on(monkeypatch):
    seen = {}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {}

    def fake_get(url, params, headers, timeout):
        seen.update(params)
        return _Response()

    monkeypatch.setattr(mon.requests, "get", fake_get)
    mon.fetch_stats("https://dispatch.example.com", "token")
    assert seen["failure_class"].split(",") == sorted(mon.THRESHOLDS)


def test_a_slow_call_names_the_orcarouter_glm_leg_ceiling_of_780_s():
    # The slow reasoning legs pin 780 s, so a hardcoded 720 s would understate the slot held.
    routes = json.loads(mon.WORKER_CATALOG.read_text())["routes_by_id"]
    route_id = "orcarouter_zai_glm_5_3_flash_free"
    assert routes[route_id]["response_timeout_seconds"] == 780
    [slow] = mon.usage_findings([_usage(route_id=route_id, slow_calls=4)], routes)
    assert slow["kind"] == "slow_calls"
    assert "route ceiling 780 s" in slow["detail"]
    assert "720" not in slow["detail"]


def test_a_slow_call_on_a_route_without_a_declared_deadline_claims_no_ceiling():
    # No catalog row (or a route with no response_timeout_seconds): print no ceiling at all.
    [slow] = mon.usage_findings([_usage(slow_calls=3, max_duration_ms=700_000)])
    assert "ceiling" not in slow["detail"]
    assert "0 of 40 calls returned no usage" in slow["detail"]


def test_the_stats_filter_refuses_more_classes_than_the_worker_accepts(monkeypatch):
    # The Worker slices the class list and drops the rest silently, so a class past its cap would
    # never be reported: fail loudly instead of under-reporting.
    monkeypatch.setattr(mon, "THRESHOLDS", {f"class_{i}": 1 for i in range(11)})
    with pytest.raises(RuntimeError, match="failure_class"):
        mon.fetch_stats("https://dispatch.example.com", "token")


def test_the_acted_on_classes_fit_the_workers_filtered_stats_window():
    """One filtered request shares a single row window: no class may crowd another out."""
    coordinator = (ROOT / "workers/llm-dispatch-v2/src/coordinator.js").read_text()
    index = (ROOT / "workers/llm-dispatch-v2/src/index.js").read_text()
    assert "FILTERED_FAILURE_LIMIT = 1000" in coordinator
    assert ".slice(0, 10)" in index
    assert mon.STATS_CLASS_FILTER_LIMIT == 10 and mon.STATS_FILTERED_ROW_LIMIT == 1000
    routes = json.loads(mon.WORKER_CATALOG.read_text())["routes_by_id"]
    # One row per (day, route, class): all of them must fit the filtered window at once, or the
    # lowest-count classes start falling off it as the catalog grows.
    assert len(mon.THRESHOLDS) <= mon.STATS_CLASS_FILTER_LIMIT
    assert len(mon.THRESHOLDS) * len(routes) <= mon.STATS_FILTERED_ROW_LIMIT


def test_content_policy_refusals_are_reported_with_route_specific_advice():
    report, [finding] = mon.build_report(
        [_row("gemma", "content_policy_violation", 1)], ROUTES, LANES
    )
    assert "`content_policy_violation`" in report
    assert "another permitted route" in finding["suggestion"]
    assert "terminal reason" in finding["suggestion"]
