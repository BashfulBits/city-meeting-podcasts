"""Primary and secondary accounts on one endpoint are judged as one route for token limits."""

from dataclasses import asdict, replace

from citypods.provider_catalog.apply import (
    DECISION_BLOCK_END,
    DECISION_BLOCK_START,
    Decision,
    parse_decisions,
    plan_apply,
)
from citypods.provider_catalog.evidence import candidate_digest
from citypods.provider_catalog.readiness import READY, candidate_readiness
from citypods.provider_catalog.reconcile import Report, _merge_into_last_full
from citypods.provider_catalog.siblings import share_sibling_limits, sibling_keys
from scripts.provider_catalog_commands import reconcile_providers
from tests.test_provider_catalog_apply import CANDIDATE, DISCOVERY, PROOF, config

OUTPUT_AXIS = {
    "axis": "output",
    "admitted": 900,
    "count_basis": "generated_output",
    "control": "o",
}
MEASURED = {**DISCOVERY, "axes": [*DISCOVERY["axes"], OUTPUT_AXIS]}


def _config(routes=()):
    base = config(routes)
    account = {"api_base": "https://same.example/v1", "accounts": [{"id": "primary"}]}
    return replace(base, limits={**base.limits, "providers": {"host": account, "host_2": account}})


def _candidate(provider, discovery):
    proof = replace(PROOF, provider=provider)
    return replace(
        CANDIDATE,
        provider=provider,
        discovery=discovery,
        evidence=proof.to_dict(),
        evidence_digest=candidate_digest(proof, CANDIDATE.lanes),
    )


def _tick_and_apply(report, applied_config, *providers):
    """Tick `add` in an issue body and plan it, as `/apply` does."""
    ticks = "\n".join(f"- [x] `{p}/creator/new`: add" for p in providers)
    body = f"{DECISION_BLOCK_START}\n{ticks}\n{DECISION_BLOCK_END}"
    return plan_apply(report, parse_decisions(body, report), applied_config)


def test_an_unmeasured_secondary_takes_the_primarys_measured_limits():
    applied_config = _config()
    report = Report(candidates=[_candidate("host", MEASURED), _candidate("host_2", None)])
    share_sibling_limits(report, applied_config.limits)

    assert candidate_readiness(report.candidates[1]).state == READY
    result = _tick_and_apply(report, applied_config, "host", "host_2")

    assert not result.deferred and not result.rejected
    routes = [dict(r) for r in result.routes]
    assert [r["provider"] for r in routes] == ["host", "host_2"]
    for field in ("input_context_limit", "hard_input_ceiling", "output_context_limit"):
        assert routes[0][field] == routes[1][field]
    assert routes[1]["output_context_limit"] == 900


def test_a_secondary_takes_the_limits_of_a_configured_primary_route():
    route = {
        "route_id": "host_new",
        "model": "creator/new",
        "provider": "host",
        "upstream_model": "creator/new",
        "input_context_limit": 50000,
        "hard_input_ceiling": 40000,
        "output_context_limit": 2000,
    }
    applied_config = _config([route])
    report = Report(candidates=[_candidate("host_2", None)])
    share_sibling_limits(report, applied_config.limits)

    result = _tick_and_apply(report, applied_config, "host_2")

    added = dict(result.routes[0])
    assert added["hard_input_ceiling"] == 40000
    assert added["input_context_limit"] == 50000
    assert added["output_context_limit"] == 2000
    assert "shared from host_new" in result.route_notes[0][1][0]


def test_shared_limits_survive_the_issue_state_round_trip():
    report = Report(candidates=[_candidate("host", MEASURED), _candidate("host_2", None)])
    share_sibling_limits(report, _config().limits)

    restored = Report()
    _merge_into_last_full(restored, {"candidates": [asdict(c) for c in report.candidates]}, set())

    assert restored.candidates[1].shared_limits == report.candidates[1].shared_limits


def test_ticking_one_account_loads_its_siblings_evidence():
    candidates = [_candidate("host", None), _candidate("host_2", None)]

    keys = sibling_keys(candidates, _config().limits, {"host_2/creator/new"})

    assert keys == {"host/creator/new", "host_2/creator/new"}


def test_ticking_only_the_secondary_also_loads_the_primarys_provider():
    candidates = [_candidate("host", None), _candidate("host_2", None)]
    selected = sibling_keys(candidates, _config().limits, {"host_2/creator/new"})
    decisions = (Decision("host_2", "creator/new", "add"),)

    assert reconcile_providers(decisions, selected, set()) == {"host", "host_2"}


def test_accounts_with_different_chat_paths_are_not_siblings():
    limits = _config().limits
    other = {**limits["providers"]["host_2"], "chat_path": "/v2/chat"}
    limits = {**limits, "providers": {**limits["providers"], "host_2": other}}
    candidates = [_candidate("host", None), _candidate("host_2", None)]

    assert sibling_keys(candidates, limits, {"host_2/creator/new"}) == {"host_2/creator/new"}


def test_a_sibling_output_limit_that_disappears_defers_instead_of_shrinking():
    applied_config = _config()
    smaller = {**DISCOVERY, "axes": [*DISCOVERY["axes"], {**OUTPUT_AXIS, "admitted": 400}]}
    report = Report(candidates=[_candidate("host", smaller), _candidate("host_2", MEASURED)])
    share_sibling_limits(report, applied_config.limits)
    body = f"{DECISION_BLOCK_START}\n- [x] `host/creator/new`: add\n{DECISION_BLOCK_END}"
    decisions = parse_decisions(body, report)

    result = plan_apply(
        replace(report, candidates=report.candidates[:1]), decisions, applied_config
    )

    assert not result.routes
    assert "output limit you ticked" in result.deferred[0]
