from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm_policy import LLMRequestPolicy
from citypods.remedy_evaluation import RemedyConfig
from citypods.remedy_p3_observations import P3Observation
from citypods.remedy_p3_runner import (
    P3_MODELS,
    P3_ROUTES,
    P3DailyRunner,
    _chat_job,
    _jev_answer_for_finding,
    _jev_decision_values,
    _jev_job,
    _response_from_result,
    build_runtime_report,
    p3_enabled,
)


def _evidence() -> dict:
    return {
        "source_key": "test-city",
        "city": {"slug": "test-city", "name": "Test City"},
        "existing_feeds": [
            {
                "slug": "test-city-council",
                "podcast_title": "Test City Council",
                "remedy_policy": {},
            }
        ],
        "historical_archive": {},
        "unexpected_findings": [
            {
                "unexpected_body": "Planning Board",
                "count": 3,
                "date_range": {"earliest": "2026-01-01", "latest": "2026-03-01"},
                "month_counts": {"2026-01": 1, "2026-02": 1, "2026-03": 1},
                "episode_samples": [
                    {"episode_id": "e0", "published": "2026-01-01", "title": "Planning"}
                ],
                "existing_one_off_labels": [],
            }
        ],
    }


def _vote(role: str):
    from citypods.audit_remedy import BodyDecision, P3Vote

    return P3Vote(
        route_id=P3_ROUTES[role],
        upstream_model=f"upstream/{role}",
        reasoning_level=None,
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        response_hash="c" * 64,
        decision=BodyDecision(
            finding_id="finding-1",
            action="union",
            target_feeds=["test-city-council"],
            rationale="Recurring meetings fit the configured city council feed.",
        ),
    )


def test_current_production_requires_reviewed_manual_authorization():
    config = RemedyConfig.model_validate(yaml.safe_load(Path("config/remedy.yml").read_text()))
    assert config.mode == "manual"
    assert config.publication_mode == "live"
    assert not config.qualified_alias_types
    assert not p3_enabled(config)  # No trust root means no activation.
    assert p3_enabled(config, repo_root=Path.cwd())


def test_daily_policy_hold_writes_report_without_storage_or_worker_access(monkeypatch, tmp_path):
    from scripts import remedy_p3_daily

    root = tmp_path / "repo"
    (root / "config").mkdir(parents=True)
    (root / "config" / "remedy.yml").write_text(
        yaml.safe_dump(yaml.safe_load(Path("config/remedy.yml").read_text()))
    )
    output = tmp_path / "reports" / "daily.json"
    monkeypatch.setattr(remedy_p3_daily, "load_site_config", lambda _path: {})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a policy hold must not create storage or contact the Worker")

    monkeypatch.setattr(remedy_p3_daily, "make_storage", forbidden)
    monkeypatch.setattr(remedy_p3_daily, "make_default_backend", forbidden)
    result = remedy_p3_daily.run_daily(repo_root=root, output=output)

    assert result["status"] == "policy_hold"
    assert json.loads(output.read_text()) == result
    with pytest.raises(FileExistsError):
        remedy_p3_daily.run_daily(repo_root=root, output=output)


@pytest.mark.parametrize("role", ["sol", "glm_flash", "deepseek"])
def test_chat_jobs_name_a_model_and_pin_no_route(role):
    job = _chat_job(
        role=role,
        finding_id="finding-1",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=_evidence(),
    )
    policy = job.inputs["llm_policy"]

    assert isinstance(policy, LLMRequestPolicy)
    assert policy.allowed_models == (P3_MODELS[role],)
    # Any free route of the model's pool may serve it (maintainer decision 2026-10-31).
    assert policy.allowed_route_ids is None
    assert policy.allow_paid is False
    assert policy.queue_only is True
    assert job.inputs["num_retries"] == 0
    # The evaluated output cap, so a long reasoning answer is not cut off mid-JSON.
    assert job.inputs["max_tokens"] == 16_384


def test_jev_job_uses_review49_adapter_and_names_its_model():
    job, packet, item = _jev_job(
        finding_id="finding-1",
        initial_votes=(_vote("sol"), _vote("glm_flash")),
        evidence=_evidence(),
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        extra_context={"feed_taxonomy": ["test-city-council"]},
    )
    policy = job.inputs["llm_policy"]

    assert item.qid == "finding-1:assignment-choice:T0"
    assert packet.purpose == "remedy:p3"
    assert job.inputs["systemone"]["questions"][item.qid]["type"] == "choice"
    assert set(job.inputs["systemone"]["questions"][item.qid]["criteria"]) == {
        "A",
        "B",
        "C",
        "D",
    }
    assert policy.allowed_models == (P3_MODELS["jev"],)
    assert policy.allowed_route_ids is None
    assert policy.allow_paid is False
    assert policy.queue_only is True


