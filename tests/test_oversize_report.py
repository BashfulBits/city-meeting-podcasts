"""Oversize rows file one warning tracker per failure type, once."""

import json
from types import SimpleNamespace

from citypods.compute.base import InferenceJob
from citypods.compute.llm import _report_unadmissible_block, _static_input_cap
from citypods.compute.llm_policy import ROUTE_CANDIDATES, LLMRequestPolicy
from citypods.compute.oversize_report import record_oversize
from scripts.oversize_issue import group_events, issue_body, issue_title, load_events, report


class FakeGh:
    def __init__(self, existing=()):
        self.existing, self.calls = list(existing), []

    def __call__(self, args):
        self.calls.append(list(args))
        return json.dumps(self.existing) if args[1] == "list" else ""


def test_repeated_requests_file_one_tracker_with_stats(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    record_oversize(
        lane="chapter-locator",
        reason="over_input_cap",
        uid="@u1",
        input_tokens=9,
        limit=5,
        output_budget=7,
        static_fit=False,
    )
    record_oversize(
        lane="chapter-locator",
        reason="over_input_cap",
        uid="@u2",
        input_tokens=11,
        limit=5,
        output_budget=7,
        static_fit=False,
    )
    events = load_events([*path.read_text().splitlines(), "not json"])
    gh = FakeGh()
    report(events, "https://run", gh)
    assert [call[1] for call in gh.calls] == ["list", "list", "create"]
    title, body = gh.calls[2][3], gh.calls[2][5]
    assert "tracker" in title and "@u1" not in body and "@u2" not in body
    assert "| Events in this report | 2 |" in body
    assert "| Unique UIDs | 2 |" in body
    assert "| Limit |" in body


def test_distinct_failure_types_file_distinct_trackers():
    lines = [
        json.dumps({"lane": "a", "reason": "x", "uid": "u1"}),
        json.dumps({"lane": "a", "reason": "y", "uid": "u1"}),
        json.dumps({"lane": "b", "reason": "x", "uid": "u1"}),
    ]
    gh = FakeGh()
    report(load_events(lines), "https://run", gh)
    assert sum(call[1] == "create" for call in gh.calls) == 3


def test_an_already_filed_tracker_is_not_filed_again():
    events = load_events([json.dumps({"lane": "judge", "uid": "u", "reason": "r"})])
    gh = FakeGh([{"number": 1}])
    report(events, "https://run", gh)
    assert [call[1] for call in gh.calls] == ["list"]


def test_closed_tracker_is_never_reopened_followup_filed():
    events = load_events([json.dumps({"lane": "judge", "uid": "u", "reason": "r"})])
    calls: list[list[str]] = []

    class StatefulGh:
        def __call__(self, args):
            calls.append(list(args))
            if args[1] != "list":
                return ""
            state = args[args.index("--state") + 1]
            return json.dumps([] if state == "open" else [{"number": 7}])

    report(events, "https://run", StatefulGh())
    kinds = [call[1] for call in calls]
    assert kinds == ["list", "list", "create"]
    title = calls[2][calls[2].index("--title") + 1]
    assert "follow-up" in title
    assert "reopen" not in " ".join(call[1] for call in calls)


def test_a_flood_of_groups_is_capped(capsys):
    lines = [json.dumps({"lane": f"l{i}", "uid": "u", "reason": "r"}) for i in range(25)]
    gh = FakeGh()
    report(load_events(lines), "https://run", gh)
    assert sum(call[1] == "create" for call in gh.calls) == 10
    assert "more than 10 oversize groups" in capsys.readouterr().out


def test_static_cap_is_output_aware():
    route = SimpleNamespace(
        output_context_limit=100,
        input_context_limit=1000,
        input_token_ratio=1.0,
        hard_input_ceiling=None,
        provider="example",
        quota=SimpleNamespace(tpm=0),
    )
    assert _static_input_cap(route, 100) == 900
    assert _static_input_cap(route, 101) is None


def test_static_caps_enforce_burst_and_uncounted_tpm():
    from citypods.compute.llm import _static_input_cap_counted

    route = SimpleNamespace(
        output_context_limit=5000,
        input_context_limit=100_000,
        input_token_ratio=1.0,
        hard_input_ceiling=16_000,
        burst_tokens=16_000,
        provider="gemini",
        quota=SimpleNamespace(tpm=14_400),
    )
    # Uncounted static cap is bounded by min(tpm, burst - output_budget).
    assert _static_input_cap(route, 2_000) == 14_000
    assert _static_input_cap(route, 1_000) == 14_400
    assert _static_input_cap(route, 16_000) is None
    # Counted cap can use burst_tokens above tpm, but still reserves output_budget inside burst.
    assert _static_input_cap_counted(route, 14_000, 2_000) is True
    assert _static_input_cap_counted(route, 14_001, 2_000) is False


def test_reporter_prefers_recovery_context_estimate(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    job = InferenceJob(task="judge", recipe_hash="r-context", inputs={})
    _report_unadmissible_block(
        job,
        {"terminal_reason": "unadmissible"},
        {"input_estimate": 5, "output_budget": 7, "models": ["no-such-model"]},
    )
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["input_tokens"] == 5 and event["output_budget"] == 7


def test_reporter_enforces_route_pins(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    [model] = [next(iter(ROUTE_CANDIDATES))]
    policy = LLMRequestPolicy(allowed_models=(model,), allowed_route_ids=("no-such-route",))
    job = InferenceJob(
        task="judge",
        recipe_hash="r-pinned",
        inputs={"messages": [{"role": "user", "content": "x" * 40}], "llm_policy": policy},
    )
    _report_unadmissible_block(job, {"terminal_reason": "unadmissible"})
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["fitting_routes"] == [] and event["static_fit"] is False


def test_a_worker_refused_recipe_is_reported_with_its_uid_and_limits(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    job = InferenceJob(
        task="agenda-chapter-locate",
        recipe_hash="r1",
        inputs={
            "messages": [{"role": "user", "content": "x" * 4000}],
            "_llm_work": SimpleNamespace(identity="uid-1"),
        },
    )
    _report_unadmissible_block(job, {"terminal_reason": "something_else"})
    assert not path.exists()
    _report_unadmissible_block(job, {"terminal_reason": "unadmissible"})
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["uid"] == "uid-1" and event["reason"] == "refused_by_worker"
    assert event["input_tokens"] >= 1000
    assert event["output_budget"] == 1024
    assert event["fitting_routes"] == [] and event["static_fit"] is False


def test_tracker_body_states_live_admission_caveat():
    [group] = group_events(
        load_events([json.dumps({"lane": "r6-moments", "reason": "refused_by_worker"})])
    ).values()
    body = issue_body(group, "https://run")
    assert "live" in body and "Suggested action" in body
    assert issue_title(group).endswith(f"tracker [{group['digest']}]")


def test_the_warning_cannot_carry_a_second_workflow_command(capsys, monkeypatch):
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.delenv("CITYPODS_OVERSIZE_REPORT", raising=False)
    record_oversize(lane="l", reason="r", uid="u\n::error::boom")
    assert capsys.readouterr().out.count("\n") == 1


def test_recovery_context_is_tokenizer_first_with_ratio_fallback():
    from citypods.compute.llm_deferred import structural_recovery_context
    from citypods.compute.llm_policy import LLMRequestPolicy

    policy = LLMRequestPolicy(
        allowed_models=("zai/glm-5.3-flash",),
        backup_models=(),
        purpose="r6-moments",
    )
    counted = structural_recovery_context(
        policy,
        input_estimate=10**9,
        output_budget=1024,
        input_identity="abc",
        counted_inputs={"zai/glm-5.3-flash": 1024},
    )
    assert counted["input_basis"] == "counted"
    assert counted["counted_inputs"] == {"zai/glm-5.3-flash": 1024}
    assert counted["route_generations"]
    estimated = structural_recovery_context(
        policy,
        input_estimate=10**9,
        output_budget=1024,
        input_identity="abc",
    )
    assert estimated["input_basis"] == "estimated"
    assert estimated["route_generations"] == {}


def test_reporter_reuses_recovery_context_counts(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    [model] = [next(iter(ROUTE_CANDIDATES))]
    job = InferenceJob(task="judge", recipe_hash="r-counted", inputs={})
    _report_unadmissible_block(
        job,
        {"terminal_reason": "unadmissible"},
        {
            "input_estimate": 10**9,
            "output_budget": 7,
            "models": [model],
            "counted_inputs": {model: 10},
        },
    )
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["counted_input_tokens"] == {model: 10}
    assert event["input_tokens_basis"] == "counted"


def test_reporter_counts_the_complete_dispatch_payload(tmp_path, monkeypatch):
    from citypods.compute import llm as llm_mod

    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    [model] = [next(iter(ROUTE_CANDIDATES))]
    seen = {}

    def fake_counts(models, messages, structured_output=None, tools=None, **kwargs):
        seen["structured_output"] = structured_output
        seen["tools"] = tools
        return {}

    monkeypatch.setattr(llm_mod, "counts_by_model", fake_counts)
    job = InferenceJob(
        task="judge",
        recipe_hash="r-payload",
        inputs={
            "messages": [{"role": "user", "content": "x" * 40}],
            "structured_output": {"name": "m", "schema": {"type": "object"}},
            "tools": [{"type": "function"}],
            "llm_policy": LLMRequestPolicy(allowed_models=(model,)),
        },
    )
    _report_unadmissible_block(job, {"terminal_reason": "unadmissible"})
    assert seen["structured_output"] == {"name": "m", "schema": {"type": "object"}}
    assert seen["tools"] == [{"type": "function"}]
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["input_tokens_basis"] == "estimated"


def test_reporter_resolves_a_contract_name_when_counting(monkeypatch):
    from citypods import moments
    from citypods.compute import llm as llm_mod

    moments.ensure_moment_contract()
    seen = {}

    def fake_counts(models, messages, structured_output=None, tools=None, **kwargs):
        seen["structured_output"] = structured_output
        return {}

    monkeypatch.setattr(llm_mod, "counts_by_model", fake_counts)
    llm_mod._counted_inputs_by_model(
        [{"role": "user", "content": "x"}],
        ["zai/glm-5.3-flash"],
        structured_output="moment-extraction",
    )
    assert seen["structured_output"]["name"] == "Response"
    assert "summary_points" in seen["structured_output"]["schema"]["properties"]
