"""Unit tests for citypods.audit_remedy.

The emphasis is the validation boundary: the model's output is untrusted, so the tests that
matter most are the ones proving a hostile or confused proposal cannot reach the filesystem.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from citypods.audit import UnexpectedBodyEvidence, collect_unexpected_bodies
from citypods.audit_remedy import (
    DECISION_CONTRACT,
    EVIDENCE_TOKEN_BUDGET,
    P3_INITIAL_ROUTES,
    REMEDY_CONTRACT,
    BodyDecision,
    BodyDecisions,
    BodyProposal,
    P3Adjudication,
    P3ReviewDecision,
    P3Vote,
    RejectedProposal,
    RemedyContextLimitError,
    RemedyOutput,
    RemedyPlan,
    SourceContext,
    _compact_evidence,
    _compact_feed_entry,
    _new_feed_lifecycle,
    _resolve_decisions,
    append_routing_regressions,
    apply_remedy_plan,
    build_p3_review_decision,
    classify_unexpected_bodies,
    ensure_remedy_contract,
    evidence_recipe_hash,
    feed_paths_by_slug,
    format_p3_manual_issue,
    format_remedy_markdown,
    gather_unexpected_body_evidence,
    lifecycle_impacts,
    proposal_evidence,
    reconcile_spelling_variants,
    remedy_batches,
    routing_regression_rows,
    safe_classification_error,
    stable_body_selector,
    unmatched_after_apply,
    validate_proposals,
    verify_remedy_mutations,
    write_evidence_file,
)
from citypods.audit_remedy_report import P3ReportInput, build_p3_report
from citypods.compute.base import JobResult
from citypods.compute.llm_policy import estimate_tokens
from citypods.compute.structured import register_response_model
from citypods.models import City, Episode
from citypods.remedy_dispositions import load_dispositions
from citypods.remedy_p3_publication import validated_p3_plan
from citypods.remedy_p3_runner import P3_MODELS
from citypods.remedy_policy import canonical_hash


def _m(route_id):
    """The logical model a route serves (P3 votes and validators are keyed by model)."""
    from citypods.audit_remedy import P3_ROLE_PLANS

    return P3_ROLE_PLANS["legacy-sol-v1"].model_for_route(route_id)


def make_city(slug, body, **source_extra):
    return City(
        slug=slug,
        city_entity="test-city-tx",
        provider="granicus",
        source={"feed_url": "https://test.example/feed", "body": body, **source_extra},
        podcast_title=f"Test City: {body}",
        podcast_description="Test description",
        podcast_author="City of Test, TX",
        podcast_email="",
    )


def make_episode(guid, title, body, day):
    return Episode(
        guid=guid,
        title=title,
        published=datetime(2026, 5, day, 18, 0, tzinfo=UTC),
        body=body,
        video_url=f"https://test.example/{guid}",
    )


@pytest.fixture
def repo(tmp_path):
    """A miniature repo with two feeds on one source."""
    feeds = tmp_path / "config" / "feeds"
    feeds.mkdir(parents=True)
    (tmp_path / "config" / "cities").mkdir(parents=True)
    (tmp_path / "config" / "cities" / "test-city-tx.yml").write_text(
        yaml.safe_dump(
            {
                "name": "Test City",
                "state": "TX",
                "city_website": "https://testcity.gov",
                "meetings_url": "https://testcity.gov/meetings",
            }
        ),
        encoding="utf-8",
    )
    (feeds / "test-city-council.yml").write_text(
        "slug: test-city-council\n"
        "city: test-city-tx\n"
        "provider: granicus\n"
        "source:\n"
        "  # Council reads the main view.\n"
        "  feed_url: https://test.example/feed\n"
        '  body: "City Council"\n'
        "  body_any:\n"
        '    - "Work Session"\n'
        'podcast_title: "Test City: Council"\n'
        'podcast_author: "City of Test, TX"\n'
        'podcast_email: ""\n'
        'podcast_description: "Meetings."\n',
        encoding="utf-8",
    )
    (feeds / "test-city-library-board.yml").write_text(
        "slug: test-city-library-board\n"
        "city: test-city-tx\n"
        "provider: granicus\n"
        "source:\n"
        "  feed_url: https://test.example/feed\n"
        '  body: "Library Board"\n'
        'podcast_title: "Test City: Library Board"\n'
        'podcast_author: "City of Test, TX"\n'
        'podcast_email: ""\n'
        'podcast_description: "Meetings."\n',
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture
def evidence(repo):
    council = make_city("test-city-council", "City Council", body_any=["Work Session"])
    library = make_city("test-city-library-board", "Library Board")
    episodes = [
        make_episode("guid-101", "Special Meeting - Budget", "Council Special Meeting", 10),
        make_episode("guid-102", "Special Meeting - Hearing", "Council Special Meeting", 15),
        make_episode("guid-103", "TIRZ 4-1-26", "Council TIRZ", 20),
    ]
    rows = collect_unexpected_bodies(episodes, {}, related_cities=[council, library])
    return gather_unexpected_body_evidence(
        source_key="test-source",
        city_slug="test-city-tx",
        unexpected_rows=rows,
        related_cities=[council, library],
        records={"guid-1": {"body": "City Council", "title": "Regular Meeting"}},
        repo_root=repo,
    )


def proposal(**overrides):
    base = {
        "source_key": "test-source",
        "unexpected_body": "Council Special Meeting",
        "action": "union",
        "target_feeds": ["test-city-council"],
        "rationale": "Recurring council session",
    }
    return BodyProposal(**{**base, **overrides})


def p3_vote(route, *, target_feeds=None, action="union", response_hash="a" * 64):
    return P3Vote(
        route_id=route,
        upstream_model=f"upstream/{route}",
        reasoning_level=None,
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        response_hash=response_hash,
        decision=BodyDecision(
            finding_id="finding-1",
            action=action,
            target_feeds=target_feeds or ["test-city-council"],
            episode_ids=["guid-101"],
            rationale="Assignment based on evidence.",
        ),
    )


def p3_votes(*, glm_feeds=None):
    return [
        p3_vote("beatapi_gpt_6_1_sol_free"),
        p3_vote("orcarouter_zai_glm_5_3_flash_free", target_feeds=glm_feeds),
    ]


def test_p3_publication_resolves_and_revalidates_consensus(evidence, repo):
    source = {**evidence, "unexpected_findings": [evidence["unexpected_findings"][0]]}
    finding_id = "finding-1"
    evidence_hash = canonical_hash(source)
    policy_hash = "b" * 64
    votes = [
        P3Vote(
            route_id=route,
            upstream_model="test/upstream",
            reasoning_level="high",
            evidence_hash=evidence_hash,
            policy_hash=policy_hash,
            response_hash="c" * 64,
            decision=BodyDecision(
                finding_id=finding_id,
                action="union",
                target_feeds=["test-city-council"],
                rationale="Recurring council meetings match the configured feed.",
            ),
        )
        for route in P3_INITIAL_ROUTES
    ]
    record = P3ReportInput(
        schema_version=1,
        finding_id=finding_id,
        evidence_hash=evidence_hash,
        policy_hash=policy_hash,
        evidence_summary="Recurring council meetings.",
        feeds=[
            {"slug": row["slug"], "title": row["podcast_title"]} for row in source["existing_feeds"]
        ],
        initial_votes=votes,
        initial_validators={_m(route): True for route in P3_INITIAL_ROUTES},
    )
    report = build_p3_report(record, admitted_models=set(P3_MODELS.values()))

    plan, paths = validated_p3_plan(
        report,
        source,
        repo_root=repo,
        admitted_models=set(P3_MODELS.values()),
    )

    assert report["decision"]["disposition"] == "pr_candidate"
    assert len(plan.accepted) == 1
    assert not plan.rejected
    assert set(paths) >= {"test-city-council", "test-city-library-board"}

    # A feed can disappear or be renamed after the report was built. Revalidation must use
    # the current repository catalog, even when the report and original evidence are unchanged.
    paths["test-city-council"].unlink()
    with pytest.raises(ValueError, match="have no file under config/feeds"):
        validated_p3_plan(
            report,
            source,
            repo_root=repo,
            admitted_models=set(P3_MODELS.values()),
        )

    forged = {**report, "proposal_candidate": dict(report["proposal_candidate"])}
    forged["proposal_candidate"]["assignment"] = {
        **forged["proposal_candidate"]["assignment"],
        "target_feeds": ["test-city-library-board"],
    }
    with pytest.raises(ValueError, match="differs from the agreed route-bound assignment"):
        validated_p3_plan(
            forged,
            source,
            repo_root=repo,
            admitted_models=set(P3_MODELS.values()),
        )


# --- evidence -----------------------------------------------------------------------------


def test_evidence_describes_the_audits_own_rows(evidence):
    assert evidence["source_key"] == "test-source"
    assert evidence["city"]["name"] == "Test City"
    assert {feed["slug"] for feed in evidence["existing_feeds"]} == {
        "test-city-council",
        "test-city-library-board",
    }
    labels = {f["unexpected_body"]: f for f in evidence["unexpected_findings"]}
    assert set(labels) == {"Council Special Meeting", "Council TIRZ"}
    assert labels["Council Special Meeting"]["count"] == 2
    assert labels["Council Special Meeting"]["date_range"]["earliest"].startswith("2026-05-10")
    assert labels["Council Special Meeting"]["date_range"]["latest"].startswith("2026-05-15")
    assert {ep["provider_guid"] for ep in labels["Council Special Meeting"]["episodes"]} == {
        "guid-101",
        "guid-102",
    }


def test_evidence_bounds_open_ended_supporting_lists(repo):
    council = make_city("test-city-council", "City Council")
    records = {f"g{i}": {"body": f"Body {i}", "title": f"T{i}"} for i in range(200)}
    rows = collect_unexpected_bodies(
        [make_episode("x", "One Off", "Brand New Board", 1)], {}, related_cities=[council]
    )
    ev = gather_unexpected_body_evidence(
        source_key="s",
        city_slug="test-city-tx",
        unexpected_rows=rows,
        related_cities=[council],
        records=records,
        repo_root=repo,
    )
    archive = ev["historical_archive"]
    assert len(archive["known_archived_bodies"]) == 60
    assert archive["known_archived_bodies_truncated"] is True
    assert archive["total_archived_count"] == 200
    assert len(archive["sample_past_titles"]) == 10


def test_recipe_hash_is_content_addressed_not_time_based(evidence):
    assert evidence_recipe_hash(evidence) == evidence_recipe_hash(dict(evidence))
    other = {**evidence, "source_key": "different"}
    assert evidence_recipe_hash(evidence) != evidence_recipe_hash(other)


# --- validation boundary ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad", "expected_reason"),
    [
        ({"unexpected_body": "Never Observed"}, "was not observed"),
        ({"source_key": "other-source"}, "does not match this bundle"),
        ({"target_feeds": ["some-other-citys-feed"]}, "not configured on this source"),
        ({"target_feeds": []}, "requires at least one target feed"),
        (
            {"action": "single_uid_inclusion", "provider_guids": []},
            "requires provider_guids",
        ),
        (
            {"action": "single_uid_inclusion", "provider_guids": ["guid-999"]},
            "were not observed for this label",
        ),
        (
            {"action": "new_feed", "new_feed_slug": "../../etc/passwd"},
            "not a well-formed slug",
        ),
        ({"action": "new_feed", "new_feed_slug": ""}, "not a well-formed slug"),
        (
            {"action": "new_feed", "new_feed_slug": "test-city-council"},
            "already exists",
        ),
        (
            {"action": "new_feed", "new_feed_slug": "ok-slug", "new_feed_title": ""},
            "requires new_feed_title",
        ),
    ],
)
def test_unverifiable_proposals_are_rejected(bad, expected_reason, evidence, repo):
    plan = validate_proposals(
        RemedyOutput(proposals=[proposal(**bad)]), evidence, feed_paths_by_slug(repo)
    )
    assert plan.accepted == []
    assert len(plan.rejected) == 1
    assert expected_reason in plan.rejected[0].reason


def test_well_formed_proposals_are_accepted(evidence, repo):
    remedy = RemedyOutput(
        proposals=[
            proposal(),
            proposal(
                unexpected_body="Council TIRZ",
                action="single_uid_inclusion",
                provider_guids=["guid-103"],
            ),
        ]
    )
    plan = validate_proposals(remedy, evidence, feed_paths_by_slug(repo))
    assert len(plan.accepted) == 2
    assert plan.rejected == []


def test_proposals_for_removed_feed_files_are_rejected(evidence, repo):
    """Evidence can outlive a feed rename or removal between audit and remediation."""
    paths = feed_paths_by_slug(repo)
    paths.pop("test-city-council")
    plan = validate_proposals(RemedyOutput(proposals=[proposal()]), evidence, paths)
    assert plan.accepted == []
    assert "have no file under config/feeds" in plan.rejected[0].reason


def test_new_feed_with_fewer_than_three_observed_meetings_is_deferred(evidence, repo):
    plan = validate_proposals(
        RemedyOutput(
            proposals=[
                proposal(
                    unexpected_body="Council TIRZ",
                    action="new_feed",
                    target_feeds=[],
                    new_feed_slug="test-city-tirz-board",
                    new_feed_title="Test City: TIRZ Board",
                    new_feed_description="TIRZ Board meetings.",
                )
            ]
        ),
        evidence,
        feed_paths_by_slug(repo),
    )
    assert not plan.accepted
    assert plan.rejected[0].reason.startswith("deferred:")
    assert "at least 3" in plan.rejected[0].reason


def test_recurring_family_cannot_be_pinned_as_single_uuid(evidence, repo):
    finding = evidence["unexpected_findings"][0]
    finding["count"] = 3
    finding["episodes"].append(
        {
            "provider_guid": "guid-104",
            "published": "2026-05-25T18:00:00+00:00",
            "title": "Special Meeting - Follow-up",
            "body": "Council Special Meeting",
        }
    )
    plan = validate_proposals(
        RemedyOutput(
            proposals=[
                proposal(
                    action="single_uid_inclusion",
                    provider_guids=["guid-101"],
                )
            ]
        ),
        evidence,
        feed_paths_by_slug(repo),
    )
    assert not plan.accepted
    assert "use a wildcard or new feed" in plan.rejected[0].reason


def test_incompatible_target_feed_is_deferred(evidence, repo):
    evidence["unexpected_findings"] = [
        {
            **evidence["unexpected_findings"][1],
            "unexpected_body": "Sports Arena TIF District Board",
        }
    ]
    plan = validate_proposals(
        RemedyOutput(proposals=[proposal(unexpected_body="Sports Arena TIF District Board")]),
        evidence,
        feed_paths_by_slug(repo),
    )
    assert not plan.accepted
    assert plan.rejected[0].reason.startswith("deferred:")
    assert "taxonomy overlap" in plan.rejected[0].reason


def test_unfiltered_target_feed_is_allowed_for_manual_taxonomy(evidence, repo):
    path = repo / "config" / "feeds" / "test-city-all.yml"
    path.write_text(
        "slug: test-city-all\n"
        "city: test-city-tx\n"
        "provider: granicus\n"
        "source:\n"
        "  feed_url: https://test.example/feed\n"
        'podcast_title: "Test City: All Meetings"\n'
        'podcast_author: "City of Test, TX"\n'
        'podcast_email: ""\n'
        'podcast_description: "Meetings."\n',
        encoding="utf-8",
    )
    evidence["existing_feeds"].append({"slug": "test-city-all"})
    plan = validate_proposals(
        RemedyOutput(proposals=[proposal(target_feeds=["test-city-all"])]),
        evidence,
        feed_paths_by_slug(repo),
    )
    assert len(plan.accepted) == 1


def test_new_historical_feed_is_marked_retired(evidence, repo):
    historical = {
        **evidence,
        "unexpected_findings": [
            {
                **evidence["unexpected_findings"][0],
                "count": 3,
                "episodes": [
                    {
                        "provider_guid": f"old-{index}",
                        "published": f"2020-05-{10 + index:02d}T18:00:00+00:00",
                        "title": "Historical meeting",
                        "body": "Council Special Meeting",
                    }
                    for index in range(3)
                ],
            }
        ],
    }
    decisions = BodyDecisions(
        proposals=[
            {
                "finding_id": "f0",
                "action": "new_feed",
                "new_feed_slug": "test-city-special-meetings",
                "new_feed_title": "Test City: Special Meetings",
                "new_feed_description": "Special meetings.",
                "rationale": "Three historical meetings.",
            }
        ]
    )
    resolved = _resolve_decisions(decisions, historical, _compact_evidence(historical))
    assert resolved.proposals[0].lifecycle_status == "retired"
    assert "latest observed meeting" in resolved.proposals[0].lifecycle_reason
    apply_remedy_plan(
        RemedyPlan(accepted=resolved.proposals),
        feed_paths=feed_paths_by_slug(repo),
        source_context=SourceContext.from_city(make_city("test-city-council", "City Council")),
        repo_root=repo,
    )
    created = yaml.safe_load(
        (repo / "config" / "feeds" / "test-city-special-meetings.yml").read_text(encoding="utf-8")
    )
    assert created["lifecycle"] == {
        "status": "retired",
        "reason": resolved.proposals[0].lifecycle_reason,
    }


def test_new_irregular_feed_is_marked_dormant():
    today = datetime.now(UTC).date()
    episodes = [
        {"published": (today - timedelta(days=900)).isoformat()},
        {"published": (today - timedelta(days=800)).isoformat()},
        {"published": (today - timedelta(days=200)).isoformat()},
    ]
    status, reason = _new_feed_lifecycle({"episodes": episodes})
    assert status == "dormant"
    assert "600-day gap" in reason


def test_model_cannot_supply_a_file_path():
    """The schema has no path field at all -- the strongest form of the guarantee."""
    assert "file_path" not in BodyProposal.model_fields
    with pytest.raises(ValidationError):
        BodyProposal(
            source_key="s",
            unexpected_body="b",
            action="union",
            target_feeds=["x"],
            rationale="r",
            file_path="../../evil.yml",
        )


# --- applier ------------------------------------------------------------------------------


def test_union_appends_to_the_resolved_feed_and_keeps_comments(evidence, repo):
    plan = RemedyPlan(accepted=[proposal()])
    modified = apply_remedy_plan(
        plan,
        feed_paths=feed_paths_by_slug(repo),
        source_context=SourceContext.from_city(make_city("test-city-council", "City Council")),
        repo_root=repo,
    )
    path = repo / "config" / "feeds" / "test-city-council.yml"
    assert modified == [path]
    text = path.read_text(encoding="utf-8")
    assert yaml.safe_load(text)["source"]["body_any"] == [
        "Work Session",
        "Council Special Meeting",
    ]
    assert "# Council reads the main view." in text


def test_single_uid_inclusion_pins_only_the_observed_guids(evidence, repo):
    plan = RemedyPlan(
        accepted=[
            proposal(
                unexpected_body="Council TIRZ",
                action="single_uid_inclusion",
                provider_guids=["guid-103"],
            )
        ]
    )
    apply_remedy_plan(
        plan,
        feed_paths=feed_paths_by_slug(repo),
        source_context=SourceContext.from_city(make_city("test-city-council", "City Council")),
        repo_root=repo,
    )
    data = yaml.safe_load(
        (repo / "config" / "feeds" / "test-city-council.yml").read_text(encoding="utf-8")
    )
    assert data["source"]["body_includes"] == [
        {"provider_guid": "guid-103", "body": "Council TIRZ"}
    ]


def test_apply_is_idempotent(evidence, repo):
    plan = RemedyPlan(accepted=[proposal()])
    context = SourceContext.from_city(make_city("test-city-council", "City Council"))
    paths = feed_paths_by_slug(repo)
    first = apply_remedy_plan(plan, feed_paths=paths, source_context=context, repo_root=repo)
    second = apply_remedy_plan(plan, feed_paths=paths, source_context=context, repo_root=repo)
    assert first and second == []
    data = yaml.safe_load(
        (repo / "config" / "feeds" / "test-city-council.yml").read_text(encoding="utf-8")
    )
    assert data["source"]["body_any"].count("Council Special Meeting") == 1


def test_new_feed_copies_the_sibling_transport_so_the_source_key_matches(evidence, repo):
    plan = RemedyPlan(
        accepted=[
            proposal(
                unexpected_body="Council TIRZ",
                action="new_feed",
                target_feeds=[],
                new_feed_slug="test-city-tirz-board",
                new_feed_title="Test City: TIRZ Board",
                new_feed_description="TIRZ Board meetings.",
            )
        ]
    )
    council = make_city("test-city-council", "City Council", body_any=["Work Session"])
    apply_remedy_plan(
        plan,
        feed_paths=feed_paths_by_slug(repo),
        source_context=SourceContext.from_city(council),
        repo_root=repo,
    )
    created = repo / "config" / "feeds" / "test-city-tirz-board.yml"
    data = yaml.safe_load(created.read_text(encoding="utf-8"))
    assert data["slug"] == "test-city-tirz-board"
    assert data["source"]["feed_url"] == "https://test.example/feed"
    # The sibling's selectors must not leak onto the new feed.
    assert data["source"]["body"] == "Council TIRZ"
    assert "body_any" not in data["source"]
    assert "Rationale:" in created.read_text(encoding="utf-8")


def test_apply_never_writes_outside_config_feeds(evidence, repo):
    """A rejected traversal slug produces no file anywhere."""
    plan = validate_proposals(
        RemedyOutput(
            proposals=[
                proposal(action="new_feed", new_feed_slug="../../../tmp/evil", target_feeds=[])
            ]
        ),
        evidence,
        feed_paths_by_slug(repo),
    )
    written = apply_remedy_plan(
        plan,
        feed_paths=feed_paths_by_slug(repo),
        source_context=SourceContext.from_city(make_city("test-city-council", "City Council")),
        repo_root=repo,
    )
    assert written == []
    assert sorted(p.name for p in (repo / "config" / "feeds").glob("*.yml")) == [
        "test-city-council.yml",
        "test-city-library-board.yml",
    ]


# --- classification -----------------------------------------------------------------------


def decision_payload(evidence):
    return {
        "proposals": [
            {
                "finding_id": f"f{i}",
                "action": "union",
                "target_feeds": ["test-city-council"],
                "rationale": "Council session",
            }
            for i, _ in enumerate(evidence["unexpected_findings"])
        ]
    }


class ReplyBackend:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.jobs = []

    def enqueue_batch(self, jobs):
        (job,) = jobs
        self.jobs.append(job)
        return [
            JobResult(
                task=job.task,
                recipe_hash=job.recipe_hash,
                output={"choices": [{"message": {"content": next(self.replies)}}]},
                model="gemini/gemini-3.6-flash",
            )
        ]


def test_classify_queues_on_the_interactive_lane_and_resolves_local_identifiers(evidence):
    payload = decision_payload(evidence)
    payload["proposals"][0].update(action="single_uid_inclusion", all_observed_episodes=True)
    backend = ReplyBackend([f"```json\n{json.dumps(payload)}\n```"])
    out = classify_unexpected_bodies(evidence, backend=backend)
    job = backend.jobs[0]
    policy = job.inputs["llm_policy"]
    # Queued on the interactive lane at priority 0 (#2249), never sent to a provider directly.
    assert policy.queue_only and not policy.require_direct
    assert policy.purpose == "interactive-classify" and policy.priority == 0
    assert job.inputs["structured_output"] == DECISION_CONTRACT
    assert job.inputs["max_tokens"] == 16_384
    assert job.inputs["max_tokens_mode"] == "route_max"
    assert out.proposals[0].source_key == evidence["source_key"]
    assert out.proposals[0].provider_guids == [
        e["provider_guid"] for e in evidence["unexpected_findings"][0]["episodes"]
    ]


def test_classify_fails_loud_on_length_truncation(evidence):
    class TruncatedBackend(ReplyBackend):
        def enqueue_batch(self, jobs):
            self.jobs.extend(jobs)
            job = jobs[0]
            return [
                JobResult(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    output={
                        "choices": [
                            {
                                "message": {"content": '{"proposals": ['},
                                "finish_reason": "length",
                            }
                        ]
                    },
                    model="gemini/gemini-3.6-flash",
                )
            ]

    backend = TruncatedBackend([])
    with pytest.raises(RemedyContextLimitError, match="context limit") as exc_info:
        classify_unexpected_bodies(evidence, backend=backend)
    assert len(backend.jobs) == 1
    assert "context limit" in safe_classification_error(exc_info.value)


def test_safe_classification_error_reports_context_limit_errors():
    from citypods.compute.llm import LLMDispatchTerminalError, LLMStructuredOutputError

    worker_err = LLMDispatchTerminalError(
        "failed", terminal_reason="provider_output_budget_exhausted"
    )
    assert "context limit" in safe_classification_error(worker_err)
    assert "output_budget_exhausted" in safe_classification_error(worker_err)

    struct_err = LLMStructuredOutputError(
        "failed", diagnostic={"stage": "json", "finish_reason": "length"}
    )
    assert "context limit" in safe_classification_error(struct_err)
    assert "finish_reason=length" in safe_classification_error(struct_err)


def test_classify_repairs_bad_json_and_evidence_ids_in_same_process(evidence):
    valid = decision_payload(evidence)
    for invalid in ("not json", json.dumps({"proposals": []})):
        backend = ReplyBackend([invalid, json.dumps(valid)])
        result = classify_unexpected_bodies(evidence, backend=backend)
        assert len(result.proposals) == len(evidence["unexpected_findings"])
        assert len(backend.jobs) == 2
        assert "Correct the response" in backend.jobs[-1].inputs["messages"][-1]["content"]


def test_classify_rejects_invented_episode_ids_after_one_repair(evidence):
    payload = decision_payload(evidence)
    payload["proposals"][0].update(action="single_uid_inclusion", episode_ids=["e99999"])
    backend = ReplyBackend([json.dumps(payload)] * 2)
    result = classify_unexpected_bodies(evidence, backend=backend)
    assert "Council Special Meeting" in result.unresolved
    assert len(backend.jobs) == 1


def test_classify_manual_review_preserves_a_reason_for_every_label(evidence):
    payload = {
        "proposals": [
            {"finding_id": f"f{i}", "action": "manual_review", "rationale": "Owner unclear"}
            for i in range(len(evidence["unexpected_findings"]))
        ]
    }
    result = classify_unexpected_bodies(evidence, backend=ReplyBackend([json.dumps(payload)]))
    assert not result.proposals
    assert len(result.unresolved) == len(evidence["unexpected_findings"])


def test_ensure_remedy_contract():
    model = ensure_remedy_contract()
    assert model is RemedyOutput
    assert ensure_remedy_contract() is RemedyOutput


def test_ensure_remedy_contract_rejects_conflict():
    class IncompatibleModel(BaseModel):
        foo: str

    with pytest.raises(ValueError, match="conflicting structured-output contract"):
        register_response_model(REMEDY_CONTRACT, IncompatibleModel)


def test_classify_does_not_call_backend_after_shared_deadline(evidence):
    backend = ReplyBackend([])
    with pytest.raises(TimeoutError):
        classify_unexpected_bodies(
            evidence, backend=backend, deadline_at=datetime(2020, 1, 1, tzinfo=UTC)
        )
    assert not backend.jobs


def test_wire_schema_accepts_partial_decisions_for_local_safe_review():
    # Conditional requirements are enforced after parsing. Gemini's structured schema validator
    # cannot express the cross-field rules reliably and used to reject a whole batch when one
    # proposal omitted a conditional field.
    decisions = BodyDecisions.model_validate(
        {
            "proposals": [
                {"finding_id": "f0", "action": "single_uid_inclusion", "rationale": "reason"},
                {"finding_id": "f1", "action": "new_feed", "rationale": "reason"},
            ]
        }
    )
    assert len(decisions.proposals) == 2


def test_remedy_models_exist_in_the_route_catalog():
    """An unqualified model name silently matches no route and defers every request."""
    from citypods.audit_remedy import REMEDY_MODELS
    from citypods.compute.llm_policy import ROUTE_CANDIDATES

    assert REMEDY_MODELS == ("gemini/gemini-helium", "gemini/gemini-4-hydrogen")
    assert set(REMEDY_MODELS) <= set(ROUTE_CANDIDATES)


# --- reporting ----------------------------------------------------------------------------


def test_report_lists_accepted_and_rejected(evidence, repo):
    remedy = RemedyOutput(proposals=[proposal(), proposal(unexpected_body="Not Observed")])
    plan = validate_proposals(remedy, evidence, feed_paths_by_slug(repo))
    table = format_remedy_markdown(plan, evidence)
    assert "Council Special Meeting" in table
    assert "**union**" in table
    assert "Rejected proposals" in table
    assert "was not observed" in table


def test_report_handles_a_fully_rejected_plan(evidence, repo):
    plan = validate_proposals(
        RemedyOutput(proposals=[proposal(unexpected_body="Not Observed")]),
        evidence,
        feed_paths_by_slug(repo),
    )
    assert "_(none accepted)_" in format_remedy_markdown(plan, evidence)


def test_report_escapes_model_text_that_could_break_a_markdown_table(evidence):
    plan = RemedyPlan(
        accepted=[
            proposal(
                unexpected_body="Special | Meeting\n[misleading](https://example.invalid)",
                target_feeds=["test-city-council|other"],
                rationale="line one\r\nline two | `not code`",
            )
        ],
        rejected=[
            # This bypasses validation deliberately: it exercises the reporting boundary itself.
            # A rejected model proposal may include any arbitrary string.
            RejectedProposal(
                proposal=proposal(unexpected_body="Rejected|\n[label](https://example.invalid)"),
                reason="bad | reason\nwith another line",
            )
        ],
    )
    table = format_remedy_markdown(plan, evidence)
    assert "Special \\| Meeting \\[misleading\\](https://example.invalid)" in table
    assert "test-city-council\\|other" in table
    assert "line one  line two \\| \\`not code\\`" in table
    assert "Rejected\\| \\[label\\](https://example.invalid)" in table
    assert "bad \\| reason with another line" in table


def test_feed_paths_by_slug_skips_templates(repo):
    (repo / "config" / "feeds" / "_template.yml").write_text("slug: example\n", encoding="utf-8")
    assert set(feed_paths_by_slug(repo)) == {
        "test-city-council",
        "test-city-library-board",
    }


def _big_evidence(episode_count: int) -> dict:
    return {
        "source_key": "test-source",
        "city": {"slug": "test-city", "name": "Test City"},
        "existing_feeds": [],
        "historical_archive": {"total_archived_count": 0, "known_archived_bodies": []},
        "unexpected_findings": [
            {
                "unexpected_body": "Special Meeting",
                "count": episode_count,
                "date_range": {"earliest": "2020-01-01", "latest": "2026-01-01"},
                "episodes": [
                    {
                        "provider_guid": f"guid-{i}",
                        "published": "2020-01-01",
                        "title": "A" * 200,  # padding so this fixture is realistically oversized
                        "body": "Special Meeting",
                    }
                    for i in range(episode_count)
                ],
            }
        ],
    }


def test_batches_preserve_all_full_evidence_and_bound_model_input():
    import copy

    evidence = _big_evidence(5000)
    evidence["unexpected_findings"] *= 30
    original = copy.deepcopy(evidence)
    batches = list(remedy_batches(evidence))
    assert sum(len(b["unexpected_findings"]) for b in batches) == 30
    assert evidence == original
    for batch in batches:
        compact = _compact_evidence(batch)
        assert estimate_tokens([{"content": json.dumps(compact)}]) <= EVIDENCE_TOKEN_BUDGET
        assert all(len(f["episode_samples"]) <= 6 for f in compact["unexpected_findings"])
        assert all(len(f["episodes"]) == 5000 for f in batch["unexpected_findings"])


def test_stable_body_selector_only_wildcards_recurring_dated_families():
    labels = [
        "Agenda Committee on 2018-10-24 2:30 PM",
        "Agenda Committee on 2018-10-17 2:30 PM",
    ]
    assert stable_body_selector(labels[0], labels) == "Agenda Committee on *"
    assert stable_body_selector(labels[0], labels[:1]) == labels[0]
    assert stable_body_selector("One-off on 2018-10-24 2:30 PM", [labels[0]]) == (
        "One-off on 2018-10-24 2:30 PM"
    )


def test_single_oversized_finding_is_reported_not_dropped(evidence):
    evidence["unexpected_findings"][0]["unexpected_body"] = "x" * 100000
    batches = list(remedy_batches(evidence))
    assert sum(len(b["unexpected_findings"]) for b in batches) == len(
        evidence["unexpected_findings"]
    )
    backend = ReplyBackend([])
    with pytest.raises(ValueError, match="budget"):
        classify_unexpected_bodies(batches[0], backend=backend)
    assert not backend.jobs


def test_recipe_changes_with_prompt_or_schema_version(evidence, monkeypatch):
    import citypods.audit_remedy as remedy

    before = evidence_recipe_hash(evidence)
    monkeypatch.setattr(remedy, "REMEDY_VERSION", "next-contract")
    assert evidence_recipe_hash(evidence) != before


def test_safe_diagnostics_do_not_echo_invalid_model_text():
    try:
        BodyDecisions.model_validate({"proposals": "secret-provider-text"})
    except ValidationError as exc:
        diagnostic = safe_classification_error(exc)
    assert "secret-provider-text" not in diagnostic
    assert "proposals" in diagnostic and "list_type" in diagnostic


def test_safe_diagnostics_mask_unknown_loc_parts():
    try:
        BodyDecisions.model_validate({"proposals": [{"secret_provider_key_xyz": "leaked-value"}]})
    except ValidationError as exc:
        diagnostic = safe_classification_error(exc)
    assert "secret_provider_key_xyz" not in diagnostic
    assert "leaked-value" not in diagnostic
    assert "<field>" in diagnostic
    assert "proposals" in diagnostic


# --- write_evidence_file ------------------------------------------------------------------


def test_write_evidence_file_writes_bundle_and_returns_count(repo):
    council = make_city("test-city-council", "City Council", body_any=["Work Session"])
    library = make_city("test-city-library-board", "Library Board")
    episodes = [
        make_episode("guid-101", "Special Meeting - Budget", "Council Special Meeting", 10),
    ]
    rows = collect_unexpected_bodies(episodes, {}, related_cities=[council, library])
    item = UnexpectedBodyEvidence(
        source_key="test-source",
        city=council,
        related_cities=[council, library],
        rows=rows,
        records={"guid-1": {"body": "City Council", "title": "Regular Meeting"}},
    )
    target_path = repo / "evidence" / "bundle.json"

    count = write_evidence_file([item], target_path, repo_root=repo)

    assert count == 1
    assert target_path.exists()
    payload = json.loads(target_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    datetime.fromisoformat(payload["collected_at"].replace("Z", "+00:00"))
    assert len(payload["sources"]) == 1
    assert payload["sources"][0]["source_key"] == "test-source"
    assert len(payload["digest"]) == 64


def test_write_evidence_file_creates_parent_directories(repo):
    item = UnexpectedBodyEvidence(
        source_key="test-source",
        city=make_city("test-city-council", "City Council"),
        related_cities=[],
        rows={},
        records={},
    )
    nested_path = repo / "deep" / "nested" / "dir" / "evidence.json"

    count = write_evidence_file([item], nested_path, repo_root=repo)

    assert count == 1
    assert nested_path.exists()


def test_write_evidence_file_empty_list(tmp_path):
    target_path = tmp_path / "empty_evidence.json"

    count = write_evidence_file([], target_path, repo_root=tmp_path)

    assert count == 0
    assert target_path.exists()
    payload = json.loads(target_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    datetime.fromisoformat(payload["collected_at"].replace("Z", "+00:00"))
    assert payload["sources"] == []
    assert isinstance(payload["digest"], str)
    assert len(payload["digest"]) == 64


# --- verify remedy mutations --------------------------------------------------------------


def test_verify_remedy_mutations_success(repo, monkeypatch):
    monkeypatch.setattr("citypods.config.load_city_configs", lambda path, registry: None)
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    )
    monkeypatch.setattr("subprocess.run", mock_run)

    success, message = verify_remedy_mutations(repo)

    assert success is True
    assert "Config load, Ruff lint/format, and the full pytest suite all passed." in message
    assert mock_run.call_count == 3


def test_verify_remedy_mutations_config_load_failure(repo, monkeypatch):
    def mock_load_city_configs(path, registry):
        raise ValueError("Invalid YAML in city feed")

    monkeypatch.setattr("citypods.config.load_city_configs", mock_load_city_configs)

    success, message = verify_remedy_mutations(repo)

    assert success is False
    assert "Feed config failed to load:" in message
    assert "Invalid YAML in city feed" in message


def test_verify_remedy_mutations_check_failed(repo, monkeypatch):
    monkeypatch.setattr("citypods.config.load_city_configs", lambda path, registry: None)
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["ruff", "check", "."], returncode=1, stdout="ruff error", stderr=""
        )
    )
    monkeypatch.setattr("subprocess.run", mock_run)

    success, message = verify_remedy_mutations(repo)

    assert success is False
    assert "Ruff lint failed:" in message
    assert "ruff error" in message


def test_verify_remedy_mutations_timeout_or_oserror(repo, monkeypatch):
    monkeypatch.setattr("citypods.config.load_city_configs", lambda path, registry: None)
    monkeypatch.setattr(
        "subprocess.run", MagicMock(side_effect=subprocess.TimeoutExpired(cmd="pytest", timeout=5))
    )

    success, message = verify_remedy_mutations(repo)

    assert success is False
    assert "Ruff lint could not finish (TimeoutExpired)" in message


def test_tif_aggregate_policy_is_in_compact_evidence(repo):
    city = make_city("test-city-council", "Council")
    city.extra["remedy_policy"] = {"aggregate_family": "tif"}
    evidence = gather_unexpected_body_evidence("source", "test-city-tx", {}, [city], {}, repo)
    assert _compact_evidence(evidence)["existing_feeds"][0]["remedy_policy"] == {
        "aggregate_family": "tif"
    }


@pytest.mark.parametrize(
    "label,action,target,title,accepted,reason",
    [
        ("New District TIF Board", "new_feed", [], "New District", False, "forbids district"),
        ("Downtown Connection Board", "new_feed", [], "Downtown", False, "forbids district"),
        ("New District TIF Board", "union", ["council"], "", False, "requires the owning"),
        ("New District TIF Board", "union", ["tif"], "", True, ""),
        ("Multifamily Housing Board", "new_feed", [], "Housing", True, ""),
        ("Public Improvement District", "union", ["tif"], "", False, "manual identity"),
        ("Downtown Connection Board", "union", ["tif"], "", False, "manual identity"),
        ("New District TIF Board", "union", ["tif", "council"], "", False, "requires"),
        ("New District TIF Board", "single_uid_inclusion", ["council"], "", False, "requires"),
        ("Unknown Board", "new_feed", [], "Dallas TIF District Board", False, "forbids"),
    ],
)
def test_tif_policy_holds_wrong_owners_and_district_recreation(
    tmp_path, label, action, target, title, accepted, reason
):
    aggregate = tmp_path / "tif.yml"
    aggregate.write_text(
        "source:\n  body: 'TIF *'\nremedy_policy:\n  aggregate_family: tif\n"
        "  member_names: [Downtown Connection]\n"
    )
    council = tmp_path / "council.yml"
    council.write_text("source:\n  body: Council\n")
    count = 1 if action == "single_uid_inclusion" else 3
    evidence = {
        "source_key": "test-source",
        "existing_feeds": [{"slug": "tif"}, {"slug": "council"}],
        "unexpected_findings": [
            {
                "unexpected_body": label,
                "count": count,
                "episodes": [{"provider_guid": "observed"}],
            }
        ],
    }
    proposal = BodyProposal(
        source_key="test-source",
        unexpected_body=label,
        action=action,
        target_feeds=target,
        provider_guids=["observed"],
        new_feed_slug="new-board",
        new_feed_title=title,
        new_feed_description="Public board recordings",
        rationale="Proposed from observed evidence",
    )
    plan = validate_proposals(
        RemedyOutput(proposals=[proposal]), evidence, {"tif": aggregate, "council": council}
    )
    assert bool(plan.accepted) is accepted
    if not accepted:
        assert reason in plan.rejected[0].reason


@pytest.mark.parametrize(
    "family,label,identity,accepted",
    [
        ("pid", "PID 7 Board", "PID 7 Board", True),
        ("pid", "PID 8 Board", "PID 7 Board", False),
        ("pid", "Rapid Planning Board", "PID 7 Board", False),
        ("bond", "2027 Bond Committee", "2024 Bond Committee", False),
        ("bond", "Council Bond Briefing", "Bond Committee", False),
        ("charter", "2024 Charter Review Committee", "2024 Charter Review Committee", True),
        ("charter", "Charter School Promotion", "Charter Review Committee", False),
        ("redistricting", "Redistricting Committee", "Redistricting Committee", True),
        ("redistricting", "Council Redistricting Hearing", "Redistricting Committee", False),
        ("public_input", "Neighborhood Public Meeting", "Neighborhood Public Meeting", True),
        ("public_input", "Neighborhood Project", "Neighborhood Public Meeting", False),
        ("public_input", "Town Hall Staff Training", "Town Hall", False),
        ("public_briefings", "News Conference", "News Conference", True),
        ("public_briefings", "Press Conference Announcement", "Press Conference", False),
        ("public_briefings", "Municipal TV Show", "News Conference", False),
        ("tif", "Council Briefing on TIF", "TIF Board", False),
        ("tif", "TIF Staff Training", "TIF Board", False),
        ("tif", "TIF Press Conference", "TIF Board", False),
        ("tif", "Tax Incremental Housing Board", "TIF Board", False),
        ("tif", "Reinvestment Zoneless Board", "TIF Board", False),
        ("tif", "Joint City Center Board", "Joint City Center Board", True),
        (None, "Housing Finance Corporation", "Housing Finance Corporation", True),
        (
            None,
            "Housing Finance Corporation Housing Finance Corporation",
            "Housing Finance Corporation",
            True,
        ),
        (None, "Council Housing Finance Briefing", "Housing Finance Corporation", False),
        (None, "Capital Improvements Transportation", "Capital Improvements Water", False),
    ],
)
def test_policy_ownership_requires_reviewed_identity(tmp_path, family, label, identity, accepted):
    from citypods.audit_remedy import _aggregate_policy_reason, _target_feed_is_compatible

    policy = {"identity_names": [identity], "member_names": [identity]}
    if family:
        policy["aggregate_family"] = family
    path = tmp_path / "owner.yml"
    path.write_text(yaml.safe_dump({"remedy_policy": policy}))
    proposal = BodyProposal(
        source_key="source",
        unexpected_body=label,
        action="union",
        target_feeds=["owner"],
        rationale="Evidence-backed identity",
    )
    assert _target_feed_is_compatible(label, path) is accepted
    assert bool(_aggregate_policy_reason(proposal, {"owner"}, {"owner": path})) is not accepted


@pytest.mark.parametrize(
    "family,label",
    [
        ("pid", "New PID 20 Board"),
        ("bond", "2030 Bond Committee"),
        ("charter", "2030 Charter Review Commission"),
        ("redistricting", "2030 Redistricting Commission"),
        ("public_input", "Bridge Project Town Hall"),
        ("public_input", "Bridge Project Public Hearing"),
        ("public_briefings", "Municipal News Conference"),
        ("public_briefings", "Municipal Public Briefing"),
        (None, "Housing Finance Corporation"),
    ],
)
def test_family_and_named_body_policy_holds_recreation_and_wrong_owner(tmp_path, family, label):
    from citypods.audit_remedy import _aggregate_policy_reason

    policy = {"identity_names": ["Housing Finance Corporation"]}
    if family:
        policy["aggregate_family"] = family
    path = tmp_path / "owner.yml"
    path.write_text(yaml.safe_dump({"remedy_policy": policy}))
    proposal = BodyProposal(
        source_key="source",
        unexpected_body=label,
        action="new_feed",
        new_feed_slug="new-feed",
        new_feed_title=label,
        rationale="Evidence-backed identity",
    )
    paths = {"owner": path}
    assert "forbids" in _aggregate_policy_reason(proposal, {"owner"}, paths)
    proposal.action = "union"
    proposal.target_feeds = ["council"]
    assert "requires the owning" in _aggregate_policy_reason(proposal, {"owner"}, paths)
    # A policy on another source cannot establish ownership or suppress a distinct feed.
    assert not _aggregate_policy_reason(proposal, {"council"}, paths)


def test_policy_topic_and_member_clues_cannot_approve_unknown_owner(tmp_path):
    from citypods.audit_remedy import _aggregate_policy_reason

    path = tmp_path / "owner.yml"
    path.write_text(
        "remedy_policy:\n  aggregate_family: public_input\n"
        "  identity_names: [Public Input Meeting]\n  member_names: [Bridge Project]\n"
    )
    proposal = BodyProposal(
        source_key="source",
        unexpected_body="Bridge Project",
        action="union",
        target_feeds=["owner"],
        rationale="Topic is not identity evidence",
    )
    assert "manual identity" in _aggregate_policy_reason(proposal, {"owner"}, {"owner": path})


def test_exact_identity_can_hold_extended_label_without_approving_it(tmp_path):
    from citypods.audit_remedy import _aggregate_policy_reason, _target_feed_is_compatible

    path = tmp_path / "owner.yml"
    path.write_text("remedy_policy:\n  identity_names: [Housing Finance Corporation]\n")
    label = "2026 Housing Finance Corporation Special Meeting"
    proposal = BodyProposal(
        source_key="source",
        unexpected_body=label,
        action="new_feed",
        new_feed_slug="new-corporation",
        new_feed_title=label,
        rationale="An extended label needs identity evidence",
    )
    assert "forbids" in _aggregate_policy_reason(proposal, {"owner"}, {"owner": path})
    assert not _target_feed_is_compatible(label, path)


def test_exact_body_selectors_remain_in_remedy_evidence_without_transport_inheritance(repo):
    city = make_city("test-city-council", None, body_exact=["UDC Advisory Committee"])
    evidence = gather_unexpected_body_evidence("source", "test-city-tx", {}, [city], {}, repo)
    assert evidence["existing_feeds"][0]["body_exact"] == ["UDC Advisory Committee"]
    assert _compact_evidence(evidence)["existing_feeds"][0]["body_exact"] == [
        "UDC Advisory Committee"
    ]
    # Typed selector objects never enter JSON model evidence.
    json.dumps(_compact_evidence(evidence))
    assert SourceContext.from_city(city).transport == {"feed_url": "https://test.example/feed"}


def test_redundant_exact_label_union_does_not_broaden_the_feed(repo):
    path = repo / "config/feeds/test-city-council.yml"
    before = (
        "slug: test-city-council\nsource:\n  feed_url: https://test.example/feed\n"
        "  body_exact:\n    - UDC Advisory Committee\n"
    )
    path.write_text(before)
    proposal = BodyProposal(
        source_key="source",
        unexpected_body="udc advisory committee",
        action="union",
        target_feeds=["test-city-council"],
        rationale="Already covered exact identity",
    )
    plan = RemedyPlan(accepted=[proposal])
    assert (
        apply_remedy_plan(
            plan,
            feed_paths={"test-city-council": path},
            source_context=SourceContext.from_city(make_city("test-city-council", None)),
            repo_root=repo,
        )
        == []
    )
    assert path.read_text() == before


def test_unexpected_body_audit_distinguishes_exact_committee_and_open_house():
    city = make_city("test-city-udc", None, body_exact=["UDC Advisory Committee"])
    committee = make_episode("committee", "UDC Advisory Committee", "UDC Advisory Committee", 1)
    public_input = make_episode(
        "open-house", "UDC Advisory Committee Open House", "UDC Advisory Committee Open House", 2
    )
    unexpected = collect_unexpected_bodies([committee, public_input], {}, related_cities=[city])
    assert {ep.guid for row in unexpected.values() for ep in row["episodes"]} == {"open-house"}


@pytest.fixture
def overlapping_policy_paths(tmp_path):
    policies = {
        "udc": {"identity_names": ["UDC Advisory Committee"]},
        "public-input": {
            "aggregate_family": "public_input",
            "identity_names": ["UDC Advisory Committee Open House"],
        },
    }
    paths = {}
    for slug, policy in policies.items():
        path = tmp_path / f"{slug}.yml"
        path.write_text(yaml.safe_dump({"remedy_policy": policy}))
        paths[slug] = path
    return paths


@pytest.mark.parametrize("action", ["union", "single_uid_inclusion"])
def test_exact_reviewed_owner_overrides_other_policy_holding_clue(overlapping_policy_paths, action):
    from citypods.audit_remedy import _aggregate_policy_reason

    paths = overlapping_policy_paths
    proposal = BodyProposal(
        source_key="source",
        unexpected_body="UDC Advisory Committee Open House",
        action=action,
        target_feeds=["public-input"],
        provider_guids=["open-house"],
        rationale="Reviewed public-input proceeding identity",
    )
    assert not _aggregate_policy_reason(proposal, set(paths), paths)
    proposal.target_feeds = ["udc"]
    assert "requires the owning" in _aggregate_policy_reason(proposal, set(paths), paths)
    proposal.target_feeds = ["udc", "public-input"]
    assert "requires the owning" in _aggregate_policy_reason(proposal, set(paths), paths)


def test_overlapping_holding_clues_still_hold_unknown_identity_and_duplicate_feed(
    overlapping_policy_paths,
):
    from citypods.audit_remedy import _aggregate_policy_reason

    paths = overlapping_policy_paths
    proposal = BodyProposal(
        source_key="source",
        unexpected_body="UDC Advisory Committee Open House 2027",
        action="union",
        target_feeds=["public-input"],
        rationale="Unreviewed suffix remains evidence-first",
    )
    assert _aggregate_policy_reason(proposal, set(paths), paths)
    proposal.action = "new_feed"
    proposal.unexpected_body = "UDC Advisory Committee Open House"
    proposal.new_feed_slug = "duplicate-open-house"
    proposal.new_feed_title = proposal.unexpected_body
    assert "forbids" in _aggregate_policy_reason(proposal, set(paths), paths)


def test_joint_exact_owners_require_all_reviewed_subscriptions(overlapping_policy_paths):
    from citypods.audit_remedy import _aggregate_policy_reason

    paths = overlapping_policy_paths
    joint = "Joint Council and Planning Commission Meeting"
    for path in paths.values():
        path.write_text(yaml.safe_dump({"remedy_policy": {"identity_names": [joint]}}))
    proposal = BodyProposal(
        source_key="source",
        unexpected_body=joint,
        action="union",
        target_feeds=list(paths),
        rationale="Both subscriptions were explicitly reviewed for this joint label",
    )
    assert not _aggregate_policy_reason(proposal, set(paths), paths)
    proposal.target_feeds = ["udc"]
    assert "requires the owning" in _aggregate_policy_reason(proposal, set(paths), paths)


def test_p3_initial_agreement_yields_pr_candidate_only_after_validation():
    votes = p3_votes()
    common = dict(
        finding_id="finding-1",
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        initial_votes=votes,
        initial_validators={_m(vote.route_id): True for vote in votes},
        admitted_models={_m(vote.route_id) for vote in votes},
    )
    result = build_p3_review_decision(**common)
    assert result.disposition == "pr_candidate"
    assert result.validator_passed is True
    assert result.adjudication is None

    failed = build_p3_review_decision(
        **{
            **common,
            "initial_validators": {_m(votes[0].route_id): True, _m(votes[1].route_id): False},
        }
    )
    assert failed.disposition == "issue_candidate"
    assert failed.validator_passed is False


def test_p3_initial_disagreement_holds_without_adjudication_then_uses_exact_agreement():
    votes = p3_votes(glm_feeds=["test-city-library-board"])
    admitted = {_m(vote.route_id) for vote in votes} | {
        "deepseek/deepseek-v4.1-flash",
        "gemini/gemini-decision-1",
    }
    validators = {_m(vote.route_id): True for vote in votes}
    common = dict(
        finding_id="finding-1",
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        initial_votes=votes,
        initial_validators=validators,
        admitted_models=admitted,
    )
    held = build_p3_review_decision(**common)
    assert held.disposition == "policy_hold"

    adjudication = P3Adjudication(
        deepseek=p3_vote(
            "beatapi_deepseek_v4_1_flash_free", target_feeds=["test-city-library-board"]
        ),
        jev_route_id="gemini_decision_1_primary",
        jev_upstream_model="gemini-decision-1",
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        response_hash="b" * 64,
        choice="B",
        supported_a=0.2,
        supported_b=0.9,
    )
    result = build_p3_review_decision(
        **common,
        adjudication=adjudication,
        adjudication_validator_passed=True,
    )
    assert result.disposition == "pr_candidate"
    assert result.validator_passed is True


def test_p3_adjudication_mismatch_or_abstention_becomes_manual_issue():
    votes = p3_votes(glm_feeds=["test-city-library-board"])
    admitted = {_m(vote.route_id) for vote in votes} | {
        "deepseek/deepseek-v4.1-flash",
        "gemini/gemini-decision-1",
    }
    common = dict(
        finding_id="finding-1",
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        initial_votes=votes,
        initial_validators={_m(vote.route_id): True for vote in votes},
        admitted_models=admitted,
    )
    abstain = P3Adjudication(
        deepseek=None,
        jev_route_id="gemini_decision_1_primary",
        jev_upstream_model="gemini-decision-1",
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        response_hash="b" * 64,
        choice="C",
        supported_a=0.1,
        supported_b=0.1,
    )
    result = build_p3_review_decision(
        **common, adjudication=abstain, adjudication_validator_passed=False
    )
    assert result.disposition == "issue_candidate"

    mismatch = P3Adjudication(
        **{
            **abstain.model_dump(),
            "deepseek": p3_vote("beatapi_deepseek_v4_1_flash_free"),
            "choice": "B",
        }
    )
    result = build_p3_review_decision(
        **common, adjudication=mismatch, adjudication_validator_passed=True
    )
    assert result.disposition == "issue_candidate"


def test_p3_route_admission_and_hash_mismatches_fail_closed():
    votes = p3_votes()
    result = build_p3_review_decision(
        finding_id="finding-1",
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        initial_votes=votes,
        initial_validators={_m(vote.route_id): True for vote in votes},
    )
    assert result.disposition == "policy_hold"
    assert result.validator_passed is False

    votes[0].response_hash = "bad"
    with pytest.raises(ValueError, match="response hash"):
        build_p3_review_decision(
            finding_id="finding-1",
            evidence_hash="e" * 64,
            policy_hash="f" * 64,
            initial_votes=votes,
            initial_validators={_m(vote.route_id): True for vote in votes},
            admitted_models={_m(vote.route_id) for vote in votes},
        )


def test_p3_manual_issue_contains_per_feed_and_overall_checkboxes():
    decision = P3ReviewDecision(
        finding_id="finding-1",
        evidence_hash="e" * 64,
        policy_hash="f" * 64,
        initial_votes=p3_votes(),
        validator_passed=False,
        disposition="issue_candidate",
        reason="The adjudicators disagree.",
    )
    body = format_p3_manual_issue(
        decision,
        candidate_feeds=[
            ("test-city-council", "Test City Council"),
            ("test-city-library-board", "<b>Library</b>"),
            ("test-city-council", "Duplicate is removed"),
        ],
        evidence_markdown='## Evidence\n\nQuoted "text" & <markup>.',
    )
    assert body.count("Include `") == 2
    assert body.count("Exclude `") == 2
    assert "Possible / hold" not in body
    assert "No feed assignment" in body
    assert "Hold for future evidence" in body
    assert "&lt;b&gt;Library&lt;/b&gt;" in body
    assert '<pre>## Evidence\n\nQuoted "text" &amp; &lt;markup&gt;.</pre>' in body

    with pytest.raises(ValueError, match="invalid candidate feed slug"):
        format_p3_manual_issue(
            decision,
            candidate_feeds=[("../unsafe", "bad")],
            evidence_markdown="Evidence",
        )


# --- spelling-variant reconciliation and the post-apply audit check ---------------------------


def test_spelling_variant_of_an_accepted_union_is_routed_to_the_same_feed():
    accepted = [proposal(unexpected_body="Joint Education Task Force")]
    out = reconcile_spelling_variants(
        accepted,
        [("test-source", "Joint Education Taskforce"), ("test-source", "Unrelated Panel")],
    )
    assert [(p.unexpected_body, p.action, p.target_feeds) for p in out] == [
        ("Joint Education Taskforce", "union", ["test-city-council"])
    ]


def test_spelling_variant_of_a_new_feed_targets_the_new_slug():
    accepted = [
        proposal(
            unexpected_body="Joint Education Task Force",
            action="new_feed",
            target_feeds=[],
            new_feed_slug="test-city-joint-education",
            new_feed_title="t",
            new_feed_description="d",
        )
    ]
    out = reconcile_spelling_variants(accepted, [("test-source", "Joint Education Taskforce")])
    assert out[0].target_feeds == ["test-city-joint-education"]


def test_one_off_pins_and_other_sources_are_never_generalized():
    pinned = proposal(
        unexpected_body="Joint Education Task Force",
        action="single_uid_inclusion",
        provider_guids=["g1"],
    )
    assert (
        reconcile_spelling_variants([pinned], [("test-source", "Joint Education Taskforce")]) == []
    )
    union = proposal(unexpected_body="Joint Education Task Force")
    assert (
        reconcile_spelling_variants([union], [("other-source", "Joint Education Taskforce")]) == []
    )


def _bundle_for(repo, labels):
    from citypods.records import source_key

    council = make_city("test-city-council", "City Council", body_any=["Work Session"])
    return {
        "source_key": source_key(council),
        "unexpected_findings": [
            {
                "unexpected_body": label,
                "episodes": [
                    {
                        "provider_guid": f"g-{i}",
                        "published": "2026-05-10T18:00:00+00:00",
                        "title": label,
                        "body": label,
                    }
                ],
            }
            for i, label in enumerate(labels)
        ],
    }


def test_unmatched_after_apply_reports_only_what_the_edited_config_still_misses(
    evidence, repo, monkeypatch
):
    monkeypatch.setattr("citypods.config.validate_city_sources", lambda *a, **k: None)
    bundle = _bundle_for(repo, ["Council Special Meeting", "Council TIRZ"])
    assert unmatched_after_apply([bundle], repo)[bundle["source_key"]] == [
        "Council Special Meeting",
        "Council TIRZ",
    ]
    apply_remedy_plan(
        RemedyPlan(accepted=[proposal()]),
        feed_paths=feed_paths_by_slug(repo),
        source_context=SourceContext.from_city(make_city("test-city-council", "City Council")),
        repo_root=repo,
    )
    assert unmatched_after_apply([bundle], repo)[bundle["source_key"]] == ["Council TIRZ"]


def test_unmatched_after_apply_skips_a_source_it_cannot_resolve(repo, monkeypatch):
    monkeypatch.setattr("citypods.config.validate_city_sources", lambda *a, **k: None)
    assert unmatched_after_apply([{"source_key": "nope", "unexpected_findings": []}], repo) == {}


# --- evidence, lifecycle impact and routing regression rows ----------------------------------


def test_proposal_evidence_is_derived_from_the_audit_rows_not_the_rationale(evidence):
    text = proposal_evidence(proposal(rationale="made up"), evidence)
    assert "2 row(s)" in text and "2026-05-10..2026-05-15" in text and "guid-101" in text
    assert "made up" not in text
    assert "none found" in proposal_evidence(proposal(unexpected_body="Nope"), evidence)


def test_report_shows_local_evidence_next_to_the_rationale(evidence, repo):
    plan = RemedyPlan(accepted=[proposal()])
    assert "evidence: 2 row(s)" in format_remedy_markdown(plan, evidence)


def _make_feed_dormant(repo):
    path = repo / "config" / "feeds" / "test-city-council.yml"
    path.write_text(
        path.read_text(encoding="utf-8") + "lifecycle:\n  status: dormant\n  reason: quiet\n",
        encoding="utf-8",
    )


def test_recent_row_on_a_dormant_feed_is_flagged(evidence, repo):
    _make_feed_dormant(repo)
    bundle = {**evidence, "source_key": "test-source"}
    lines = lifecycle_impacts(
        [proposal()], [bundle], feed_paths_by_slug(repo), now=datetime(2026, 6, 1, tzinfo=UTC)
    )
    assert len(lines) == 1 and "dormant" in lines[0] and "test-city-council" in lines[0]


def test_old_rows_or_active_feeds_are_not_flagged(evidence, repo):
    bundle = {**evidence, "source_key": "test-source"}
    paths = feed_paths_by_slug(repo)
    assert (
        lifecycle_impacts([proposal()], [bundle], paths, now=datetime(2026, 6, 1, tzinfo=UTC)) == []
    )
    _make_feed_dormant(repo)
    assert (
        lifecycle_impacts([proposal()], [bundle], paths, now=datetime(2030, 1, 1, tzinfo=UTC)) == []
    )


def test_routing_rows_cover_each_action_and_append_idempotently(tmp_path):
    rows = routing_regression_rows(
        [
            proposal(),
            proposal(
                unexpected_body="Council TIRZ",
                action="single_uid_inclusion",
                provider_guids=["guid-103"],
            ),
            proposal(
                unexpected_body="Joint Panel",
                action="new_feed",
                target_feeds=[],
                new_feed_slug="test-city-joint-panel",
            ),
        ]
    )
    assert rows == [
        {"label": "Council Special Meeting", "feed": "test-city-council"},
        {"label": "Council TIRZ", "feed": "test-city-council", "guid": "guid-103"},
        {"label": "Joint Panel", "feed": "test-city-joint-panel"},
    ]
    path = tmp_path / "t" / "rows.jsonl"
    assert append_routing_regressions(rows, path) is True
    assert append_routing_regressions(rows, path) is False
    assert len(path.read_text(encoding="utf-8").splitlines()) == 3


def _dated_evidence(repo):
    """Two dated labels of one family plus an unrelated one-off single."""
    council = make_city("test-city-council", "City Council")
    episodes = [
        make_episode("guid-201", "Planning S1", "Planning Commission on 2026-01-05", 5),
        make_episode("guid-202", "Planning S2", "Planning Commission on 2026-02-05", 6),
        make_episode("guid-203", "Promo", "Zoning Promo", 7),
    ]
    rows = collect_unexpected_bodies(episodes, {}, related_cities=[council])
    return gather_unexpected_body_evidence(
        source_key="test-source",
        city_slug="test-city-tx",
        unexpected_rows=rows,
        related_cities=[council],
        records={},
        repo_root=repo,
    )


def test_compact_evidence_exposes_family_counts(repo):
    compact = _compact_evidence(_dated_evidence(repo))
    by_label = {f["label"]: f for f in compact["unexpected_findings"]}
    first = by_label["Planning Commission on 2026-01-05"]
    second = by_label["Planning Commission on 2026-02-05"]
    assert first["family_key"] == second["family_key"]
    assert first["family_episode_count"] == 2
    assert first["family_label_count"] == 2
    assert by_label["Zoning Promo"]["family_episode_count"] == 1


def test_compact_feed_entry_keeps_catch_all_intent():
    catch_all = _compact_feed_entry(
        {
            "slug": "test-city-all",
            "podcast_title": "Everything",
            "podcast_description": "All meetings in one feed.",
            "body": None,
            "body_any": [],
            "body_exact": [],
            "body_includes": [],
            "remedy_policy": {},
        }
    )
    assert catch_all["is_catch_all"] is True
    assert catch_all["selector_count"] == 0
    assert catch_all["podcast_description"] == "All meetings in one feed."
    specific = _compact_feed_entry(
        {
            "slug": "test-city-council",
            "podcast_title": "Council",
            "podcast_description": "Council meetings.",
            "body": "City Council",
            "body_any": [],
            "body_exact": [],
            "body_includes": [{"provider_guid": "g", "body": "Special"}],
            "remedy_policy": {},
        }
    )
    assert specific["is_catch_all"] is False
    assert specific["selector_count"] == 1
    assert specific["body_includes_count"] == 1
    assert specific["body_includes_sample"] == ["Special"]


def test_gather_and_compact_keep_duration_description_url(repo):
    council = make_city("test-city-council", "City Council")
    episode = Episode(
        guid="guid-301",
        title="Budget Hearing",
        published=datetime(2026, 5, 9, 18, 0, tzinfo=UTC),
        body="Budget Workshop",
        video_url="https://test.example/guid-301",
        duration=3600,
        description="Annual budget hearing covering parks and roads.",
    )
    rows = collect_unexpected_bodies([episode], {}, related_cities=[council])
    full = gather_unexpected_body_evidence(
        source_key="test-source",
        city_slug="test-city-tx",
        unexpected_rows=rows,
        related_cities=[council],
        records={},
        repo_root=repo,
    )
    stored = full["unexpected_findings"][0]["episodes"][0]
    assert stored["duration_seconds"] == 3600
    assert stored["description"] == "Annual budget hearing covering parks and roads."
    assert stored["video_url"] == "https://test.example/guid-301"
    sample = _compact_evidence(full)["unexpected_findings"][0]["episode_samples"][0]
    assert sample["duration_seconds"] == 3600
    assert sample["description"] == "Annual budget hearing covering parks and roads."
    assert sample["has_video_url"] is True


def test_compact_evidence_signals_joint_overlap_and_negative_memory(evidence):
    compact = _compact_evidence(evidence)
    by_label = {f["label"]: f for f in compact["unexpected_findings"]}
    finding = by_label["Council Special Meeting"]
    assert "test-city-council" in finding["token_overlap_slugs"]
    assert "test-city-library-board" in finding["no_overlap_slugs"]
    assert "test-city-council" not in finding["no_overlap_slugs"]


def test_batches_prioritize_recurring_families_first():
    def finding(label, count):
        return {
            "unexpected_body": label,
            "count": count,
            "date_range": {},
            "episodes": [
                {"provider_guid": f"{label}-{i}", "published": "", "title": label}
                for i in range(count)
            ],
            "existing_one_off_labels": [],
        }

    evidence_bundle = {
        "source_key": "test-source",
        "city": {},
        "existing_feeds": [],
        "unexpected_findings": [
            finding("Zoning Promo", 1),
            finding("Planning Commission on 2026-01-05", 1),
            finding("Planning Commission on 2026-02-05", 1),
        ],
    }
    batches = list(remedy_batches(evidence_bundle))
    assert len(batches) == 1
    labels = [f["unexpected_body"] for f in batches[0]["unexpected_findings"]]
    assert labels[-1] == "Zoning Promo"
    assert set(labels[:2]) == {
        "Planning Commission on 2026-01-05",
        "Planning Commission on 2026-02-05",
    }


def test_format_remedy_markdown_renders_rejected_and_deferred_once(evidence):
    plan = RemedyPlan(
        accepted=[proposal()],
        rejected=[
            RejectedProposal(proposal=proposal(), reason="union needs a target"),
            RejectedProposal(
                proposal=proposal(unexpected_body="Council TIRZ"),
                reason="deferred: not enough meetings",
            ),
        ],
    )
    markdown = format_remedy_markdown(plan, evidence)
    assert markdown.count("<details><summary>Rejected proposals</summary>") == 1
    assert markdown.count("<details><summary>Deferred proposals</summary>") == 1
    assert "union needs a target" in markdown
    assert "deferred: not enough meetings" in markdown


def test_proposal_evidence_reports_family_size(evidence):
    assert "family:" in proposal_evidence(proposal(), evidence)


def test_pr_summary_checklist_is_tiered():
    import importlib.util

    path = "scripts/remedy_unexpected_bodies.py"
    spec = importlib.util.spec_from_file_location("remedy_unexpected_bodies", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    summary = module._pr_summary("3208", 13, 31, [])
    tier1 = summary.index("Tier 1")
    tier2 = summary.index("Tier 2")
    assert tier1 < tier2
    assert "row count, date range and GUIDs" in summary[tier1:tier2]
    assert "`body_any` title rule" in summary[tier1:tier2]
    assert "prior maintainer disposition" in summary[tier1:tier2]
    assert "union" not in summary[tier1:tier2]
    assert "sensible slug, title and lifecycle" in summary[tier2:]


def _write_disposition(repo, entries):
    (repo / "config" / "remedy_dispositions.yml").write_text(
        yaml.safe_dump({"version": 1, "dispositions": entries}), encoding="utf-8"
    )


def test_validate_proposals_rejects_blocking_recorded_disposition(evidence, repo):
    _write_disposition(
        repo,
        [
            {
                "source_key": "test-source",
                "body": "Council Special Meeting",
                "disposition": "excluded",
                "decided_at": "2026-12-21",
                "rationale": "Not a public meeting",
                "approval_ref": "https://example.test/pr/1",
            }
        ],
    )
    output = RemedyOutput(proposals=[proposal()], model="test-model")
    plan = validate_proposals(output, evidence, feed_paths_by_slug(repo), load_dispositions(repo))
    assert plan.accepted == []
    assert plan.rejected[0].reason.startswith("prior maintainer disposition on 2026-12-21")
    assert "excluded" in plan.rejected[0].reason
    assert "Not a public meeting" in plan.rejected[0].reason


def test_newer_assigned_disposition_allows_proposal_and_evidence_shows_history(repo):
    _write_disposition(
        repo,
        [
            {
                "source_key": "test-source",
                "body": "Council Special Meeting",
                "disposition": "not_pursued",
                "decided_at": "2026-10-07",
                "rationale": "Old decision",
                "approval_ref": "review/evidence/old.csv",
            },
            {
                "source_key": "test-source",
                "body": "Council Special Meeting",
                "disposition": "assigned",
                "decided_at": "2026-12-21",
                "rationale": "New evidence",
                "approval_ref": "https://example.test/pr/2",
            },
        ],
    )
    council = make_city("test-city-council", "City Council", body_any=["Work Session"])
    library = make_city("test-city-library-board", "Library Board")
    episodes = [
        make_episode("guid-101", "Special Meeting - Budget", "Council Special Meeting", 10),
    ]
    rows = collect_unexpected_bodies(episodes, {}, related_cities=[council, library])
    evidence = gather_unexpected_body_evidence(
        source_key="test-source",
        city_slug="test-city-tx",
        unexpected_rows=rows,
        related_cities=[council, library],
        records={},
        repo_root=repo,
    )
    finding = next(
        item
        for item in evidence["unexpected_findings"]
        if item["unexpected_body"] == "Council Special Meeting"
    )
    assert [entry["disposition"] for entry in finding["recorded_dispositions"]] == [
        "not_pursued",
        "assigned",
    ]
    compact = _compact_evidence(evidence)
    compact_finding = next(
        item
        for item in compact["unexpected_findings"]
        if item["label"] == "Council Special Meeting"
    )
    assert compact_finding["recorded_dispositions"][1]["decided_at"] == "2026-12-21"
    assert "prior disposition(s): not_pursued (2026-10-07), assigned (2026-12-21)" in (
        proposal_evidence(proposal(), evidence)
    )
    output = RemedyOutput(proposals=[proposal()], model="test-model")
    plan = validate_proposals(output, evidence, feed_paths_by_slug(repo), load_dispositions(repo))
    assert [item.unexpected_body for item in plan.accepted] == ["Council Special Meeting"]


def test_pr_summary_lists_prior_dispositions_with_dates():
    import importlib.util

    path = "scripts/remedy_unexpected_bodies.py"
    spec = importlib.util.spec_from_file_location("remedy_unexpected_bodies", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    summary = module._pr_summary(
        "3208",
        1,
        0,
        [],
        ["Some label: not_pursued (2026-10-07), assigned (2026-12-21)"],
    )
    assert "### Prior dispositions" in summary
    assert "not_pursued (2026-10-07), assigned (2026-12-21)" in summary


def test_compact_evidence_uses_global_family_metadata_when_present(repo):
    council = make_city("test-city-council", "City Council")
    episodes = [
        make_episode(f"guid-4{i:02d}", f"Planning {i}", "Planning on 2026-01-05", 5)
        for i in range(3)
    ]
    rows = collect_unexpected_bodies(episodes, {}, related_cities=[council])
    full = gather_unexpected_body_evidence(
        source_key="test-source",
        city_slug="test-city-tx",
        unexpected_rows=rows,
        related_cities=[council],
        records={},
        repo_root=repo,
    )
    batches = list(remedy_batches(full))
    assert len(batches) == 1
    # The yielded batch carries global metadata; compacting through it reports the full
    # family size, which is what the token estimate must be sized against.
    assert batches[0]["_family_episode_counts"]
    compact = _compact_evidence(batches[0])["unexpected_findings"][0]
    assert compact["family_episode_count"] == 3


def test_compact_feed_entry_ignores_blank_selectors():
    entry = _compact_feed_entry(
        {
            "slug": "test-city-blank",
            "podcast_title": "Blank",
            "podcast_description": "",
            "body": "   ",
            "body_any": ["", "City Council"],
            "body_exact": [],
            "body_includes": [],
            "remedy_policy": {},
        }
    )
    assert entry["selector_count"] == 1
    assert entry["is_catch_all"] is False
    blank = _compact_feed_entry(
        {
            "slug": "test-city-empty",
            "podcast_title": "Empty",
            "podcast_description": "",
            "body": "",
            "body_any": [],
            "body_exact": [],
            "body_includes": [],
            "remedy_policy": {},
        }
    )
    assert blank["selector_count"] == 0
    assert blank["is_catch_all"] is True


def test_compact_feed_entry_inclusion_only_is_not_catch_all():
    entry = _compact_feed_entry(
        {
            "slug": "test-city-pinned",
            "podcast_title": "Pinned",
            "podcast_description": "",
            "body": None,
            "body_any": [],
            "body_exact": [],
            "body_includes": [{"provider_guid": "g", "body": "Special"}],
            "remedy_policy": {},
        }
    )
    assert entry["is_catch_all"] is False


def test_large_feed_catalog_packs_findings_within_budget():
    """GH#3326: a 52-feed source (Fort Worth) must not refuse each finding on its own."""
    evidence = _big_evidence(3)
    evidence["existing_feeds"] = [
        {
            "slug": f"big-city-tx-committee-number-{i}-with-a-long-descriptive-name",
            "podcast_title": f"Big City: Committee Number {i} With A Long Descriptive Name",
            "podcast_description": f"Committee Number {i} recordings for Big City, TX.",
            "body": f"Committee Number {i} With A Long Descriptive Name",
            "body_any": [f"Committee Number {i}", f"Committee {i} With A Long Descriptive Name"],
            "body_exact": [],
            "body_includes": [],
            "remedy_policy": {},
        }
        for i in range(52)
    ]
    template = evidence["unexpected_findings"][0]
    evidence["unexpected_findings"] = [
        {**template, "unexpected_body": f"One Off Event {i}"} for i in range(12)
    ]
    batches = list(remedy_batches(evidence))
    assert len(batches) < len(evidence["unexpected_findings"])
    for batch in batches:
        compact = _compact_evidence(batch)
        assert estimate_tokens([{"content": json.dumps(compact)}]) <= EVIDENCE_TOKEN_BUDGET


def test_verify_remedy_mutations_hides_the_job_environment(repo, monkeypatch):
    monkeypatch.setenv("REMEDY_DEADLINE_EPOCH", "0")
    monkeypatch.setenv("B2_APP_KEY", "secret")
    monkeypatch.setenv("GH_TOKEN", "secret")
    envs = []

    def _run(command, **kwargs):
        envs.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("citypods.config.load_city_configs", lambda path, registry: None)
    monkeypatch.setattr("subprocess.run", _run)
    success, _message = verify_remedy_mutations(repo)
    assert success
    for env in envs:
        assert not {"REMEDY_DEADLINE_EPOCH", "B2_APP_KEY", "GH_TOKEN"} & env.keys()
        assert "PATH" in env