def test_the_adjudicator_slot_runs_on_the_gemini_decision_backend():
    """Pin the adjudicator to DecisionBackend, not the retired JEV adapter.

    The policy assertions elsewhere cannot tell the two apart: they only name the model. A revert
    to `JevBackend` would size packets to JEV's 58,000-token ceiling, reserve its 1,024 output
    tokens and pin the paused `beatapi_jev_1_13_free` route -- every one of which strands the job
    in the Worker again. Pin the backend itself.
    """
    from citypods.audit_remedy import P3_ROLE_PLANS
    from citypods.judging.backends import (
        DECISION_HARD_INPUT_CEILING,
        DECISION_MODEL,
        DECISION_ROUTE_ID,
        JEV_HARD_INPUT_CEILING,
        DecisionBackend,
        JevBackend,
        anchor_backend_class,
    )

    assert P3_MODELS["jev"] == DECISION_MODEL == "gemini/gemini-decision-1"
    assert P3_ROUTES["jev"] == DECISION_ROUTE_ID == DecisionBackend.route_id
    assert anchor_backend_class(P3_MODELS["jev"]) is DecisionBackend
    for plan in ("legacy-sol-v1", "flash-deepseek-v2"):
        assert P3_ROLE_PLANS[plan].models["jev"] == DECISION_MODEL
        assert P3_ROLE_PLANS[plan].reference_routes["jev"] == DECISION_ROUTE_ID

    job, _packet, _item = _jev_job(
        finding_id="finding-1",
        initial_votes=(_vote("sol"), _vote("glm_flash")),
        evidence=_evidence(),
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        extra_context={},
    )
    # The build reserves DecisionBackend's single output token, not JEV's 1,024.
    assert job.inputs["max_tokens"] == DecisionBackend.output_reservation
    assert job.inputs["max_tokens"] != JevBackend.output_reservation
    # ...and sizes the packet for the decision route's TPM-bound ceiling, not JEV's.
    assert DecisionBackend.hard_input_ceiling == DECISION_HARD_INPUT_CEILING
    assert JevBackend.hard_input_ceiling == JEV_HARD_INPUT_CEILING
    assert DecisionBackend(1.0).max_total_tokens < JevBackend(1.0).max_total_tokens


def _chat_result(**updates):
    values = dict(
        task="judge",
        recipe_hash="d" * 64,
        model=P3_MODELS["sol"],
        route_id=P3_ROUTES["sol"],
        output={
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "decision": {
                                    "finding_id": "f0",
                                    "action": "manual_review",
                                    "rationale": "x",
                                }
                            }
                        )
                    }
                }
            ]
        },
    )
    values.update(updates)
    return JobResult(**values)


def test_completed_chat_result_must_come_from_a_route_of_the_requested_model():
    from citypods.compute.llm_policy import ROUTE_CANDIDATES

    other = next(
        r.route_id
        for r in ROUTE_CANDIDATES[P3_MODELS["glm_flash"]]
        if r.route_id != P3_ROUTES["glm_flash"]
    )
    # Any route in the pool is acceptable, not only the reference route.
    for route in (P3_ROUTES["glm_flash"], other):
        _response_from_result(
            _chat_result(route_id=route, model=P3_MODELS["glm_flash"]),
            role="glm_flash",
            finding_id="finding-1",
        )
    with pytest.raises(ValueError, match="outside the model's pool"):
        _response_from_result(
            _chat_result(route_id="another-route", model=P3_MODELS["glm_flash"]),
            role="glm_flash",
            finding_id="finding-1",
        )
    with pytest.raises(ValueError, match="logical model"):
        _response_from_result(
            _chat_result(model="other/model"), role="glm_flash", finding_id="finding-1"
        )


def test_jev_result_requires_expected_item_and_bounded_probabilities():
    qid = "finding-1:assignment-choice:T0"
    response = {"answers": {qid: {"choice": "C", "probabilities": {"A": 0.2, "B": 0.4}}}}
    result = JobResult(
        task="judge",
        recipe_hash="e" * 64,
        model=P3_MODELS["jev"],
        route_id=P3_ROUTES["jev"],
        output=response,
    )
    assert _response_from_result(result, role="jev", finding_id="finding-1") == response

    malformed = json.loads(json.dumps(response))
    malformed["answers"][qid]["probabilities"]["A"] = 1.2
    result = result.__class__(**{**result.__dict__, "output": malformed})
    raw = _response_from_result(result, role="jev", finding_id="finding-1")
    choice, supported_a, supported_b = _jev_decision_values(raw["answers"].get(qid))
    assert choice == "C"
    assert supported_a is None
    assert supported_b is None


def test_jev_missing_expected_qid_becomes_manual_review_values():
    response = {
        "answers": {
            "foreign:assignment-choice:T0": {
                "choice": "A",
                "probabilities": {"A": 0.9, "B": 0.1},
            }
        }
    }
    answer = _jev_answer_for_finding(response, "finding-1")
    choice, supported_a, supported_b = _jev_decision_values(answer)
    assert (choice, supported_a, supported_b) == (None, None, None)


def test_manual_report_lists_all_source_feeds_not_only_model_suggestions():
    evidence = _evidence()
    evidence["existing_feeds"].append(
        {
            "slug": "test-city-library-board",
            "podcast_title": "Test City Library Board",
            "remedy_policy": {},
        }
    )
    observations = tuple(
        P3Observation(
            schema_version=1,
            observation_id=f"{role}-observation",
            finding_id="finding-1",
            source_key="test-city",
            stage="initial",
            role=role,
            recipe_hash="d" * 64,
            request_hash="e" * 64,
            evidence_hash="a" * 64,
            config_hash="f" * 64,
            policy_hash="b" * 64,
            route_id=P3_ROUTES[role],
            logical_model=role,
            upstream_model=f"test/{role}",
            reasoning_level="high",
            response_hash="c" * 64,
            response={
                "decision": {
                    "finding_id": "f0",
                    "action": "manual_review",
                    "rationale": "The evidence does not support an automatic assignment.",
                }
            },
            observed_at="2026-10-15T00:00:00Z",
        )
        for role in ("sol", "glm_flash")
    )

    report = build_runtime_report(
        finding_id="finding-1",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=evidence,
        observations=observations,
        admitted_models=frozenset(P3_MODELS[role] for role in ("sol", "glm_flash")),
        repo_root=".",
    )

    assert report["decision"]["disposition"] == "issue_candidate"
    assert {feed["slug"] for feed in report["feeds"]} == {
        "test-city-council",
        "test-city-library-board",
    }
    for slug in ("test-city-council", "test-city-library-board"):
        assert f"- [ ] Include `{slug}`" in report["manual_issue_candidate"]
        assert f"- [ ] Exclude `{slug}`" in report["manual_issue_candidate"]


def test_daily_runner_reconciles_deferred_worker_handle_before_recording(monkeypatch):
    decision = {
        "finding_id": "f0",
        "action": "union",
        "target_feeds": ["test-city-council"],
        "episode_ids": [],
        "all_observed_episodes": False,
        "new_feed_slug": "",
        "new_feed_title": "",
        "new_feed_description": "",
        "rationale": "Three observed meetings use the council feed taxonomy.",
    }
    result = JobResult(
        task="judge",
        recipe_hash="d" * 64,
        model=P3_MODELS["sol"],
        route_id=P3_ROUTES["sol"],
        upstream_model="gpt-6.1-sol-free",
        output={"choices": [{"message": {"content": json.dumps({"decision": decision})}}]},
    )
    backend = Mock()
    backend.run_inference.return_value = JobHandle(
        task="judge", recipe_hash="d" * 64, backend="llm-dispatch-v2", ref="worker-job"
    )
    backend.reconcile.return_value = result
    runner = P3DailyRunner(
        storage=object(),
        backend=backend,
        lease_factory=lambda: None,
        config=RemedyConfig.model_validate(
            yaml.safe_load(Path("config/remedy.yml").read_text())
        ).model_copy(update={"p3_role_plan": "legacy-sol-v1"}),
        repo_root=".",
    )
    recorded = []
    monkeypatch.setattr(runner, "_load", lambda *_args: ())
    monkeypatch.setattr(runner, "_append", recorded.append)

    completed, pending = runner._submit(
        role="sol",
        stage="initial",
        source_key="test-city",
        finding_id="finding-1",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=_evidence(),
    )

    assert (completed, pending) == (True, False)
    backend.reconcile.assert_called_once()
    assert len(recorded) == 1
    assert recorded[0].route_id == P3_ROUTES["sol"]


def test_selected_plan_pins_new_initial_and_independent_chat_roles():
    from citypods.audit_remedy import P3_ROLE_PLANS

    plan = P3_ROLE_PLANS["flash-deepseek-v2"]
    assert plan.initial == ("glm_flash", "deepseek")
    assert plan.chat == "gemini"
    job = _chat_job(
        role="gemini",
        role_plan=plan.name,
        finding_id="f0",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=_evidence(),
    )
    assert job.inputs["llm_policy"].allowed_route_ids is None
    assert job.inputs["llm_policy"].allowed_models == (plan.models["gemini"],)
    assert "sol" not in plan.models


def test_role_plan_rejects_self_adjudication():
    from dataclasses import replace

    from citypods.audit_remedy import P3_ROLE_PLANS

    with pytest.raises(ValueError, match="four distinct roles"):
        replace(P3_ROLE_PLANS["flash-deepseek-v2"], chat="deepseek")


@pytest.mark.parametrize(
    "plan,roles,captions",
    [
        ("legacy-sol-v1", ("sol", "glm_flash"), ("Sol proposal", "GLM Flash proposal")),
        (
            "flash-deepseek-v2",
            ("glm_flash", "deepseek"),
            ("Initial proposal A", "Initial proposal B"),
        ),
    ],
)
def test_runtime_jev_choice_captions_follow_role_plan(plan, roles, captions):
    _, _, item = _jev_job(
        role_plan=plan,
        finding_id="f0",
        initial_votes=tuple(_vote(r) for r in roles),
        evidence=_evidence(),
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        extra_context={},
    )
    assert item.options[:2] == (("A", captions[0]), ("B", captions[1]))


def test_isolated_plan_is_held_before_any_backend_or_production_storage(monkeypatch, tmp_path):
    import hashlib

    from scripts import remedy_p3_daily

    root = tmp_path
    directory = root / "evals/remedy"
    directory.mkdir(parents=True)
    config = yaml.safe_load(Path("config/remedy.yml").read_text())
    config.update(mode="manual", publication_mode="report_only", p3_role_plan="flash-deepseek-v2")
    raw = json.dumps({"version": 1, "config": config, "evidence": {}}).encode()
    plan = directory / "run.json"
    plan.write_bytes(raw)

    def forbidden(*args, **kwargs):
        pytest.fail("gate must precede storage/backend initialization")

    monkeypatch.setattr(remedy_p3_daily, "make_default_backend", forbidden)
    monkeypatch.setattr(remedy_p3_daily, "make_storage", forbidden)
    result = remedy_p3_daily.run_daily(
        repo_root=root,
        output=root / "report.json",
        report_only_plan=plan,
        plan_sha256=hashlib.sha256(raw).hexdigest(),
    )
    assert result["status"] == "policy_hold"
    assert not list(root.glob("p3-run-*"))


def test_selected_plan_evidence_hash_uses_runtime_schema_and_nonrecursive_policy():
    from types import SimpleNamespace

    from citypods.remedy_p3_runner import p3_runtime_bindings

    config = RemedyConfig.model_validate(yaml.safe_load(Path("config/remedy.yml").read_text()))
    config = config.model_copy(
        update={"p3_role_plan": "flash-deepseek-v2", "publication_mode": "report_only"}
    )
    entry = SimpleNamespace(
        logical_model=None,
        physical_route_ids=[P3_ROUTES["glm_flash"]],
        upstream_model="z-ai/glm-5.3-flash-free",
        request_params_hash="a" * 64,
    )
    first = p3_runtime_bindings(config, entry)
    second = p3_runtime_bindings(config.model_copy(update={"admissions": [entry]}), entry)
    assert first == second  # Trust-anchor SHA must not recursively depend on itself.
    assert first["output_tokens"] == 16384
    assert first["accepted_returned_model_ids"] == [
        "z-ai/glm-5.3-flash-free",
        "zai-org/glm-5.3-flash",
        "glm-5.3-flash",
    ]


@pytest.mark.parametrize(
    "returned", ["z-ai/glm-5.3-flash-free", "zai-org/glm-5.3-flash", "some-other-provider/glm"]
)
@pytest.mark.parametrize("publication_mode", ["report_only", "live"])
def test_any_pool_route_and_returned_id_are_recorded_not_checked(
    returned, publication_mode, monkeypatch
):
    from citypods.audit_remedy import P3_ROLE_PLANS
    from citypods.compute.llm_policy import ROUTE_CANDIDATES

    plan = P3_ROLE_PLANS["flash-deepseek-v2"]
    served = next(
        r
        for r in ROUTE_CANDIDATES[plan.models["glm_flash"]]
        if r.route_id != plan.reference_routes["glm_flash"]
    )
    result = JobResult(
        task="judge",
        recipe_hash="d" * 64,
        model=plan.models["glm_flash"],
        route_id=served.route_id,  # A different route of the same model's pool.
        upstream_model=served.upstream_model,
        output={
            "model": returned,
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "decision": {
                                    "finding_id": "f0",
                                    "action": "manual_review",
                                    "rationale": "Hold",
                                },
                            }
                        )
                    }
                }
            ],
        },
    )
    backend = Mock()
    backend.run_inference.return_value = result
    config = RemedyConfig.model_validate(yaml.safe_load(Path("config/remedy.yml").read_text()))
    config = config.model_copy(
        update={
            "p3_role_plan": plan.name,
            "publication_mode": publication_mode,
        }
    )
    assert not p3_enabled(config, repo_root=Path.cwd())  # Identity approval never grants admission.
    runner = P3DailyRunner(
        storage=object(),
        backend=backend,
        lease_factory=lambda: None,
        config=config,
        repo_root=".",
    )
    recorded = []
    monkeypatch.setattr(runner, "_append", recorded.append)
    assert runner._submit(
        role="glm_flash",
        stage="initial",
        source_key="test-city",
        finding_id="finding-1",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=_evidence(),
    ) == (True, False)
    # Which route answered and what it reports are provenance; neither is an admission input.
    assert recorded[0].route_id == served.route_id
    assert recorded[0].upstream_model == served.upstream_model
    assert recorded[0].logical_model == plan.models["glm_flash"]


def test_glm_alias_is_exact_route_and_requested_id_only():
    from citypods.remedy_p3_runner import _accepted_returned_models

    alias = "zai-org/glm-5.3-flash"
    assert alias not in _accepted_returned_models("other-route", "z-ai/glm-5.3-flash-free")
    assert alias not in _accepted_returned_models(
        "orcarouter_zai_glm_5_3_flash_free", "z-ai/glm-5.3"
    )


def test_selected_consensus_orders_judge_choice_by_plan_not_vote_input_order():
    from citypods.audit_remedy import (
        P3_ROLE_PLANS,
        P3Adjudication,
        build_p3_review_decision,
    )

    plan = P3_ROLE_PLANS["flash-deepseek-v2"]
    flash, deepseek = _vote("glm_flash"), _vote("deepseek")
    deepseek = deepseek.model_copy(
        update={
            "decision": deepseek.decision.model_copy(update={"target_feeds": []}),
        }
    )
    chat = flash.model_copy(update={"route_id": plan.reference_routes["gemini"]})
    judge = P3Adjudication(
        chat=chat,
        jev_route_id=plan.reference_routes["jev"],
        jev_upstream_model="jev-1.13-free",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        response_hash="c" * 64,
        choice="A",
        supported_a=0.9,
        supported_b=0.1,
    )
    result = build_p3_review_decision(
        role_plan=plan.name,
        finding_id="finding-1",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        initial_votes=[deepseek, flash],
        initial_validators={plan.models[r]: True for r in plan.initial},
        adjudication=judge,
        adjudication_validator_passed=True,
        admitted_models=frozenset(plan.models.values()),
    )
    assert result.disposition == "pr_candidate"
    with pytest.raises(ValueError, match="legacy DeepSeek field"):
        build_p3_review_decision(
            role_plan=plan.name,
            finding_id="finding-1",
            evidence_hash="a" * 64,
            policy_hash="b" * 64,
            initial_votes=[deepseek, flash],
            initial_validators={plan.models[r]: True for r in plan.initial},
            adjudication=judge.model_copy(update={"deepseek": chat}),
            admitted_models=frozenset(plan.models.values()),
        )


def test_report_only_intent_precedes_submit_and_saved_handle_resumes_without_resubmit(tmp_path):
    from citypods.remedy_p3_runner import P3LocalReportRunner

    config = RemedyConfig.model_validate(yaml.safe_load(Path("config/remedy.yml").read_text()))
    config = config.model_copy(
        update={"p3_role_plan": "flash-deepseek-v2", "publication_mode": "report_only"}
    )
    backend = Mock()
    runner = P3LocalReportRunner(
        artifact_root=tmp_path,
        storage=None,
        backend=backend,
        config=config,
        repo_root=".",
    )
    job = _chat_job(
        role="deepseek",
        role_plan=config.p3_role_plan,
        finding_id="f0",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=_evidence(),
    )
    handle = JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="worker", ref="job-1")

    def submit(_job):
        assert (tmp_path / "calls" / (job.recipe_hash + "-intent.json")).exists()
        return handle

    backend.run_inference.side_effect = submit
    assert runner._run_job(job) == handle
    assert runner._run_job(job) == handle
    backend.run_inference.assert_called_once()
    receipt = tmp_path / "calls" / (job.recipe_hash + "-receipt.json")
    saved = json.loads(receipt.read_text())
    saved["value"]["recipe_hash"] = "f" * 64
    receipt.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match="request binding"):
        runner._run_job(job)
    backend.run_inference.assert_called_once()
    receipt.unlink()
    with pytest.raises(RuntimeError, match="unresolved"):
        runner._run_job(job)
    backend.run_inference.assert_called_once()


def test_evaluation_adapter_preserves_feed_set_and_one_recording_scope():
    from citypods.remedy_p3_runner import adapt_evaluated_body_selection

    case = {
        "case_id": "case-1",
        "existing_feeds": [{"slug": "test-city-council"}],
        "evidence_refs": [{"id": "official"}],
        "recordings": [{"uid": "uid-1", "provider_guid": "guid-1"}],
    }
    answer = {
        "case_id": "case-1",
        "publication_action": "assign_existing",
        "feed_slugs": ["test-city-council"],
        "evidence_ref_ids": ["official"],
        "bodies": [{"name": "Council"}],
        "missing_evidence": [],
    }
    result = adapt_evaluated_body_selection(answer, case)
    assert result.action == "single_uid_inclusion"
    assert result.target_feeds == ["test-city-council"]
    assert result.episode_ids == ["e0"] and result.all_observed_episodes is False
    for action in [
        "unresolved",
        "archive_only",
        "archive_series",
        "exclude_event",
        "unconfigured_body",
    ]:
        held = adapt_evaluated_body_selection(answer | {"publication_action": action}, case)
        assert held.action == "manual_review" and not held.target_feeds
    with pytest.raises(ValueError, match="case ID"):
        adapt_evaluated_body_selection(answer | {"case_id": "other"}, case)
    with pytest.raises(ValueError, match="unknown or duplicate feed"):
        adapt_evaluated_body_selection(answer | {"feed_slugs": ["invented"]}, case)
    held = adapt_evaluated_body_selection(answer | {"missing_evidence": ["ownership"]}, case)
    assert held.action == "manual_review"


def test_concise_adjudicators_keep_each_evidence_block_once():
    from citypods.audit_remedy import P3_ROLE_PLANS, _compact_evidence
    from citypods.remedy_p3_runner import _adjudication_context

    plan = P3_ROLE_PLANS["flash-deepseek-v2"]
    evidence = _evidence()
    evidence["historical_archive"] = {"note": "unique_archive_marker"}
    votes = [_vote(role) for role in plan.initial]
    context = _adjudication_context(votes, evidence, plan.name)
    assert set(context) == {"initial_proposals", "archive_context"}
    taxonomy = json.dumps(_compact_evidence(evidence)["existing_feeds"], sort_keys=True)
    chat = _chat_job(
        role="gemini",
        role_plan=plan.name,
        finding_id="f0",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=evidence,
        extra_context=context,
    )
    prompt = chat.inputs["messages"][0]["content"]
    assert prompt.count(taxonomy) == 1
    assert prompt.count("unique_archive_marker") == 1
    assert all(v.route_id not in prompt for v in votes)
    job, _, item = _jev_job(
        role_plan=plan.name,
        finding_id="f0",
        initial_votes=tuple(votes),
        evidence=evidence,
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        extra_context=context,
    )
    wire = next(iter(job.inputs["systemone"]["questions"].values()))["instructions"]
    assert wire.count(taxonomy) == 1
    assert wire.count(item.question.instruction) == 1
    assert wire.count("unique_archive_marker") == 1
    data = json.loads(item.evidence.text)
    assert data["source_evidence"] == _compact_evidence(evidence)
    assert "initial_proposals" not in data
    assert data["A"] == votes[0].decision.model_dump(mode="json")
    assert data["B"] == votes[1].decision.model_dump(mode="json")


def test_concise_jev_recipe_changes_when_actual_proposal_changes():
    from citypods.audit_remedy import P3_ROLE_PLANS
    from citypods.remedy_p3_runner import _adjudication_context

    plan = P3_ROLE_PLANS["flash-deepseek-v2"]
    evidence = _evidence()
    votes = [_vote(role) for role in plan.initial]

    def build(current):
        return _jev_job(
            role_plan=plan.name,
            finding_id="f0",
            initial_votes=tuple(current),
            evidence=evidence,
            evidence_hash="a" * 64,
            policy_hash="b" * 64,
            extra_context=_adjudication_context(current, evidence, plan.name),
        )[0]

    original = build(votes)
    changed = votes[0].model_copy(
        update={"decision": votes[0].decision.model_copy(update={"rationale": "Changed candidate"})}
    )
    assert build([changed, votes[1]]).recipe_hash != original.recipe_hash


@pytest.mark.parametrize("digest", [None, "", "bad", "A" * 64])
def test_report_only_plan_requires_reviewed_digest_before_reading_files(tmp_path, digest):
    from scripts.remedy_p3_daily import run_report_only_plan

    with pytest.raises(ValueError, match="requires an exact lowercase --plan-sha256"):
        run_report_only_plan(
            repo_root=tmp_path,
            output=tmp_path / "output.json",
            plan_path=tmp_path / "absent.json",
            plan_sha256=digest,
        )
    assert not list(tmp_path.iterdir())


def test_atomic_local_receipts_preserve_existing_bytes_and_leave_no_partial_json(tmp_path):
    from citypods.remedy_p3_runner import _write_local_json_exclusive

    target = tmp_path / "receipt.json"
    with pytest.raises(TypeError):
        _write_local_json_exclusive(target, {"invalid": object()})
    assert not list(tmp_path.iterdir())
    _write_local_json_exclusive(target, {"complete": True})
    before = target.read_bytes()
    with pytest.raises(FileExistsError):
        _write_local_json_exclusive(target, {"replace": True})
    assert target.read_bytes() == before
    assert list(tmp_path.iterdir()) == [target]


def test_daily_runner_cancels_and_discards_only_stale_p3_jobs():
    from citypods.compute.llm_deferred import look_up_deferred, write_deferred
    from citypods.remedy_p3_runner import P3_CHAT_CONTRACT
    from tests._cas_fake import MemStorage

    storage = MemStorage()
    stale = JobHandle(
        task="judge",
        recipe_hash="a" * 64,
        backend="llm-dispatch-v2",
        ref="job-stale",
        structured_output=P3_CHAT_CONTRACT,
        model=P3_MODELS["glm_flash"],
    )
    active = JobHandle(
        task="judge",
        recipe_hash="b" * 64,
        backend="llm-dispatch-v2",
        ref="job-active",
        structured_output=P3_CHAT_CONTRACT,
        model=P3_MODELS["deepseek"],
    )
    other = JobHandle(
        task="tag",
        recipe_hash="c" * 64,
        backend="llm-dispatch-v2",
        ref="job-other",
        structured_output=P3_CHAT_CONTRACT,
        model=P3_MODELS["glm_flash"],
    )
    for handle in (stale, active, other):
        write_deferred(storage, handle.recipe_hash, handle)
    backend = Mock()
    backend.cancel_batch.return_value = {
        "cancelled": ("job-stale",),
        "in_flight": (),
        "not_found": (),
    }
    config = RemedyConfig.model_validate(yaml.safe_load(Path("config/remedy.yml").read_text()))
    runner = P3DailyRunner(
        storage=storage,
        backend=backend,
        lease_factory=lambda: None,
        config=config,
        repo_root=".",
    )
    runner.active_recipe_hashes.add(active.recipe_hash)
    summary = runner.cleanup_stale_jobs()

    assert summary == {
        "identified": 1,
        "cancelled": 1,
        "not_found": 0,
        "in_flight": 0,
        "discarded": 1,
        "errors": [],
    }
    backend.cancel_batch.assert_called_once_with(["job-stale"])
    assert look_up_deferred(storage, stale.recipe_hash) is None
    assert look_up_deferred(storage, active.recipe_hash) == active
    assert look_up_deferred(storage, other.recipe_hash) == other


def test_ready_p3_report_survives_and_old_copy_is_merged_for_publish():
    from citypods.remedy_p3_runner import delete_ready_report, load_ready_reports, save_ready_report
    from scripts.remedy_p3_daily import _merge_ready_findings
    from tests._cas_fake import MemStorage

    class Lease:
        def assert_held(self):
            pass

        def release(self):
            pass

    storage = MemStorage()
    evidence = _evidence()
    report = {"decision": {"finding_id": "unexpected-body:gone", "disposition": "issue_candidate"}}
    key = save_ready_report(
        storage,
        finding_id="unexpected-body:gone",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=evidence,
        report=report,
        lease=Lease(),
    )
    records = load_ready_reports(storage, lease_factory=Lease)
    assert len(records) == 1
    assert records[0]["key"] == key
    assert records[0]["report"] == report
    assert records[0]["evidence"] == evidence
    version = records[0]["ready_version"]
    assert version

    payload = {"sources": [{"source_key": "current", "unexpected_findings": []}]}
    findings = []
    _merge_ready_findings(payload, findings, records)
    assert findings == [
        {
            "finding_id": "unexpected-body:gone",
            "status": "report_ready",
            "report": report,
            "ready_key": key,
            "ready_version": version,
        }
    ]
    assert payload["sources"][-1] == evidence
    _merge_ready_findings(payload, findings, records)
    assert len(findings) == 1 and len(payload["sources"]) == 2
    assert delete_ready_report(storage, key, expected_version="wrong") is False
    assert delete_ready_report(storage, key, expected_version=version) is True
    assert load_ready_reports(storage, lease_factory=Lease) == []


def test_daily_runner_returns_ready_key_for_persisted_report():
    from citypods.remedy_p3_runner import load_ready_reports, ready_report_key
    from tests._cas_fake import MemStorage

    class Lease:
        def assert_held(self):
            pass

        def release(self):
            pass

    storage = MemStorage()
    config = RemedyConfig.model_validate(yaml.safe_load(Path("config/remedy.yml").read_text()))
    runner = P3DailyRunner(
        storage=storage,
        backend=Mock(),
        lease_factory=lambda: Lease(),
        config=config,
        repo_root=".",
    )
    evidence = _evidence()
    key = runner._persist_ready(
        finding_id="unexpected-body:current",
        evidence_hash="a" * 64,
        policy_hash="b" * 64,
        evidence=evidence,
        report={"decision": {"finding_id": "unexpected-body:current"}},
    )
    assert key == ready_report_key("unexpected-body:current")
    assert load_ready_reports(storage, lease_factory=Lease)[0]["key"] == key


def test_publisher_consumes_ready_reports_only_for_resolved_findings():
    from scripts.remedy_p3_publish import _consume_ready_reports
    from tests._cas_fake import MemStorage

    storage = MemStorage()
    storage.seed("state/remedy/p3-ready/a.json", b"{}")
    storage.seed("state/remedy/p3-ready/b.json", b"{}")
    rows = [
        ("state/remedy/p3-ready/a.json", "finding-a", "version-a"),
        ("state/remedy/p3-ready/b.json", "finding-b", "version-b"),
    ]
    _consume_ready_reports(storage, rows, {"finding-a"}, dry_run=True)
    assert storage.exists("state/remedy/p3-ready/a.json")
    _consume_ready_reports(
        storage,
        rows,
        {"finding-a"},
    )
    # Stored bytes do not match the published version, so the newer record survives.
    assert storage.exists("state/remedy/p3-ready/a.json")
    assert storage.exists("state/remedy/p3-ready/b.json")


def test_ready_report_load_skips_an_unavailable_object():
    from citypods.remedy_p3_runner import load_ready_reports, save_ready_report
    from citypods.storage.base import StorageReadUnavailable
    from tests._cas_fake import MemStorage

    class Lease:
        def assert_held(self):
            pass

        def release(self):
            pass

    class Flaky(MemStorage):
        def get_file(self, key, local_path):
            if key.endswith("bad.json") or self.fail_key == key:
                raise StorageReadUnavailable(key, TimeoutError("slow"))
            return super().get_file(key, local_path)

    storage = Flaky()
    storage.fail_key = ""
    evidence = _evidence()
    for label in ("alpha", "beta"):
        save_ready_report(
            storage,
            finding_id=f"unexpected-body:{label}",
            evidence_hash="a" * 64,
            policy_hash="b" * 64,
            evidence=evidence,
            report={"decision": {"finding_id": f"unexpected-body:{label}"}},
            lease=Lease(),
        )
    keys = [key for key, _modified in storage.list_objects("state/remedy/p3-ready/")]
    storage.fail_key = keys[0]
    records = load_ready_reports(storage, lease_factory=Lease)
    assert len(records) == 1
    assert records[0]["key"] == keys[1]


def test_non_live_publication_consumes_a_ready_issue_report(monkeypatch, tmp_path):
    from citypods.remedy_evaluation import RemedyConfig
    from citypods.remedy_p3_runner import (
        load_ready_reports,
        ready_report_key,
        ready_report_version,
        save_ready_report,
        stable_finding_id,
    )
    from citypods.remedy_policy import canonical_hash
    from scripts import remedy_p3_publish
    from tests._cas_fake import MemStorage

    class Lease:
        def assert_held(self):
            pass

        def release(self):
            pass

    storage = MemStorage()
    source = {
        "source_key": "test-source",
        "city": {"slug": "test-city"},
        "existing_feeds": [{"slug": "test-city-council"}],
    }
    finding = {"unexpected_body": "Test Board", "episodes": []}
    source = {**source, "unexpected_findings": [finding]}
    evidence = {"source_key": "test-source", "unexpected_findings": [finding]}
    finding_id = stable_finding_id("test-source", "Test Board")
    evidence_hash = canonical_hash(evidence)
    policy_hash = canonical_hash({"policy": "test"})
    p3_report = {
        "decision": {
            "finding_id": finding_id,
            "disposition": "issue_candidate",
            "evidence_hash": evidence_hash,
            "policy_hash": policy_hash,
        },
        "manual_issue_candidate": "Needs a human choice.",
    }
    key = ready_report_key(finding_id)
    save_ready_report(
        storage,
        finding_id=finding_id,
        evidence_hash=evidence_hash,
        policy_hash=policy_hash,
        evidence=evidence,
        report=p3_report,
        lease=Lease(),
    )
    version = ready_report_version(finding_id, evidence_hash, policy_hash)
    report = {
        "findings": [
            {
                "finding_id": finding_id,
                "status": "report_ready",
                "report": p3_report,
                "ready_key": key,
                "ready_version": version,
            }
        ]
    }
    evidence_bundle = {
        "sources": [source],
        "collected_at": "2026-10-15T00:00:00Z",
    }
    report_path = tmp_path / "report.json"
    evidence_path = tmp_path / "evidence.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    evidence_path.write_text(json.dumps(evidence_bundle), encoding="utf-8")
    real_validate = RemedyConfig.model_validate

    def validate(data):
        return real_validate(data).model_copy(update={"publication_mode": "report_only"})

    monkeypatch.setattr(remedy_p3_publish.RemedyConfig, "model_validate", staticmethod(validate))
    monkeypatch.setattr(remedy_p3_publish, "p3_enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(remedy_p3_publish, "load_site_config", lambda *_a, **_k: {})
    monkeypatch.setattr(remedy_p3_publish, "load_city_configs", lambda *_a, **_k: [])
    monkeypatch.setattr(remedy_p3_publish, "make_storage", lambda *_a, **_k: storage)
    monkeypatch.setattr(
        remedy_p3_publish,
        "_gh",
        lambda *args, **kwargs: (
            "https://github.com/example/repo/issues/1" if args[:2] == ("issue", "create") else "[]"
        ),
    )
    result = remedy_p3_publish.publish(report_path, evidence_path, Path.cwd())
    assert result["status"] == "published"
    assert result["published"] == [
        {"type": "manual_issue", "url": "https://github.com/example/repo/issues/1"}
    ]
    assert load_ready_reports(storage, lease_factory=Lease) == []
