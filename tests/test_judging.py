"""review/53 PR3: the judge stack's registry, evidence, packing, backends, ledger and runner."""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm import LLMRetryBlockedError
from citypods.compute.llm_lanes import load_families, load_lanes
from citypods.judging import ledger, runner
from citypods.judging.backends import (
    AdjudicatorBackend,
    ChatJudgeBackend,
    Item,
    JevBackend,
    KarpoBackend,
    Packet,
    choose_options,
    ensure_contract,
)
from citypods.judging.families import (
    RULE_FAMILY,
    adjudicator_for,
    anchor_for,
    family_of,
    sibling_candidates,
    sibling_for,
)
from citypods.judging.packing import pack, pack_arms
from citypods.judging.subjects import (
    decision_subject_id,
    episode_summary_subject_id,
    summary_subject_id,
    tag_subject_id,
)
from citypods.judging.tasks import (
    EpisodeTexts,
    QuestionSpec,
    Subject,
    TaskSpec,
    make_evidence,
    register,
    registered,
    task,
)
from citypods.storage.base import StorageReadUnavailable

FIXTURE = Path(__file__).parent / "fixtures" / "jev" / "answers_2026_09_30.json"


def test_karpo_anchor_binds_original_qids_and_only_its_listed_questions(monkeypatch):
    from citypods.compute.llm import LiteLLMBackend, LLMBackendError

    question = QuestionSpec("supported", "validate", "supported?")
    subject = Subject("tag", "tag-id", "episode", None, None, {})
    item = Item(question, "T1", make_evidence("T1", "evidence"), (subject,))
    packet = Packet("judge:anchor", "anchor", "karpo-9b-fp8", (item,))
    job = KarpoBackend().build(packet)
    assert list(job.inputs["karpo"]["rows_by_qid"]) == [item.qid]
    assert set(job.inputs["systemone"]["questions"]) == {item.qid}
    assert job.inputs["llm_policy"].allowed_models == ("karpo-9b-fp8",)
    assert (
        KarpoBackend().parse(packet, {"answers": {item.qid: {"noul": 0.8}}})[0][1]["value"] == 0.8
    )
    backend = object.__new__(LiteLLMBackend)
    monkeypatch.setattr(backend, "_provider_options", lambda *args, **kwargs: {})
    policy = job.inputs["llm_policy"]
    payload = backend._payload(
        job, resolved_model=packet.judge_model, policy=policy, schema_only=True
    )
    assert payload["karpo"] == job.inputs["karpo"]
    queued = backend._payload(job, resolved_model=packet.judge_model, schema_only=True)
    assert queued["karpo"] == job.inputs["karpo"]
    assert "allow_paid" not in queued
    with pytest.raises(LLMBackendError, match="explicit v2"):
        backend._payload(job, resolved_model=packet.judge_model, policy=policy)
    changed = copy.deepcopy(job)
    changed.inputs["karpo"]["rows_by_qid"][item.qid]["state"] = "tampered"
    with pytest.raises(LLMBackendError, match="invalid Karpo"):
        backend._payload(
            changed, resolved_model=packet.judge_model, policy=policy, schema_only=True
        )
    for qid in ("supported", "publishable"):
        kind = "validate" if qid == "supported" else "gate"
        moment = Subject("moment", "moment-id", "episode", None, None, {})
        asked = Item(QuestionSpec(qid, kind, "q?"), "T1", make_evidence("T1", "text"), (moment,))
        built = KarpoBackend().build(dataclasses.replace(packet, items=(asked,)))
        assert list(built.inputs["karpo"]["rows_by_qid"]) == [asked.qid]
    subject = (Subject("moment", "moment-id", "episode", None, None, {}),)
    evidence = make_evidence("T1", "text")
    usefulness = QuestionSpec("usefulness", "grade", "q?", levels=("low", "high"))
    graded = Item(usefulness, "T1", evidence, subject)
    built = KarpoBackend().build(dataclasses.replace(packet, items=(graded,)))
    assert built.inputs["systemone"]["questions"][graded.qid]["criteria"] == ["low", "high"]
    # The queue-time payload check accepts the grade's shape too.
    sent = backend._payload(built, resolved_model=packet.judge_model, schema_only=True)
    assert sent["karpo"] == built.inputs["karpo"]
    other = Item(QuestionSpec("clarity", "grade", "q?", levels=("a", "b")), "T1", evidence, subject)
    with pytest.raises(ValueError, match="unsupported task or question"):
        KarpoBackend().build(dataclasses.replace(packet, items=(other,)))


def test_karpo_anchor_preserves_family_exclusion():
    families = load_families()
    assert family_of("karpo-9b-fp8", families) == "qwen"
    assert family_of("karpo-12b-fp8", families) == "gemma"
    assert anchor_for(["qwen/qwen3.8-27b"], ["karpo-9b-fp8"], families) is None
    assert anchor_for(["google/gemma-4-31b-it"], ["karpo-12b-fp8"], families) is None
    assert (
        anchor_for(["gemini/gemini-3.1-flash-lite"], ["karpo-9b-fp8"], families) == "karpo-9b-fp8"
    )


def test_karpo_paid_exemption_requires_explicit_v2_policy():
    from datetime import UTC, datetime

    from citypods.compute.llm_budget import LLMBudget
    from citypods.compute.llm_deferred import _index_models, structural_recovery_context
    from citypods.compute.llm_policy import ROUTE_REGISTRY, LLMRequestPolicy
    from citypods.compute.llm_scheduler import select_route

    route = ROUTE_REGISTRY["cloud_run_karpo_9b_fp8"]
    policy = LLMRequestPolicy(
        allowed_models=(route.model,),
        allowed_route_ids=(route.route_id,),
        purpose="judge:anchor",
        queue_only=True,
    )
    options = dict(
        routes={route.route_id: route},
        ledger=LLMBudget(),
        estimated_tokens=100,
        now=datetime(2026, 12, 3, tzinfo=UTC),
    )
    assert select_route(policy, available_transports={"llm-dispatch-v2"}, **options).route == route
    assert select_route(policy, available_transports={"direct"}, **options).route is None
    assert (
        select_route(
            dataclasses.replace(policy, queue_only=False),
            available_transports={"llm-dispatch-v2"},
            **options,
        ).route
        is None
    )
    data = {"status": "pending", "policy": dataclasses.asdict(policy)}
    assert route.model in _index_models(data)
    context = structural_recovery_context(
        policy, input_estimate=100, output_budget=1, input_identity="identity"
    )
    assert route.route_id in context["route_generations"]


LANES = load_lanes()
# The pool mechanics (headroom, per-model room, no switching) are tested against a two-model Google
# slot whatever the repository config dispatches: Gemma 4 26B left it on 2026-10-17 and Gemma 4 31B
# left the lane on 2026-11-13 (review/58 12.6; covered by the "sibling roster" tests at the end).
_SIBLING = LANES["judge:sibling"]
REPO_SIBLING_LANE = _SIBLING
TEST_SIBLING_LANE = dataclasses.replace(
    _SIBLING,
    models=(
        "google/gemma-4-31b-it",
        "google/gemma-4-26b-a4b-it",
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
    ),
    slots=(
        ("google", ("google/gemma-4-31b-it", "google/gemma-4-26b-a4b-it")),
        ("non_google", ("openrouter/nvidia/nemotron-3.5-super-vl:free",)),
    ),
)
REPO_FAMILIES = load_families()
# The pool and independence mechanics below are exercised with a same-family (``google``) sibling
# slot against the Gemini anchor, which is what the two Gemma models stood in for before the
# `gemma` family existed (config relabel, review/60 section 9.5). Mechanics only: the repository's
# real labels are pinned by the "gemma family" tests at the end.
FAMILIES = {
    **REPO_FAMILIES,
    "google/gemma-4-31b-it": "google",
    "google/gemma-4-26b-a4b-it": "google",
}
GEMINI = "gemini/gemini-3.1-flash-lite"
# The judge mechanics below were written against JEV, whose family (typesafe) no producer or
# sibling shares; they keep that anchor so they test the mechanics alone. The repository anchor is
# Gemini Decision 1 (review/58 WP9), covered by the "Gemini Decision 1 anchor" tests at the end.
REPO_ANCHOR_LANE = LANES["judge:anchor"]
# The single-anchor (Gemini only) lane most tests reason about; the repository lane adds the
# Perplexity Decider as a second anchor (enabled 2026-11-14, review/58 12.9).
DECISION_ANCHOR_LANE = dataclasses.replace(
    REPO_ANCHOR_LANE, models=(REPO_ANCHOR_LANE.models[0],), eligible_models=()
)
TEST_ANCHOR_LANE = dataclasses.replace(DECISION_ANCHOR_LANE, models=("typesafe/jev-1.13",))
# A module-local view for this module's own assertions. The live registry is patched per test by
# `_mechanics_lanes` below instead of at import: `load_lanes()` returns one process-wide cached
# dict that `stages` and `runner` read, and `tests/test_llm_lanes.py` clears that cache -- so an
# import-time mutation was either silently lost (stages then saw the repository anchor) or leaked
# into every later module sharing the process.
LANES = {**LANES, "judge:sibling": TEST_SIBLING_LANE, "judge:anchor": TEST_ANCHOR_LANE}


@pytest.fixture(autouse=True)
def _mechanics_lanes(monkeypatch):
    """Install the mechanics lanes for the code under test, restoring them afterwards."""
    lanes = load_lanes()
    monkeypatch.setitem(lanes, "judge:sibling", TEST_SIBLING_LANE)
    monkeypatch.setitem(lanes, "judge:anchor", TEST_ANCHOR_LANE)


def _segments(n=200, seconds=10.0, word="budget"):
    return [
        {"start": i * seconds, "end": (i + 1) * seconds, "text": f"{word} line {i}"}
        for i in range(n)
    ]


def _rule_tag(**extra):
    return {
        "id": "zoning-reform",
        "source_kind": "rule",
        "rule_version": "7",
        "provider_model": "rule:7",
        "chapter_id": "ch-1",
        "evidence": [{"where": "transcript", "span": "rezoning the corridor", "t": 300}],
        "display": True,
        "admission": "admitted",
        **extra,
    }


def _llm_tag(**extra):
    return {
        "id": "housing-affordability",
        "source_kind": "llm",
        "provider_model": GEMINI,
        "chapter_id": "ch-1",
        "evidence": [{"where": "transcript", "span": "rents keep rising", "t": 320}],
        "display": False,
        "admission": "shadow",
        **extra,
    }


def _moment(quote, start, **extra):
    return {
        "quote": quote,
        "why": "clear statement",
        "quote_start": start,
        "quote_end": start + 8,
        "start": start,
        "end": start + 20,
        "provider_model": "gemini/gemini-3.8-flash",
        "prompt_version": "3",
        "chapter_id": "ch-1",
        "admission": "shadow",
        "display": False,
        **extra,
    }


def _episode(uid="ep-1", published="2026-10-01", tags=None, llm=None, moments=None):
    # The canonical tag ledger (llm_tag_candidates) holds rule and LLM candidates alike; ``tags``
    # is the projected visible list derived from it and is never read by the judge.
    rule = tags if tags is not None else [_rule_tag()]
    llm = llm if llm is not None else [_llm_tag()]
    return SimpleNamespace(
        uid=uid,
        guid=uid,
        published=published,
        tags=rule,
        llm_tag_candidates=[*rule, *llm],
        moment_pullquote_candidates=moments or [],
        chapters=[{"start": 0, "title": "Rezoning"}, {"start": 1200, "title": "Budget"}],
    )


TEXTS = EpisodeTexts(
    segments=_segments(),
    chapters=(("ch-1", "Rezoning", 0.0, 1200.0), ("ch-2", "Budget", 1200.0, None)),
    definitions={"zoning-reform": "Zoning reform: a change to the zoning code"},
)


# ---- registry ------------------------------------------------------------------------------


def test_every_builtin_task_registers():
    assert registered() == ("decision", "moment", "summary", "tag")
    assert [q.kind for q in task("moment").questions] == ["validate", "gate", "grade", "choose"]
    assert task("tag").escalation == ("T2", 0.3, 0.7)


@pytest.mark.parametrize(
    ("questions", "policy", "match"),
    [
        (
            (QuestionSpec("a", "validate", "x"), QuestionSpec("a", "gate", "y")),
            "all_admitted",
            "repeats",
        ),
        ((QuestionSpec("g", "grade", "x"),), "all_admitted", "needs levels"),
        ((QuestionSpec("c", "choose", "x"),), "all_admitted", "top_k_per_group"),
    ],
)
def test_invalid_task_specs_are_rejected(questions, policy, match):
    spec = TaskSpec(
        name="bad",
        questions=questions,
        subjects=lambda ep: [],
        evidence=lambda s, t, x: None,
        first_tier="T1",
        escalation=None,
        consensus_policy="x",
        selection_policy=policy,
    )
    with pytest.raises(ValueError, match=match):
        register(spec)


# ---- subject identity and evidence ----------------------------------------------------------


def test_subject_id_ignores_prelabeler_and_display_but_tracks_evidence():
    base = _rule_tag()
    same = _rule_tag(prelabeler_decision="likely_incorrect", prelabeler_reason="x", display=False)
    assert tag_subject_id("ep-1", base) == tag_subject_id("ep-1", same)
    moved = _rule_tag(evidence=[{"where": "transcript", "span": "other", "t": 300}])
    assert tag_subject_id("ep-1", base) != tag_subject_id("ep-1", moved)
    assert tag_subject_id("ep-1", base) != tag_subject_id("ep-1", _rule_tag(id="other"))


def test_tag_evidence_tiers_and_caps():
    spec = task("tag")
    [subject] = [s for s in spec.subjects(_episode(llm=[])) if s.task == "tag"]
    t0 = spec.evidence(subject, "T0", TEXTS)
    t1 = spec.evidence(subject, "T1", TEXTS)
    t2 = spec.evidence(subject, "T2", TEXTS)
    assert "rezoning the corridor" in t0.text
    # T1 is plus or minus 45 s around t=300: segments 25..34 (10 s each).
    body = t1.text.split("Transcript:\n", 1)[1]
    assert body.startswith("budget line 25") and body.endswith("budget line 34")
    # T2 is the chapter (0-1200 s), capped at 1,800 words.
    assert len(t2.text.split("Transcript:\n", 1)[1].split()) <= 1800
    assert "Zoning reform: a change" in t1.text and "Chapter: Rezoning" in t1.text
    assert len({t0.digest, t1.digest, t2.digest}) == 3
    assert spec.evidence(subject, "T1", EpisodeTexts()) is None


def test_llm_tag_evidence_is_centred_on_the_quote_not_the_chapter_start():
    from citypods.judging.tag_task import _evidence

    spec = task("tag")
    candidate = _rule_tag(
        source_kind="llm",
        evidence=[{"where": "transcript", "quote": "budget line 60", "start": 600.0, "end": 610.0}],
    )
    [subject] = spec.subjects(_episode(tags=[], llm=[candidate]))
    body = spec.evidence(subject, "T1", TEXTS).text.split("Transcript:\n", 1)[1]
    assert body.startswith("budget line 55") and body.endswith("budget line 64")
    t2 = spec.evidence(subject, "T2", TEXTS)
    assert "budget line 60" in t2.text
    # An answer asked before ``start`` was read can still be rebuilt for its quote check.
    old = _evidence(subject, "T1", TEXTS, legacy=True)
    assert "budget line 60" not in old.text
    item = Item(spec.questions[0], "T1", old, (subject,))
    ep = _episode(tags=[], llm=[candidate])
    ctx = _ctx(FakeDispatch())
    rebuilt = runner._evidence_text(subject, item, {}, ctx, {subject.episode_uid: ep}, set())
    assert rebuilt == old.text
    # Every T2 layout an answer may have been asked with still rebuilds to its own digest.
    layouts = [
        spec.evidence(subject, "T2", TEXTS),
        _evidence(subject, "T2", TEXTS, quoted_start=False),
        _evidence(subject, "T2", TEXTS, legacy=True),
    ]
    assert len({layout.digest for layout in layouts}) == 3
    for layout in layouts:
        asked = Item(spec.questions[0], "T2", layout, (subject,))
        got = runner._evidence_text(subject, asked, {}, ctx, {subject.episode_uid: ep}, set())
        assert got == layout.text


def test_tag_t2_keeps_late_t1_and_rejects_wrong_chapter():
    spec = task("tag")
    candidate = _rule_tag(evidence=[{"where": "transcript", "span": "late", "t": 1900}])
    [subject] = spec.subjects(_episode(tags=[], llm=[candidate]))
    texts = EpisodeTexts(
        segments=_segments(300, word="word " * 30), chapters=[("ch-1", "Long chapter", 0, 2500)]
    )
    t1 = spec.evidence(subject, "T1", texts)
    t2 = spec.evidence(subject, "T2", texts)
    assert t1.text.split("Transcript:\n", 1)[1] in t2.text
    assert len(t2.text.split("Transcript:\n", 1)[1].split()) <= 1800
    wrong = EpisodeTexts(segments=texts.segments, chapters=[("ch-1", "Other", 0, 1000)])
    assert spec.evidence(subject, "T2", wrong) is None


def test_moment_evidence_is_the_quote_with_context():
    spec = task("moment")
    ep = _episode(moments=[_moment("We will fix the bridge", 600)])
    [subject] = spec.subjects(ep)
    t1 = spec.evidence(subject, "T1", TEXTS)
    assert "We will fix the bridge" in t1.text and "budget line 55" in t1.text
    assert "Agenda item: Rezoning" in spec.evidence(subject, "T2", TEXTS).text
    assert spec.evidence(subject, "T0", TEXTS) is None


def test_moment_evidence_keeps_a_quote_buried_in_one_long_segment():
    """A provider-aligned segment can hold minutes of speech; the quote must survive the cap."""
    spec = task("moment")
    quote = "we will repave the whole bridge deck by october"
    filler = " ".join(f"w{i}" for i in range(900))
    texts = EpisodeTexts(
        segments=[{"start": 0.0, "end": 700.0, "text": f"{filler} {quote} {filler}"}],
        chapters=[],
    )
    ep = _episode(moments=[_moment(quote, 600)])
    [subject] = spec.subjects(ep)
    text = spec.evidence(subject, "T1", texts).text
    assert text.count(quote) == 2  # the Quote: line and the transcript window
    window = text.split("Transcript around the quote: ", 1)[1]
    assert len(window.split()) <= 400


def test_moment_evidence_is_unchanged_when_the_quote_is_already_in_the_head():
    spec = task("moment")
    quote = "the bridge opens in may"
    body = f"{quote} " + " ".join(f"w{i}" for i in range(900))
    texts = EpisodeTexts(segments=[{"start": 0.0, "end": 700.0, "text": body}], chapters=[])
    [subject] = spec.subjects(_episode(moments=[_moment(quote, 10)]))
    window = spec.evidence(subject, "T1", texts).text.split("Transcript around the quote: ", 1)[1]
    assert window.split() == body.split()[:400]


def test_moment_evidence_falls_back_to_the_head_when_the_quote_is_not_found():
    spec = task("moment")
    body = " ".join(f"w{i}" for i in range(900))
    texts = EpisodeTexts(segments=[{"start": 0.0, "end": 700.0, "text": body}], chapters=[])
    [subject] = spec.subjects(_episode(moments=[_moment("never said this", 10)]))
    window = spec.evidence(subject, "T1", texts).text.split("Transcript around the quote: ", 1)[1]
    assert window.split() == body.split()[:400]


def test_moment_window_uses_the_full_quote_not_a_shared_opening():
    spec = task("moment")
    quote = "we will repave the whole bridge deck by october"
    early = "we will repave the whole bridge after the next budget vote"
    filler = " ".join(f"w{i}" for i in range(500))
    body = f"{early} {filler} {quote} {filler}"
    texts = EpisodeTexts(segments=[{"start": 0.0, "end": 700.0, "text": body}], chapters=[])
    [subject] = spec.subjects(_episode(moments=[_moment(quote, 600)]))
    window = spec.evidence(subject, "T1", texts).text.split("Transcript around the quote: ", 1)[1]
    assert quote in window


def test_moment_window_counts_punctuation_only_tokens_consistently():
    spec = task("moment")
    quote = "we will repave the whole bridge \u2014 deck by october"
    filler = " ".join(f"w{i}" for i in range(391))
    texts = EpisodeTexts(
        segments=[{"start": 0.0, "end": 700.0, "text": f"{filler} {quote} {filler}"}], chapters=[]
    )
    [subject] = spec.subjects(_episode(moments=[_moment(quote, 600)]))
    window = spec.evidence(subject, "T1", texts).text.split("Transcript around the quote: ", 1)[1]
    assert window.rstrip().split()[-1] != "w390" and "october" in window


GEMMA_31B = "google/gemma-4-31b-it"
GEMMA_26B = "google/gemma-4-26b-a4b-it"


# ---- families ----------------------------------------------------------------------------------


def test_sibling_and_adjudicator_are_chosen_per_entry():
    sibling, adjudicator = LANES["judge:sibling"], LANES["judge:adjudicator"]
    assert family_of(None, FAMILIES) == RULE_FAMILY
    assert family_of("rule:7", FAMILIES) == RULE_FAMILY
    assert FAMILIES[sibling_for(None, sibling, FAMILIES)] == "google"
    gemini_sibling = sibling_for(GEMINI, sibling, FAMILIES)
    assert gemini_sibling == "openrouter/nvidia/nemotron-3.5-super-vl:free"
    # Qwen is eligible, never active, so it is never chosen.
    assert "qwen/qwen3.8-27b" not in {sibling_for(m, sibling, FAMILIES) for m in FAMILIES}
    chosen = adjudicator_for("zai/glm-5.3-flash", gemini_sibling, adjudicator, FAMILIES)
    assert chosen == "deepseek/deepseek-v4.1-flash"
    assert adjudicator_for("deepseek/deepseek-v4-flash", None, adjudicator, FAMILIES) == (
        "zai/glm-5.3-flash"
    )
    assert family_of("unknown/model", FAMILIES) == "unknown"


# ---- packing -----------------------------------------------------------------------------------


def _item(subject_id, tokens, kind="validate"):
    subject = Subject("tag", subject_id, "ep", None, None, {})
    return Item(
        QuestionSpec("q", kind, "x"), "T1", make_evidence("T1", "w" * 4 * tokens), (subject,)
    )


def test_packing_respects_ceilings_and_skips_only_an_item_too_large_alone():
    backend = ChatJudgeBackend(max_total_tokens=1300, max_items=3)
    units = [[_item("a", 550)], [_item("b", 550)], [_item("c", 550)], [_item("d", 5000)]]
    units.append([_item("e", 100), _item("f", 100), _item("g", 100)])
    result = pack(units, backend, purpose="judge:sibling", role="sibling", judge_model="m")
    sizes = [[i.subjects[0].subject_id for i in p.items] for p in result.packets]
    # Full framing (including the resolved reply contract) makes two 550-token items exceed
    # the 1,300-token budget.
    assert sizes == [["a"], ["b"], ["c"], ["e", "f", "g"]]
    assert all(backend.packet_input_estimate(p.items) <= 1300 for p in result.packets)
    assert result.payload_too_large == 1
    again = pack(units, backend, purpose="judge:sibling", role="sibling", judge_model="m")
    assert [p.recipe_hash for p in again.packets] == [p.recipe_hash for p in result.packets]


def _meeting_unit(candidates, tokens=100):
    subjects = [Subject("moment", f"m{i}", "ep", None, None, {}) for i in range(candidates)]
    unit = []
    for subject in subjects:
        for kind in ("validate", "gate", "grade"):
            unit.append(
                Item(
                    QuestionSpec(kind, kind, "x"),
                    "T0",
                    make_evidence("T0", "w" * 4 * tokens),
                    (subject,),
                )
            )
    for order in ("", "_r"):
        unit.append(
            Item(
                QuestionSpec("choose", "choose", "x"),
                "T0",
                make_evidence("T0", "w" * 4 * tokens),
                tuple(subjects),
                order=order,
            )
        )
    return unit


def test_an_oversize_meeting_is_split_by_candidate_not_skipped():
    """review/53 PR4 dry run: a meeting with more than 7 candidates exceeded a 25-item sibling
    packet and lost every judgment (481 units). It is now split: both choose items together, each
    candidate's three items together, nothing skipped."""
    backend = ChatJudgeBackend(max_total_tokens=10_000, max_items=7)
    unit = _meeting_unit(4)  # 14 items > 7
    result = pack([unit], backend, purpose="judge:sibling", role="sibling", judge_model="m")
    assert result.payload_too_large == 0 and result.units_split == 1
    packed = [item for packet in result.packets for item in packet.items]
    assert sorted(map(id, packed)) == sorted(map(id, unit))
    for packet in result.packets:
        kinds = [item.question.kind for item in packet.items]
        assert len(packet.items) <= 7
        if "choose" in kinds:
            assert kinds.count("choose") == 2
    for subject_id in ("m0", "m1", "m2", "m3"):
        homes = {
            index
            for index, packet in enumerate(result.packets)
            for item in packet.items
            if item.question.kind != "choose" and item.subjects[0].subject_id == subject_id
        }
        assert len(homes) == 1  # a candidate's items share one packet
    # A meeting that fits is still one packet, unsplit.
    whole = pack([_meeting_unit(1)], backend, purpose="p", role="sibling", judge_model="m")
    assert len(whole.packets) == 1 and whole.units_split == 0


# ---- backends ----------------------------------------------------------------------------------


def _fixture_answer(kind):
    answers = json.loads(FIXTURE.read_text())["answers"]
    return next(v for v in answers.values() if v["type"] == kind)


def test_jev_compiles_and_parses_every_question_type():
    subjects = tuple(Subject("moment", f"s{i}", "ep", "ep", None, {}) for i in range(4))
    levels = ("1", "2", "3", "4", "5")
    items = (
        Item(
            QuestionSpec("supported", "validate", "x"), "T1", make_evidence("T1", "e"), subjects[:1]
        ),
        Item(
            QuestionSpec("usefulness", "grade", "x", levels),
            "T1",
            make_evidence("T1", "e"),
            subjects[:1],
        ),
        Item(
            QuestionSpec("best", "choose", "x"),
            "T1",
            make_evidence("T1", "A: q"),
            subjects,
            options=choose_options(subjects, reverse=False),
        ),
    )
    packet = Packet("judge:anchor", "anchor", "typesafe/jev-1.13", items)
    job = JevBackend().build(packet)
    questions = job.inputs["systemone"]["questions"]
    assert [questions[i.qid]["type"] for i in items] == ["noul", "score", "choice"]
    assert questions[items[1].qid]["criteria"] == list(levels)
    assert "messages" not in job.inputs and job.inputs["llm_policy"].purpose == "judge:anchor"
    output = {
        "answers": {
            items[0].qid: _fixture_answer("noul"),
            items[1].qid: _fixture_answer("score"),
            items[2].qid: _fixture_answer("choice"),
        }
    }
    rows = JevBackend().parse(packet, output)
    by_q = {}
    for subject, row in rows:
        by_q.setdefault(row["question_id"], []).append((subject.subject_id, row))
    assert by_q["supported"][0][1]["value"] == pytest.approx(_fixture_answer("noul")["noul"])
    assert by_q["usefulness"][0][1]["value"] == pytest.approx(_fixture_answer("score")["score"])
    winner_letter = _fixture_answer("choice")["choice"]
    assert {row["value"] for _, row in by_q["best"]} == {dict(items[2].options)[winner_letter]}
    assert len(by_q["best"]) == 4  # recorded on every subject in the meeting
    # A missing answer yields no row, never a guess.
    assert JevBackend().parse(packet, {"answers": {}}) == []


def test_chat_packet_identity_carries_the_request_revision_and_jev_is_unchanged():
    import hashlib

    from citypods.judging import backends

    subject = Subject("tag", "s1", "ep", None, None, {})
    item = Item(
        QuestionSpec("supported", "validate", "x"), "T1", make_evidence("T1", "e"), (subject,)
    )
    identity = sorted([(item.qid, item.evidence.digest, item.question.prompt_version)])

    def legacy(role, model):
        blob = json.dumps([role, model, identity]).encode()
        return f"judge-{role}-{hashlib.sha256(blob).hexdigest()[:32]}"

    anchor = Packet("judge:anchor", "anchor", "typesafe/jev-1.13", (item,))
    sibling = Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", (item,))
    assert anchor.recipe_hash == legacy("anchor", "typesafe/jev-1.13")
    assert sibling.recipe_hash != legacy("sibling", "google/gemma-4-31b-it")
    assert backends.CHAT_REQUEST_REVISION == "6"


def test_the_sent_judge_schema_leaves_no_wrong_value_field_to_write():
    """With one flat object Nemotron wrote verdict for grade and choose; with anyOf, no choose."""
    from citypods.compute.llm import contract_payload
    from citypods.judging import backends

    ensure_contract()
    payload = contract_payload("judge-answers-v5")
    assert "anyOf" not in json.dumps(payload) and "$defs" not in json.dumps(payload)
    schema = payload["json_schema"]["schema"] if "json_schema" in payload else payload["schema"]
    assert schema["required"] == ["checks", "grades", "picks"]
    for field, name in backends.ANSWER_ARRAYS.items():
        entry = schema["properties"][name]["items"]
        assert entry["required"] == ["id", "reason", field]
        assert set(entry["properties"]) == {"id", "reason", field}


def test_an_array_reply_keeps_its_good_answers_and_drops_conflicts():
    from citypods.compute.structured import response_model

    ensure_contract()
    contract = response_model("judge-answers-v5")
    reply = contract.model_validate(
        {
            "checks": [
                {"id": "v", "reason": "r", "verdict": True, "kind": "validate"},
                {"id": "v", "reason": "other words", "verdict": True},
                {"id": "x", "reason": "r", "verdict": True},
                {"id": "bad", "reason": "r"},
            ],
            "grades": [{"id": "g", "reason": "r", "level": 2}],
            "picks": [
                {"id": "c", "reason": "r", "choice": "B"},
                {"id": "x", "reason": "r", "choice": "A"},
            ],
        }
    )
    assert sorted(answer.id for answer in reply.answers) == ["c", "g", "v", "x", "x"]
    for empty in ({"checks": [], "grades": [], "picks": []}, {"answers": []}):
        with pytest.raises(ValueError):
            contract.model_validate(empty)


def test_chat_judge_reads_each_kind_from_its_own_array():
    ensure_contract()
    subjects = tuple(Subject("moment", f"s{i}", "ep", "g", None, {}) for i in range(2))
    items = (
        Item(
            QuestionSpec("supported", "validate", "x"), "T1", make_evidence("T1", "e"), subjects[:1]
        ),
        Item(
            QuestionSpec("usefulness", "grade", "x", levels=("low", "high")),
            "T1",
            make_evidence("T1", "e"),
            subjects[:1],
        ),
        Item(
            QuestionSpec("best", "choose", "x"),
            "T1",
            make_evidence("T1", "e"),
            subjects,
            options=choose_options(subjects, reverse=False),
        ),
    )
    packet = Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", items)
    content = {
        "checks": [{"id": items[0].qid, "reason": "e", "verdict": False}],
        "grades": [{"id": items[1].qid, "reason": "e", "level": 1}],
        "picks": [{"id": items[2].qid, "reason": "e", "choice": "B"}],
    }
    backend = ChatJudgeBackend(max_total_tokens=1, max_items=3)
    rows = backend.parse(packet, {"choices": [{"message": {"content": json.dumps(content)}}]})
    assert [row["value"] for _, row in rows] == [False, 1, "s1", "s1"]


def test_an_id_in_two_lists_is_read_from_the_list_its_question_asks_for():
    """Padding a list to its minimum, Nemotron copied grade answers into checks."""
    ensure_contract()
    subject = (Subject("moment", "s0", "ep", "g", None, {}),)
    grade = QuestionSpec("usefulness", "grade", "x", levels=("low", "high"))
    validate = QuestionSpec("supported", "validate", "x")
    items = tuple(
        Item(spec, "T1", make_evidence("T1", text), subject)
        for spec, text in ((grade, "a"), (validate, "b"), (grade, "c"))
    )
    packet = Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", items)
    content = {
        "checks": [
            {"id": "q1", "reason": "e", "verdict": False},  # the copy
            {"id": "q2", "reason": "e", "verdict": True},
            {"id": "q3", "reason": "e", "verdict": True},  # wrong list only: unanswered
        ],
        "grades": [{"id": "q1", "reason": "e", "level": 1}],
        "picks": [],
    }
    backend = ChatJudgeBackend(max_total_tokens=1, max_items=3)
    rows = backend.parse(packet, {"choices": [{"message": {"content": json.dumps(content)}}]})
    assert [(row["kind"], row["value"]) for _, row in rows] == [("grade", 1), ("validate", True)]

    # Two answers in the question's own list still conflict, whatever the other list says.
    content["grades"].append({"id": "q1", "reason": "e", "level": 0})
    rows = backend.parse(packet, {"choices": [{"message": {"content": json.dumps(content)}}]})
    assert [(row["kind"], row["value"]) for _, row in rows] == [("validate", True)]


def test_one_malformed_answer_does_not_lose_the_packet():
    from citypods.compute.structured import response_model

    ensure_contract()
    good = {"id": "a", "kind": "choose", "reason": "r", "choice": "B", "verdict": True}
    bad = {"id": "b", "kind": "validate", "reason": "r"}  # no verdict
    contract = response_model("judge-answers-v3")
    reply = contract.model_validate({"answers": [good, bad]})
    assert [(a.id, a.choice) for a in reply.answers] == [("a", "B")]
    with pytest.raises(ValueError):
        contract.model_validate({"answers": [bad]})


def test_chat_judge_items_name_the_field_to_answer_and_list_choose_letters():
    ensure_contract()
    subjects = [Subject("moment", f"s{i}", "ep", "g", None, {}) for i in range(3)]
    levels = ("low", "high")
    items = (
        Item(
            QuestionSpec("supported", "validate", "x"),
            "T1",
            make_evidence("T1", "e"),
            (subjects[0],),
        ),
        Item(
            QuestionSpec("publishable", "gate", "x"), "T1", make_evidence("T1", "e"), (subjects[0],)
        ),
        Item(
            QuestionSpec("usefulness", "grade", "x", levels=levels),
            "T1",
            make_evidence("T1", "e"),
            (subjects[0],),
        ),
        Item(
            QuestionSpec("best", "choose", "x"),
            "T1",
            make_evidence("T1", "e"),
            tuple(subjects),
            options=choose_options(subjects, reverse=False),
        ),
    )
    packet = Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", items)
    job = ChatJudgeBackend(max_total_tokens=10_000, max_items=25).build(packet)
    sent = json.loads(job.inputs["messages"][1]["content"])["items"]
    assert [entry["answer_with"] for entry in sent] == ["verdict", "verdict", "level", "choice"]
    assert sent[3]["options"] == [letter for letter, _ in items[3].options]
    assert "options" not in sent[0] and "levels" not in sent[0]
    assert sent[2]["levels"] == [f"{n}: {text}" for n, text in enumerate(levels)]
    assert "answer_with" in ChatJudgeBackend.SYSTEM and "answer_with" in AdjudicatorBackend.SYSTEM


def test_chat_judge_parses_valid_partial_and_malformed_replies():
    ensure_contract()
    subject = Subject("tag", "s1", "ep", None, None, {})
    item = Item(
        QuestionSpec("supported", "validate", "x"), "T1", make_evidence("T1", "e"), (subject,)
    )
    packet = Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", (item,))
    job = ChatJudgeBackend(max_total_tokens=10_000, max_items=25).build(packet)
    assert job.inputs["structured_output"] == "judge-answers-v5"

    def reply(content):
        return {"choices": [{"message": {"content": content}}]}

    good = json.dumps({"answers": [{"id": item.qid, "verdict": True, "reason": "e"}]})
    [(_, row)] = ChatJudgeBackend(max_total_tokens=1, max_items=1).parse(packet, reply(good))
    assert row["value"] is True and row["reason"] == "e"
    partial = json.dumps({"answers": [{"id": "other", "verdict": True}]})
    assert ChatJudgeBackend(max_total_tokens=1, max_items=1).parse(packet, reply(partial)) == []
    assert ChatJudgeBackend(max_total_tokens=1, max_items=1).parse(packet, reply("not json")) == []


def _numbered_packet():
    """Two yes/no questions and one grade on two subjects, as the producer packs them."""
    one, two = (Subject("moment", f"subj-{h * 8}", "ep", "g", None, {}) for h in "ab")
    evidence = make_evidence("T1", "e")
    items = (
        Item(QuestionSpec("supported", "validate", "x"), "T1", evidence, (one,)),
        Item(QuestionSpec("publishable", "gate", "x"), "T1", evidence, (two,)),
        Item(
            QuestionSpec("usefulness", "grade", "x", levels=("low", "high")),
            "T1",
            evidence,
            (one,),
        ),
    )
    return Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", items)


def _parsed(packet, **arrays):
    content = {"checks": [], "grades": [], "picks": [], **arrays}
    backend = ChatJudgeBackend(max_total_tokens=1, max_items=3)
    rows = backend.parse(packet, {"choices": [{"message": {"content": json.dumps(content)}}]})
    return [(row["question_id"], row["value"]) for _, row in rows]


def test_chat_judge_numbers_its_items_and_reads_the_reply_by_number():
    ensure_contract()
    packet = _numbered_packet()
    job = ChatJudgeBackend(max_total_tokens=10_000, max_items=25).build(packet)
    sent = json.loads(job.inputs["messages"][1]["content"])["items"]
    assert [entry["id"] for entry in sent] == ["q1", "q2", "q3"]
    assert _parsed(
        packet,
        checks=[
            {"id": "q2", "reason": "e", "verdict": True},
            {"id": "q1", "reason": "e", "verdict": False},
        ],
        grades=[{"id": "q3", "reason": "e", "level": 1}],
    ) == [("supported", False), ("publishable", True), ("usefulness", 1)]
    # A number means a position, so the same items in another order are another request.
    reordered = Packet(packet.purpose, packet.role, packet.judge_model, packet.items[::-1])
    assert reordered.recipe_hash != packet.recipe_hash


def test_each_reply_list_must_hold_the_items_answered_in_it():
    """Without a minimum, Nemotron often left out every gate question and stopped."""
    from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig
    from citypods.compute.structured import response_model

    ensure_contract()
    packet = _numbered_packet()
    job = ChatJudgeBackend(max_total_tokens=10_000, max_items=25).build(packet)
    assert job.inputs["schema_min_items"] == {"checks": 2, "grades": 1, "picks": 0}

    backend = LiteLLMBackend(LLMBackendConfig(model="google/gemma-4-31b-it"))
    model = response_model("judge-answers-v5")
    payload = backend._payload(job, model, resolved_model="m", schema_only=True)
    properties = payload["structured_output"]["schema"]["properties"]
    assert {name: entry["minItems"] for name, entry in properties.items()} == {
        "checks": 2,
        "grades": 1,
        "picks": 0,
    }
    # The registered contract is untouched, and a reply that falls short keeps its answers.
    assert "minItems" not in model.model_json_schema()["properties"]["checks"]
    assert _parsed(packet, checks=[{"id": "q1", "reason": "e", "verdict": True}]) == [
        ("supported", True)
    ]


def test_a_collected_answer_is_read_by_the_number_it_was_asked_with():
    ensure_contract()
    packet = _numbered_packet()
    marker_item = dataclasses.replace(
        packet.items[1], asked_qid=packet.items[1].qid, asked_ref="q2"
    )
    collected = Packet(packet.purpose, packet.role, packet.judge_model, (marker_item,))
    verdicts = [
        {"id": "q1", "reason": "e", "verdict": False},
        {"id": "q2", "reason": "e", "verdict": True},
    ]
    assert _parsed(collected, checks=verdicts) == [("publishable", True)]


def test_a_shortened_qid_counts_only_when_it_can_mean_one_question():
    """Requests before revision 6 named items by qid; models answered with part of it."""
    ensure_contract()
    packet = _numbered_packet()
    head = "a" * 8
    for short in (f"subj-{head}", head, f"{head}:supported:T1"):
        assert _parsed(packet, checks=[{"id": short, "reason": "e", "verdict": True}]) == [
            ("supported", True)
        ]
    # Part of a subject id, or two answers that disagree, name nothing.
    assert _parsed(packet, checks=[{"id": "subj-aaaa", "reason": "e", "verdict": True}]) == []
    disagreeing = [
        {"id": head, "reason": "e", "verdict": True},
        {"id": f"subj-{head}", "reason": "e", "verdict": False},
    ]
    assert _parsed(packet, checks=disagreeing) == []
    # Two yes/no questions on one subject: the subject id alone fits both.
    both = Packet(
        packet.purpose,
        packet.role,
        packet.judge_model,
        (packet.items[0], dataclasses.replace(packet.items[1], subjects=packet.items[0].subjects)),
    )
    assert _parsed(both, checks=[{"id": head, "reason": "e", "verdict": True}]) == []
    # A collected item needs the whole request's items to rule out another meaning.
    alone = dataclasses.replace(packet.items[0], asked_qid=packet.items[0].qid)
    short_reply = [{"id": head, "reason": "e", "verdict": True}]
    one = Packet(packet.purpose, packet.role, packet.judge_model, (alone,))
    assert _parsed(one, checks=short_reply) == []
    peers = tuple((item.qid, item.question.kind) for item in packet.items)
    known = Packet(
        packet.purpose,
        packet.role,
        packet.judge_model,
        (dataclasses.replace(alone, asked_peers=peers),),
    )
    assert _parsed(known, checks=short_reply) == [("supported", True)]


def test_the_lists_are_sent_in_the_order_they_are_named():
    """The request is serialized with sorted keys, and a decoder writes lists in schema order."""
    from citypods.judging import backends

    names = list(backends.ANSWER_ARRAYS.values())
    assert names == sorted(names)


def test_a_v4_reply_to_a_request_already_sent_is_still_read():
    ensure_contract()
    packet = _numbered_packet()
    content = {
        "verdicts": [{"id": packet.items[0].qid, "reason": "e", "verdict": True}],
        "levels": [{"id": packet.items[2].qid, "reason": "e", "level": 1}],
        "choices": [],
    }
    backend = ChatJudgeBackend(max_total_tokens=1, max_items=3)
    rows = backend.parse(packet, {"choices": [{"message": {"content": json.dumps(content)}}]})
    assert [(row["question_id"], row["value"]) for _, row in rows] == [
        ("supported", True),
        ("usefulness", 1),
    ]


def test_a_shortened_id_in_a_v3_reply_skips_answers_of_another_kind():
    ensure_contract()
    packet = _numbered_packet()
    content = {"answers": [{"id": "a" * 8, "kind": "grade", "reason": "e", "level": 1}]}
    backend = ChatJudgeBackend(max_total_tokens=1, max_items=3)
    rows = backend.parse(packet, {"choices": [{"message": {"content": json.dumps(content)}}]})
    assert [(row["question_id"], row["value"]) for _, row in rows] == [("usefulness", 1)]


# ---- ledger ------------------------------------------------------------------------------------


def test_ledger_is_append_only_deduplicated_and_outside_the_candidate():
    candidate = {"id": "zoning-reform"}
    store = {}
    subject = Subject("tag", "s1", "ep", None, None, candidate, store)
    row = {k: "x" for k in ledger.KEY_FIELDS}
    assert ledger.append_judgment(subject, row)
    assert not ledger.append_judgment(subject, dict(row))
    assert len(ledger.judgments(subject)) == 1
    ledger.add_pending(subject, {**row, "evidence_digest": "y"})
    ledger.add_pending(subject, {**row, "evidence_digest": "y"})
    assert len(ledger.pending(subject)) == 1
    ledger.drop_pending(subject, {**row, "evidence_digest": "y"})
    assert "pending" not in store["subjects"]["s1"]
    # Judgments live in the episode's judging block, never in the candidate other lanes own.
    assert candidate == {"id": "zoning-reform"}
    ledger.mark_unbuildable(subject, "q|m|1|T2", "t.vtt:abc")
    assert ledger.unbuildable(subject) == {"q|m|1|T2": "t.vtt:abc"}


# ---- runner ------------------------------------------------------------------------------------


class FakeDispatch:
    """Submissions return pending handles; a later pass finds answers by recipe hash."""

    def __init__(self):
        self.submitted: dict[str, tuple[Packet, object]] = {}
        self.records: dict[str, object] = {}
        self.fail = False

    def submit(self, packet, job):
        if self.fail:
            raise self.fail if isinstance(self.fail, Exception) else RuntimeError("ingress down")
        self.submitted[packet.recipe_hash] = (packet, job)
        handle = JobHandle(
            task="judge", recipe_hash=packet.recipe_hash, backend="v2", ref=packet.recipe_hash
        )
        self.records[packet.recipe_hash] = handle
        return handle

    def answer(self, anchor_p=0.9, sibling=True, *, verdicts=None, bad_quotes=()):
        """Answer every submitted packet; ``verdicts`` overrides a chat role's verdict and
        ``bad_quotes`` names roles whose reasons quote text that is not in the evidence."""
        for recipe, (packet, job) in self.submitted.items():
            verdict = (verdicts or {}).get(packet.role, sibling)
            p = anchor_p
            if packet.role == "sibling" and "systemone" in job.inputs:
                p = 0.9 if verdict else 0.1  # a decision model in the sibling seat
            output = answer_job(
                job, anchor_p=p, sibling=verdict, bad_quote=packet.role in bad_quotes
            )
            self.records[recipe] = JobResult(task="judge", recipe_hash=recipe, output=output)
        self.submitted.clear()


def _quoted(item_text, *, bad=False):
    """A reason quoting the evidence word for word (or text that appears nowhere in it)."""
    if bad:
        return '"words that appear nowhere in this evidence"'
    tail = item_text
    for marker in ("Transcript:", "Quote: ", "A: "):
        if marker in item_text:
            tail = item_text.split(marker, 1)[1]
            break
    return '"' + " ".join(tail.split()[:5]) + '"'


def answer_job(job, *, anchor_p=0.9, sibling=True, bad_quote=False):
    """A plausible reply to one judge job: JEV answers keyed by qid, or a sibling chat reply."""
    if "systemone" in job.inputs:
        answers = {}
        for qid, question in job.inputs["systemone"]["questions"].items():
            if question["type"] == "noul":
                answers[qid] = {"type": "noul", "noul": anchor_p}
            elif question["type"] == "score":
                answers[qid] = {"type": "score", "score": 2.0}
            else:
                answers[qid] = {"type": "choice", "choice": "A"}
        return {"answers": answers}
    items = json.loads(job.inputs["messages"][1]["content"])["items"]
    answers = []
    for entry in items:
        kind = entry["kind"]
        answer = {
            "id": entry["id"],
            "kind": kind,
            "reason": _quoted(entry["item"], bad=bad_quote),
        }
        if kind in ("validate", "gate"):
            answer["verdict"] = sibling if kind == "validate" else False
        elif kind == "grade":
            answer["level"] = 1
        else:
            answer["choice"] = "A"
        answers.append(answer)
    return {"choices": [{"message": {"content": json.dumps({"answers": answers})}}]}


def _ctx(dispatch, tasks=("tag",), **extra):
    return runner.JudgingContext(
        tasks=[task(name) for name in tasks],
        anchor=LANES["judge:anchor"],
        sibling=LANES["judge:sibling"],
        families=FAMILIES,
        texts_for=lambda ep: TEXTS,
        look_up=lambda recipe: dispatch.records.get(recipe),
        submit=dispatch.submit,
        all_tiers_sample_rate=0.0,
        **extra,
    )


def test_pending_tag_t2_rebuilds_legacy_evidence():
    from citypods.judging.tag_task import _evidence

    ep = _episode()
    subject = task("tag").subjects(ep)[0]
    old = _evidence(subject, "T2", TEXTS, legacy=True)
    current = task("tag").evidence(subject, "T2", TEXTS)
    assert old.digest != current.digest
    item = Item(task("tag").questions[0], "T2", old, (subject,))
    ctx = _ctx(FakeDispatch())
    assert (
        runner._evidence_text(subject, item, {}, ctx, {subject.episode_uid: ep}, set()) == old.text
    )


def _subjects(ep, name="tag"):
    return task(name).subjects(ep)


def _tag_judgments(ep):
    return [row for subject in _subjects(ep) for row in ledger.judgments(subject)]


def _all_pending(ep, name="tag"):
    return all(ledger.pending(subject) for subject in _subjects(ep, name))


def _any_pending(ep, name="tag"):
    return any(ledger.pending(subject) for subject in _subjects(ep, name))


def test_a_judge_pass_records_anchor_and_independent_sibling_judgments():
    dispatch = FakeDispatch()
    ep = _episode()
    before = copy.deepcopy(ep)
    first = runner.run([ep], _ctx(dispatch))
    assert first.counts["packets:anchor"] == 1 and first.counts["packets:sibling"] == 2
    assert _all_pending(ep)
    dispatch.answer(anchor_p=0.9)
    second = runner.run([ep], _ctx(dispatch))
    rows = _tag_judgments(ep)
    assert second.counts["judgments_appended"] == 4
    by_model = {(row["judge_role"], row["judge_model"]) for row in rows}
    assert ("sibling", "google/gemma-4-31b-it") in by_model  # the rule candidate
    # The Gemini-produced LLM tag is judged by the non-Google sibling.
    [llm_subject] = [x for x in _subjects(ep) if x.payload.get("source_kind") == "llm"]
    llm_rows = ledger.judgments(llm_subject)
    assert {r["judge_model"] for r in llm_rows if r["judge_role"] == "sibling"} == {
        "openrouter/nvidia/nemotron-3.5-super-vl:free"
    }
    assert ep.uid in second.episodes_complete
    # Shadow: every candidate is byte-for-byte unchanged; judgments live in ep.judging only.
    assert ep.tags == before.tags and ep.llm_tag_candidates == before.llm_tag_candidates
    assert set(ep.judging) == {"subjects"}
    # A third pass has nothing to do.
    third = runner.run([ep], _ctx(dispatch))
    assert third.counts["items_submitted"] == 0


def test_the_anchor_escalates_to_t2_only_in_the_band():
    dispatch = FakeDispatch()
    ep = _episode(llm=[])
    runner.run([ep], _ctx(dispatch))
    dispatch.answer(anchor_p=0.5)
    runner.run([ep], _ctx(dispatch))
    escalated = [
        item
        for packet, _ in dispatch.submitted.values()
        for item in packet.items
        if item.tier == "T2"
    ]
    assert escalated and {item.sample for item in escalated} == {"escalation"}
    assert all(p.role == "anchor" for p, _ in dispatch.submitted.values())

    calm = FakeDispatch()
    ep2 = _episode(llm=[])
    runner.run([ep2], _ctx(calm))
    calm.answer(anchor_p=0.95)
    runner.run([ep2], _ctx(calm))
    assert not calm.submitted


def test_a_worker_rejection_is_counted_by_model_and_reason():
    from citypods.compute.llm import LLMBackendError

    dispatch = FakeDispatch()
    dispatch.fail = LLMBackendError("LLM dispatch v2 rejected job judge-abc123: queue_full")
    result = runner.run([_episode()], _ctx(dispatch))
    reasons = {k: v for k, v in result.counts.items() if k.startswith("errored_submit:")}
    assert reasons and all(k.endswith(":queue_full") for k in reasons)
    assert sum(reasons.values()) == result.counts["errored"]
    assert not any("abc123" in k for k in result.counts)


@pytest.mark.parametrize(
    ("message", "label"),
    [
        (
            "LLM dispatch v2 idempotency conflict for job judge-abc123",
            "llm_dispatch_v_idempotency_conflict_for",
        ),
        ("invalid Karpo question or row", "invalid_karpo_question_or_row"),
    ],
)
def test_a_client_side_submit_error_is_labelled_without_job_ids(message, label):
    from citypods.compute.llm import LLMBackendError

    dispatch = FakeDispatch()
    dispatch.fail = LLMBackendError(message)
    result = runner.run([_episode()], _ctx(dispatch))
    reasons = [k for k in result.counts if k.startswith("errored_submit:")]
    assert reasons and all(k.endswith(f":{label}") for k in reasons)
    assert not any("abc" in k for k in result.counts)


def test_a_failed_or_lost_packet_writes_nothing_and_is_replanned():
    dispatch = FakeDispatch()
    dispatch.fail = True
    ep = _episode()
    result = runner.run([ep], _ctx(dispatch))
    assert result.counts["errored"] == 3 and not _tag_judgments(ep)
    assert sum(v for k, v in result.counts.items() if k.endswith(":RuntimeError")) == 6
    assert not _any_pending(ep)
    # A submitted packet whose record disappears (cancelled, structurally blocked) is re-planned.
    dispatch.fail = False
    runner.run([ep], _ctx(dispatch))
    dispatch.records.clear()
    again = runner.run([ep], _ctx(dispatch))
    assert again.counts["replanned"] >= 3 and again.counts["items_submitted"] >= 3


def test_run_caps_and_stop_are_honoured():
    dispatch = FakeDispatch()
    ep = _episode()
    capped = runner.run([ep], _ctx(dispatch, run_caps={"judge:sibling": 0}))
    assert capped.counts["packets:sibling"] == 0 and capped.counts["packets:anchor"] == 1
    stopped = runner.run([_episode(uid="ep-2")], _ctx(FakeDispatch(), stop=lambda: True))
    # A stop that is already set ends the pass while planning, before any transcript is read.
    assert stopped.counts["plan_stopped"] == 1 and stopped.counts["items_submitted"] == 0


def test_moments_are_judged_per_meeting_with_both_choose_orders():
    dispatch = FakeDispatch()
    moments = [_moment("We will fix the bridge", 600), _moment("Taxes will not rise", 900)]
    ep = _episode(tags=[], llm=[], moments=moments)
    runner.run([ep], _ctx(dispatch, tasks=("moment",)))
    anchor_packets = [p for p, _ in dispatch.submitted.values() if p.role == "anchor"]
    [packet] = anchor_packets
    question_ids = sorted({item.question_id for item in packet.items})
    assert question_ids == ["best", "best_r", "publishable", "supported", "usefulness"]
    # Gemini-produced moments get the non-Google sibling for every question, choose included.
    assert {p.judge_model for p, _ in dispatch.submitted.values() if p.role == "sibling"} == {
        "openrouter/nvidia/nemotron-3.5-super-vl:free"
    }
    dispatch.answer()
    runner.run([ep], _ctx(dispatch, tasks=("moment",)))
    best = [
        r
        for x in _subjects(ep, "moment")
        for r in ledger.judgments(x)
        if r["question_id"] == "best"
    ]
    assert len(best) == 4  # two subjects x (anchor, sibling)


def test_systemone_jobs_dispatch_their_questions_not_messages():
    from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig, _messages

    packet = Packet(
        "judge:anchor",
        "anchor",
        "typesafe/jev-1.13",
        (
            Item(
                QuestionSpec("supported", "validate", "x"),
                "T1",
                make_evidence("T1", "e"),
                (Subject("tag", "s", "ep", None, None, {}),),
            ),
        ),
    )
    job = JevBackend().build(packet)
    assert json.loads(_messages(job)[0]["content"])["questions"]  # estimate stand-in only
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="typesafe/jev-1.13", mode="dispatch", dispatch_v2_url="https://dispatch.test"
        )
    )
    payload = backend._payload(job, resolved_model="typesafe/jev-1.13")
    assert payload["systemone"] == job.inputs["systemone"] and "messages" not in payload
    with pytest.raises(Exception, match="only be dispatched to the Worker"):
        backend._payload(job, resolved_model="typesafe/jev-1.13", direct=True)


# ---- stage -------------------------------------------------------------------------------------


class _Storage:
    def __init__(self, files):
        self.files = files

    def exists(self, key):
        return key in self.files

    def get_file(self, key, path):
        if key not in self.files:
            return False
        Path(path).write_bytes(self.files[key])
        return True


class _Backend:
    def __init__(self, storage):
        self.storage = storage
        self.jobs = []
        self.records = {}  # the deferred registry: recipe -> pending handle

    def run_inference(self, job):
        self.jobs.append(job)
        handle = JobHandle(task="judge", recipe_hash=job.recipe_hash, backend="v2", ref="r")
        self.records[job.recipe_hash] = handle
        return handle


def _vtt(segments):
    def ts(seconds):
        h, rem = divmod(int(seconds), 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}.000"

    return (
        "WEBVTT\n\n"
        + "\n\n".join(f"{ts(r['start'])} --> {ts(r['end'])}\n{r['text']}" for r in segments)
        + "\n"
    ).encode()


def _stage_ctx(enabled):
    from citypods.stages import StageContext

    storage = _Storage({"t.vtt": _vtt(_segments())})
    return StageContext(
        storage=storage,
        ffmpeg="ffmpeg",
        max_kbps=64,
        dry_run=False,
        judge_backend=_Backend(storage),
        judging_config={"enabled": enabled, "tasks": {"tag": {"mode": "shadow"}}},
    )


def test_the_judge_stage_does_nothing_until_enabled():
    from citypods.stages import JudgeStage

    ctx = _stage_ctx(enabled=False)
    ep = _episode()
    ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"
    JudgeStage().process(None, SimpleNamespace(slug="x"), [ep], ctx)
    assert ctx.judge_backend.jobs == [] and not _tag_judgments(ep)
    assert JudgeStage().telemetry_purposes(ctx) == ()


def test_the_judge_stage_submits_shadow_packets_and_records_markers():
    from citypods.stages import JudgeStage

    ctx = _stage_ctx(enabled=True)
    ep = _episode()
    ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"
    JudgeStage().process(None, SimpleNamespace(slug="x"), [ep], ctx)
    purposes = sorted(job.inputs["llm_policy"].purpose for job in ctx.judge_backend.jobs)
    assert purposes == ["judge:anchor", "judge:sibling", "judge:sibling"]
    assert _all_pending(ep)
    assert ep.tags[0]["display"] is True and ep.llm_tag_candidates[-1]["display"] is False


def test_judge_stage_uses_the_b2_public_cdn_and_reports_cache_metrics(monkeypatch, capsys):
    from citypods import http
    from citypods.stages import JudgeStage

    content = _vtt(_segments())

    class PublicStorage(_Storage):
        name = "b2"

        def public_url(self, key):
            return f"https://audio.citymeetings.fyi/{key}"

        def exists(self, key):
            pytest.fail(f"CDN success should not read B2 for {key}")

    class Response:
        headers = {"CF-Cache-Status": "HIT"}

        def __init__(self):
            self.content = content

        def raise_for_status(self):
            return None

        def close(self):
            return None

    class Session:
        def __init__(self):
            self.urls = []

        def get(self, url, *, timeout):
            self.urls.append((url, timeout))
            return Response()

        def close(self):
            return None

    storage = PublicStorage({"t.vtt": content})
    ctx = _stage_ctx(enabled=True)
    ctx.storage = storage
    ctx.judge_backend = _Backend(storage)
    session = Session()
    monkeypatch.setattr(http, "make_session", lambda: session)
    ep = _episode()
    ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"

    JudgeStage().process(None, SimpleNamespace(slug="x"), [ep], ctx)

    assert session.urls and session.urls[0] == (
        "https://audio.citymeetings.fyi/t.vtt",
        30,
    )
    output = capsys.readouterr().out
    assert "transcript_cdn_cache_hits=1" in output
    assert "transcript_cache_peak_estimated_bytes=" in output


def test_the_report_reads_agreement_escalation_and_backfill_from_stored_judgments():
    from datetime import UTC, datetime

    from citypods.judging.report import summarize

    jev, gemini = "typesafe/jev-1.13", "gemini/gemini-decision-1"

    def row(role, value, tier="T1", sample="routine", model=jev):
        return {
            "judge_role": role,
            "judge_model": model if role == "anchor" else "openrouter/nvidia/x",
            "kind": "validate",
            "question_id": "supported",
            "context_tier": tier,
            "value": value,
            "sample": sample,
            "judged_at": "2026-10-09T00:00:00+00:00",
        }

    judging = {
        "subjects": {
            "a": {
                "task": "tag",
                "judgments": [
                    row("anchor", 0.9),
                    row("sibling", True),
                    # Gemini Decision 1 on the same subject: its own series, never pooled.
                    row("anchor", 0.2, model=gemini),
                ],
            },
            "b": {
                "task": "tag",
                "judgments": [
                    row("anchor", 0.4),
                    row("sibling", True),
                    row("anchor", 0.8, "T2", "escalation"),
                ],
            },
        }
    }
    record = {
        "published": "2026-10-01",
        "llm_tag_candidates": [
            {"id": "a"},
            {"id": "b"},
            {"id": "c"},
            {"id": "d", "candidate_state": "historical"},
        ],
        "judging": judging,
    }
    report = summarize([record], now=datetime(2026, 10, 9, tzinfo=UTC))
    assert report["agreement"][jev]["tag:supported@T1"] == {"agree": 1, "pairs": 2, "rate": 0.5}
    assert report["agreement"][gemini]["tag:supported@T1"] == {
        "agree": 0,
        "pairs": 1,
        "rate": 0.0,
    }
    assert report["escalation_rate"] == {jev: 0.5, gemini: 0.0}
    assert report["backfill_last_90_days"] == {
        "candidates": 3,
        "judged_by_both_at_first_tier": 2,
        "share": round(2 / 3, 4),
    }


# ---- dirtiness (the judge stage must be revisited while answers are pending) -------------------


def _city():
    return SimpleNamespace(slug="x", provider="granicus", extra={})


def test_the_judge_stage_is_dirty_only_while_it_has_work():
    from citypods.judging.runner import episode_needs_judging
    from citypods.stages import judge_episode_dirty

    config = {"enabled": True, "tasks": {"tag": {"mode": "shadow"}}, "all_tiers_sample_rate": 0.0}
    ep = _episode()
    ep.transcript_key = "t.vtt"
    assert judge_episode_dirty(ep, config)
    assert not judge_episode_dirty(ep, {**config, "enabled": False})
    no_transcript = _episode()
    no_transcript.transcript_key = None
    assert not judge_episode_dirty(no_transcript, config)

    dispatch = FakeDispatch()
    runner.run([ep], _ctx(dispatch))
    assert judge_episode_dirty(ep, config)  # answers pending
    dispatch.answer(anchor_p=0.95)
    runner.run([ep], _ctx(dispatch))
    assert not judge_episode_dirty(ep, config)  # everything judged, nothing in flight
    kwargs = {
        "anchor": LANES["judge:anchor"],
        "sibling": LANES["judge:sibling"],
        "families": FAMILIES,
        "all_tiers_sample_rate": 0.0,
    }
    assert not episode_needs_judging(ep, [task("tag")], **kwargs)
    # A new candidate on the same episode makes it dirty again.
    ep.llm_tag_candidates.append(_rule_tag(id="new-tag"))
    assert episode_needs_judging(ep, [task("tag")], **kwargs)


def test_two_run_stages_passes_submit_then_keep_collecting(monkeypatch):
    """Integration (CodeRabbit, 2026-10-09): the stage runs again on the next pass, never cached."""
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.stages import JudgeStage, run_stages

    ep = Episode(
        guid="ep-1",
        title="Council",
        published=datetime(2026, 10, 1, tzinfo=UTC),
        video_url="https://example.test/v",
        uid="ep-1",
    )
    ep.tags = [_rule_tag()]
    ep.llm_tag_candidates = [*ep.tags, _llm_tag()]
    ep.chapters = [{"start": 0, "title": "Rezoning"}, {"start": 1200, "title": "Budget"}]
    ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"
    disabled = _stage_ctx(enabled=False)
    disabled.lane = "judge"
    run_stages(None, _city(), [ep], [JudgeStage()], disabled, quiet=True)
    assert disabled.judge_backend.jobs == []

    ctx = _stage_ctx(enabled=True)
    ctx.lane = "judge"
    monkeypatch.setattr(
        "citypods.compute.llm_deferred.look_up_deferred",
        lambda storage, recipe, **_: ctx.judge_backend.records.get(recipe),
    )
    run_stages(None, _city(), [ep], [JudgeStage()], ctx, quiet=True)
    first = len(ctx.judge_backend.jobs)
    assert first == 3 and _all_pending(ep)
    # The second pass must visit the episode again (answers are pending), not skip it as done.
    assert judge_dirty(ep)
    for job in ctx.judge_backend.jobs:
        ctx.judge_backend.records[job.recipe_hash] = JobResult(
            task="judge", recipe_hash=job.recipe_hash, output=answer_job(job, anchor_p=0.95)
        )
    run_stages(None, _city(), [ep], [JudgeStage()], ctx, quiet=True)
    # Visited again: the answers became judgments and nothing new was submitted.
    assert len(_tag_judgments(ep)) == 4 and len(ctx.judge_backend.jobs) == first
    assert not judge_dirty(ep)


def judge_dirty(ep):
    from citypods.stages import judge_episode_dirty

    return judge_episode_dirty(ep, {"enabled": True, "tasks": {"tag": {"mode": "shadow"}}})


# ---- record ownership, unbuildable evidence, choose completeness, shared caps ----------------


def test_judgments_are_their_own_record_block_owned_only_by_the_judge_lane():
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.records import episode_to_record, protected_blocks_for_lane, record_to_episode
    from citypods.run import _RECORD_BACKED_LANES, _SOURCE_STAGE_NAMES

    ep = Episode(
        guid="g",
        title="t",
        published=datetime(2026, 10, 1, tzinfo=UTC),
        video_url="https://example.test/v",
        uid="u",
    )
    ep.judging = {"subjects": {"s": {"task": "tag", "judgments": [{"value": 0.9}]}}}
    assert record_to_episode(episode_to_record(ep)).judging == ep.judging
    # The judge lane writes only its own block; the tag/moments lanes never write it.
    assert "judging" not in protected_blocks_for_lane("judge")
    assert {"tags", "llm_tag_candidates", "moments", "audio"} <= protected_blocks_for_lane("judge")
    assert "judging" in protected_blocks_for_lane("tag")
    assert "judging" in protected_blocks_for_lane("moments")
    # Source-scoped (packets span a source's episodes; caps spent once per run), record-backed.
    assert "judge" in _SOURCE_STAGE_NAMES and "judge" in _RECORD_BACKED_LANES


def test_unbuildable_evidence_is_not_revisited_until_the_transcript_changes():
    from citypods.judging.runner import episode_needs_judging

    no_anchor = _rule_tag(evidence=[{"where": "agenda", "span": "rezoning"}], chapter_id=None)
    ep = _episode(tags=[no_anchor], llm=[])
    ep.transcript_key, ep.transcript_spec_hash = "t.vtt", "v1"
    texts = EpisodeTexts(segments=_segments(), chapters=(), identity="t.vtt:v1")
    dispatch = FakeDispatch()
    ctx = _ctx(dispatch)
    ctx.texts_for = lambda _ep: texts
    runner.run([ep], ctx)  # T1 has no time to centre on and no chapter: unbuildable
    kwargs = {
        "anchor": LANES["judge:anchor"],
        "sibling": LANES["judge:sibling"],
        "families": FAMILIES,
        "all_tiers_sample_rate": 0.0,
    }
    assert not dispatch.submitted
    assert not episode_needs_judging(ep, [task("tag")], **kwargs)
    ep.transcript_spec_hash = "v2"  # a new transcript re-opens it
    assert episode_needs_judging(ep, [task("tag")], **kwargs)


def test_a_meeting_is_not_complete_until_the_sibling_has_chosen_too():
    from citypods.judging.runner import episode_needs_judging

    moments = [_moment("We will fix the bridge", 600), _moment("Taxes will not rise", 900)]
    ep = _episode(tags=[], llm=[], moments=moments)
    ep.transcript_key = "t.vtt"
    dispatch = FakeDispatch()
    runner.run([ep], _ctx(dispatch, tasks=("moment",)))
    dispatch.answer()
    runner.run([ep], _ctx(dispatch, tasks=("moment",)))
    kwargs = {
        "anchor": LANES["judge:anchor"],
        "sibling": LANES["judge:sibling"],
        "families": FAMILIES,
        "all_tiers_sample_rate": 0.0,
    }
    assert not episode_needs_judging(ep, [task("moment")], **kwargs)
    # Drop the sibling's choose answers: the meeting is incomplete again.
    first = task("moment").subjects(ep)[0]
    entry = ep.judging["subjects"][first.subject_id]
    entry["judgments"] = [
        r
        for r in entry["judgments"]
        if not (r["judge_role"] == "sibling" and r["question_id"].startswith("best"))
    ]
    assert episode_needs_judging(ep, [task("moment")], **kwargs)


def test_run_caps_are_shared_across_sources_in_one_run():
    import threading

    caps = {"judge:anchor": 1, "judge:sibling": 100}
    lock = threading.Lock()
    first = runner.run(
        [_episode(uid="a", llm=[])], _ctx(FakeDispatch(), run_caps=caps, run_caps_lock=lock)
    )
    second = runner.run(
        [_episode(uid="b", llm=[])], _ctx(FakeDispatch(), run_caps=caps, run_caps_lock=lock)
    )
    assert first.counts["packets:anchor"] == 1 and second.counts["packets:anchor"] == 0
    assert second.counts["run_cap:judge:anchor"] == 1 and caps["judge:anchor"] == 0


def test_stored_producer_identities_are_normalized_and_unknown_ones_fail_safe():
    sibling = LANES["judge:sibling"]
    # Tag LLM candidates record the backend-prefixed form (stages.py TagsStage).
    prefixed = "litellm:" + GEMINI
    assert family_of(prefixed, FAMILIES) == "google"
    assert sibling_for(prefixed, sibling, FAMILIES) == (
        "openrouter/nvidia/nemotron-3.5-super-vl:free"
    )
    # Route-specific aliases resolve to the logical key.
    assert family_of("nvidia/deepseek-v4.1-flash", FAMILIES) == "deepseek"
    # An unknown producer is never paired with a possibly same-family judge.
    assert family_of("acme/new-model", FAMILIES) == "unknown"
    assert sibling_for("acme/new-model", sibling, FAMILIES) is None
    ep = _episode(tags=[], llm=[_llm_tag(provider_model="acme/new-model")])
    result = runner.run([ep], _ctx(FakeDispatch()))
    assert result.counts["unknown_producer_family"] == 1
    # Nor with the anchor (review/58 WP9): the anchor is held to the same rule as every judge, so
    # an unknown family, which might be the anchor's own, gets no anchor either.
    assert result.counts["no_independent_anchor"] == 1
    assert result.counts["packets:anchor"] == 0 and result.counts["packets:sibling"] == 0


def test_tag_subjects_come_from_the_ledger_once_and_skip_historical_rows():
    rule = _rule_tag()
    historical = _llm_tag(candidate_state="historical", id="old-tag")
    ep = _episode(tags=[rule], llm=[historical])
    ep.llm_tag_candidates.append(dict(rule))  # a duplicate row of the same subject
    subjects = task("tag").subjects(ep)
    assert [x.payload["id"] for x in subjects] == ["zoning-reform"]


def test_an_unreadable_transcript_skips_that_episode_and_keeps_it_incomplete():
    """The first PR4 dry run died on one transcript whose download exhausted its retries. That
    episode is skipped for the pass (counted, not marked unbuildable, not complete) and every other
    episode is still judged."""
    dispatch = FakeDispatch()
    broken, healthy = _episode(uid="ep-broken"), _episode(uid="ep-ok", published="2026-09-30")

    def texts_for(ep):
        if ep.uid == "ep-broken":
            raise runner.TextsUnavailable("storage read unavailable")
        return TEXTS

    ctx = _ctx(dispatch)
    ctx.texts_for = texts_for
    stats = runner.run([broken, healthy], ctx)
    assert stats.counts["texts_unavailable"] == 1
    assert "ep-broken" in stats.episodes_unavailable
    assert "ep-broken" not in stats.episodes_complete
    assert _all_pending(healthy) and not _any_pending(broken)
    assert not any(ledger.unbuildable(s) for s in _subjects(broken))


def test_a_pass_restores_the_contexts_texts_reader():
    """The per-pass texts cache must not outlive the pass, or a reused context could never retry
    a read that failed once."""
    calls = []

    def texts_for(ep):
        calls.append(ep.uid)
        raise runner.TextsUnavailable("down")

    ctx = _ctx(FakeDispatch())
    ctx.texts_for = texts_for
    ep = _episode()
    runner.run([ep], ctx)
    assert ctx.texts_for is texts_for
    runner.run([ep], ctx)
    assert calls == [ep.uid, ep.uid]


def test_planning_stops_at_the_item_budget_and_reads_no_further_transcripts(monkeypatch):
    """A cold backlog: the first PR4 dry run read every candidate's transcript before submitting
    anything and overran its window. Planning now stops once a pass's worth of items is planned;
    later episodes are not read, not complete, and stay dirty for the next pass."""
    dispatch = FakeDispatch()
    episodes = [_episode(uid=f"ep-{i}", published=f"2026-10-0{i + 1}") for i in range(4)]
    read = []

    def texts_for(ep):
        read.append(ep.uid)
        return TEXTS

    monkeypatch.setattr(
        runner, "_item_budget", lambda _ctx: {"judge:anchor": 1, "judge:sibling": 1}
    )
    ctx = _ctx(dispatch)
    ctx.texts_for = texts_for
    stats = runner.run(episodes, ctx)
    assert read == ["ep-3"]  # newest first; one episode fills both budgets
    assert stats.counts["plan_budget_reached"] == 1
    assert stats.episodes_planned == {"ep-3"}
    assert stats.episodes_complete == set()
    assert _all_pending(episodes[3]) and not _any_pending(episodes[0])

    read.clear()
    ctx = _ctx(FakeDispatch())
    ctx.texts_for = texts_for
    ctx.stop = lambda: bool(read)
    stats = runner.run([_episode(uid=f"s-{i}") for i in range(3)], ctx)
    assert len(read) == 1 and stats.counts["plan_stopped"] == 1


def test_the_item_budget_is_run_cap_packets_times_the_fullest_packet():
    ctx = _ctx(FakeDispatch(), run_caps={"judge:anchor": 2, "judge:sibling": 3})
    budget = runner._item_budget(ctx)
    sibling_items = max(runner._sibling_backend(m).max_items for m in ctx.sibling.models)
    assert budget == {"judge:anchor": 120, "judge:sibling": 3 * sibling_items}
    assert runner._item_budget(_ctx(FakeDispatch())) is None  # uncapped: no bound


def test_a_dry_run_rehearses_one_capped_pass_and_submits_nothing():
    """The first full dry run ignored the run caps, so every source planned and counted its whole
    backlog. It now spends the shared caps like a real pass and still submits nothing."""
    dispatch = FakeDispatch()
    ctx = _ctx(dispatch, run_caps={"judge:anchor": 1, "judge:sibling": 1}, dry_run=True)
    stats = runner.run([_episode(uid=f"ep-{i}") for i in range(3)], ctx)
    assert not dispatch.submitted
    assert stats.counts["dry_run_packets:anchor"] == 1
    assert stats.counts["dry_run_packets:sibling"] == 1
    assert ctx.run_caps == {"judge:anchor": 0, "judge:sibling": 0}


def test_one_judge_pass_across_sources_gives_the_caps_to_the_newest_episodes(monkeypatch):
    """The capped PR4 dry run judged source by source, so the alphabetically first sources spent
    every run cap. run_judge_across_sources plans every source's episodes in one newest-first pass:
    with a budget for one episode, the newest wins even in the source that sorts last."""
    from citypods.stages import JudgeStage, run_judge_across_sources

    monkeypatch.setattr(
        runner, "_item_budget", lambda _ctx: {"judge:anchor": 1, "judge:sibling": 1}
    )
    ctx = _stage_ctx(enabled=True)
    old = _episode(uid="addison-old", published="2025-01-01")
    new = _episode(uid="waco-new", published="2026-10-09")
    for ep in (old, new):
        ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"
    stat = run_judge_across_sources(
        JudgeStage(),
        [(SimpleNamespace(slug="addison"), [old]), (SimpleNamespace(slug="waco"), [new])],
        ctx,
    )
    assert _any_pending(new) and not _any_pending(old)
    assert stat.ran == 0 and ctx.judge_backend.jobs


def _wire_tokens(backend, packet):
    """What the producer estimates for the job: chars/4 of the serialized request."""
    from citypods.judging.backends import estimate_tokens

    return estimate_tokens(json.dumps(backend.build(packet).inputs["systemone"], sort_keys=True))


def _escaped_item(subject_id, size):
    """An item whose JSON form is much larger than its text: quotes and newlines escape."""
    text = ('he said "yes"\nthen left\n' * size)[: size * 4]
    subject = Subject("tag", subject_id, "ep", None, None, {})
    return Item(
        QuestionSpec("q", "validate", "Is it?"), "T1", make_evidence("T1", text), (subject,)
    )


@pytest.mark.parametrize("ratio", [None, 1.0, 1.15, 1.4])
def test_jev_packets_fit_the_route_ceiling_as_the_producer_estimates_them(ratio):
    """The first PR4 runs sized packets by item text alone; the JSON the producer sends is larger,
    so about 45 of 110 anchor packets a run were failed by the Worker as over the input ceiling."""
    import math

    from citypods.judging.backends import JEV_HARD_INPUT_CEILING, JEV_UNMEASURED_RATIO

    backend = JevBackend(ratio)
    units = [[_escaped_item(f"s{i}", 900)] for i in range(120)]
    result = pack(units, backend, purpose="judge:anchor", role="anchor", judge_model="jev")
    assert result.packets and result.payload_too_large == 0
    effective = max(1.0, ratio) if ratio else JEV_UNMEASURED_RATIO
    for packet in result.packets:
        scaled = math.ceil(_wire_tokens(backend, packet) * effective)
        assert scaled <= JEV_HARD_INPUT_CEILING, (len(packet.items), scaled)
    # The text-only measure the runs used would have let packets through that exceed it.
    text_backend = type(
        "TextOnly",
        (),
        {
            "max_total_tokens": JEV_HARD_INPUT_CEILING,
            "max_items": 60,
            "max_question_tokens": 28_000,
        },
    )()
    old = pack(units, text_backend, purpose="judge:anchor", role="anchor", judge_model="jev")
    assert any(_wire_tokens(JevBackend(1.0), p) > JEV_HARD_INPUT_CEILING for p in old.packets)


def test_a_higher_learned_ratio_makes_smaller_jev_packets():
    assert JevBackend(1.4).max_total_tokens < JevBackend(1.0).max_total_tokens
    # A ratio below 1 never enlarges a packet past the ceiling, and an unreadable one errs small.
    assert JevBackend(0.5).max_total_tokens == JevBackend(1.0).max_total_tokens
    assert JevBackend(None).max_total_tokens < JevBackend(1.0).max_total_tokens


def test_the_jev_sizing_constants_match_the_route_catalog():
    import yaml

    from citypods.judging.backends import JEV_HARD_INPUT_CEILING, JEV_ROUTE_ID

    catalog = yaml.safe_load(
        (Path(__file__).parent.parent / "config" / "provider_limits.yml").read_text()
    )
    routes = [r for r in catalog["routes"] if r.get("route_id") == JEV_ROUTE_ID]
    assert len(routes) == 1
    assert routes[0]["hard_input_ceiling"] == JEV_HARD_INPUT_CEILING


def test_a_pass_submits_only_into_the_room_left_under_the_outstanding_limit(tmp_path, monkeypatch):
    """The PR4 shadow run queued ~8,500 jobs and added ~3,300 a day against ~700 claimed."""
    from citypods.compute.llm_submission_telemetry import TELEMETRY_FILE_ENV

    telemetry = tmp_path / "telemetry.jsonl"
    monkeypatch.setenv(TELEMETRY_FILE_ENV, str(telemetry))
    dispatch = FakeDispatch()
    limits = {"judge:anchor": 1, "judge:sibling": 1}
    first_ep, second_ep = _episode(uid="ep-a"), _episode(uid="ep-b")
    first = runner.run([first_ep], _ctx(dispatch, max_outstanding=limits))
    # One packet for the rule candidate (Gemma 31B) and one for the Gemini-produced tag (Nemotron).
    assert first.counts["packets:anchor"] == 1 and first.counts["packets:sibling"] == 2
    assert first.counts["outstanding:judge:anchor"] == 0
    held = runner.run([first_ep, second_ep], _ctx(dispatch, max_outstanding=limits))
    assert held.counts["packets:anchor"] == 0
    assert held.counts["outstanding:judge:anchor"] == 1
    assert held.counts["run_cap_outstanding:judge:anchor"] == 1
    # The sibling limit is per judge model: Gemma 31B holds its one packet, so the new episode's
    # sibling work goes to Gemma 26B instead of waiting behind it.
    assert held.counts["packets:sibling"] == 1
    sibling_models = {p.judge_model for p, _ in dispatch.submitted.values() if p.role == "sibling"}
    assert {GEMMA_31B, GEMMA_26B} <= sibling_models
    import json

    observations = [json.loads(line) for line in telemetry.read_text().splitlines()]
    gauges = {
        event["model"]: event
        for event in observations
        if event["event"] == "llm_judge_backpressure" and event["purpose"] == "judge:sibling"
    }
    assert gauges[GEMMA_31B]["room"] == 0
    assert gauges[GEMMA_26B]["room"] == 1
    assert gauges[GEMMA_31B]["limit"] == 1
    full = runner.run(
        [first_ep, second_ep, _episode(uid="ep-c")], _ctx(dispatch, max_outstanding=limits)
    )
    assert full.counts["packets:sibling"] == 0 and full.counts["packets:anchor"] == 0
    dispatch.answer()
    freed = runner.run([first_ep, second_ep], _ctx(dispatch, max_outstanding=limits))
    assert freed.counts["packets:anchor"] == 1 and _any_pending(second_ep)


def test_the_outstanding_limit_never_raises_a_tighter_run_cap():
    dispatch = FakeDispatch()
    caps = {"judge:anchor": 0, "judge:sibling": 1}
    ctx = _ctx(dispatch, run_caps=caps, max_outstanding={"judge:anchor": 50, "judge:sibling": 2})
    stats = runner.run([_episode()], ctx)
    assert stats.counts["packets:anchor"] == 0
    assert caps["judge:anchor"] == 0 and caps["judge:sibling"] <= 1


def test_the_judge_stage_hands_the_runner_its_ratio_and_outstanding_limits(monkeypatch):
    from citypods import stages
    from citypods.judging.backends import JEV_ROUTE_ID

    seen = {}

    def spy(episodes, judging):
        seen["ctx"] = judging
        return runner.JudgingStats()

    monkeypatch.setattr(runner, "run", spy)
    asked = []

    def learned(route_id, family, *, backend=None):
        asked.append((route_id, family))
        return 1.17

    monkeypatch.setattr("citypods.compute.llm.dispatch_v2_learned_input_ratio", learned)
    ctx = _stage_ctx(enabled=True)
    ctx.judging_config["max_outstanding_packets"] = {"anchor": 7, "sibling": 9}
    ep = _episode()
    ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"
    stages.JudgeStage().process(None, SimpleNamespace(slug="x"), [ep], ctx)
    assert asked == [(JEV_ROUTE_ID, "judge")]
    assert seen["ctx"].anchor_input_ratio == 1.17
    assert seen["ctx"].max_outstanding == {"judge:anchor": 7, "judge:sibling": 9}


def test_packets_waiting_for_superseded_subjects_still_count_as_outstanding():
    """A candidate whose evidence changes gets a new subject id, so its old pending markers are
    never visited while the packet they name is still queued; they must still hold the limit."""
    dispatch = FakeDispatch()
    limits = {"judge:anchor": 1, "judge:sibling": 1}
    ep = _episode(uid="ep-a")
    first = runner.run([ep], _ctx(dispatch, max_outstanding=limits))
    assert first.counts["packets:anchor"] == 1
    store = _subjects(ep)[0].store
    # Supersede every subject: the entries (and their pending markers) stay, under ids no
    # current subject has.
    store["subjects"] = {f"old-{key}": entry for key, entry in store["subjects"].items()}
    held = runner.run([ep], _ctx(dispatch, max_outstanding=limits))
    assert held.counts["superseded_pending"] >= 1
    assert held.counts["outstanding:judge:anchor"] == 1
    assert held.counts["packets:anchor"] == 0
    # Gemma 31B and Nemotron are at their limit with the superseded packets; Gemma 26B is not.
    assert held.counts["packets:sibling"] == 1
    # Once the Worker answers, the old packets stop counting and their settled markers are dropped.
    dispatch.answer()
    freed = runner.run([ep], _ctx(dispatch, max_outstanding=limits))
    assert freed.counts["outstanding:judge:anchor"] == 0
    assert freed.counts["superseded_dropped"] >= 1
    assert freed.counts["packets:anchor"] == 1
    old_entries = [e for k, e in store["subjects"].items() if k.startswith("old-")]
    assert old_entries
    assert all("pending" not in e for e in old_entries)


def test_superseded_pending_markers_keep_unreadable_and_retired_and_drop_missing():
    from citypods.storage.base import StorageReadUnavailable

    ep = _episode(uid="ep-sup")
    anchor_model = LANES["judge:anchor"].primary_model
    store = _subjects(ep)[0].store
    store["subjects"] = {
        "old-missing": {
            "task": "tag",
            "pending": [
                {
                    "recipe_hash": "r-missing",
                    "purpose": "judge:anchor",
                    "judge_role": "anchor",
                    "judge_model": anchor_model,
                }
            ],
        },
        "old-unreadable": {
            "task": "tag",
            "pending": [
                {
                    "recipe_hash": "r-unreadable",
                    "purpose": "judge:anchor",
                    "judge_role": "anchor",
                    "judge_model": anchor_model,
                }
            ],
        },
        "old-retired": {
            "task": "tag",
            "pending": [
                {
                    "recipe_hash": "r-retired",
                    "purpose": "judge:anchor",
                    "judge_role": "anchor",
                    "judge_model": "retired/anchor-model",
                }
            ],
        },
        "old-empty": {
            "task": "tag",
            "pending": [{"recipe_hash": "", "purpose": "judge:anchor"}],
        },
    }

    def look_up(recipe):
        if recipe == "r-unreadable":
            raise StorageReadUnavailable("r-unreadable", RuntimeError("transient"))
        return None

    dispatch = FakeDispatch()
    ctx = _ctx(dispatch)
    ctx.look_up = look_up
    result = runner.run([ep], ctx)
    assert result.counts["superseded_dropped"] == 1
    assert result.counts["superseded_pending"] == 1
    assert "ep-sup" in result.episodes_with_work
    assert "pending" not in store["subjects"]["old-missing"]
    assert len(store["subjects"]["old-unreadable"]["pending"]) == 1
    assert len(store["subjects"]["old-retired"]["pending"]) == 1
    assert len(store["subjects"]["old-empty"]["pending"]) == 1


# ---- review/53 PR5: adjudication, quote check, calibration sample, stability -----------------

ADJ = LANES["judge:adjudicator"]


def _adj_ctx(dispatch, tasks=("tag",), **extra):
    extra.setdefault("adjudicator", ADJ)
    extra.setdefault("calibration_sample_rate", 0.0)
    return _ctx(dispatch, tasks=tasks, **extra)


def _adjudicator_packets(dispatch):
    return [(p, j) for p, j in dispatch.submitted.values() if p.role == "adjudicator"]


def _judged_contested(ep, **extra):
    """Run a tag episode through anchor and sibling with the anchor saying yes, the sibling no."""
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch, **extra))
    dispatch.answer(anchor_p=0.9, verdicts={"sibling": False})
    return dispatch


def test_quotes_must_occur_verbatim_in_the_evidence():
    from citypods.judging.quotes import normalize, quote_valid

    evidence = (
        "Council voted\n 5-2   to approve the Elm Street rezoning on Tuesday night. "
        "The council\u2019s rezoning vote was final."
    )
    assert quote_valid('He said "voted 5-2 to approve the" it', evidence)
    # Typographic quotes, apostrophes and whitespace are normalised on both sides.
    assert quote_valid("\u201cto approve the Elm Street rezoning\u201d", evidence)
    assert quote_valid('"the council\'s rezoning vote"', evidence)
    assert quote_valid('"Council voted ... Tuesday night"', evidence)
    # Not in the evidence or altered: invalid.
    assert not quote_valid('"voted 5-2 to reject the rezoning"', evidence)
    # No usable passage, a quote too short to prove anything, or a missing reason: invalid.
    assert not quote_valid("the evidence clearly supports it", evidence)
    assert not quote_valid('"rezoning"', evidence)
    assert not quote_valid("Mentions the council's vote and approval", evidence)
    assert not quote_valid("", evidence)
    assert not quote_valid(None, evidence)
    # One fabricated double-quoted passage among good ones sinks the reason.
    assert not quote_valid('"voted 5-2 to approve" and "something never said here"', evidence)
    assert normalize("a b \u2014 c") == "a b - c"


def test_the_quote_check_ignores_how_the_passage_is_presented():
    from citypods.judging.quotes import quote_valid

    evidence = "Council voted 5-2 to approve the Elm Street rezoning on Tuesday night"
    # Case and punctuation do not matter.
    assert quote_valid('"COUNCIL VOTED 5-2 to approve"', evidence)
    assert quote_valid('"voted, 5 2 to approve the elm street rezoning."', evidence)
    # Any quotation style counts in the reason's favour: single, backtick, guillemets.
    assert quote_valid("It says 'approve the Elm Street rezoning' plainly.", evidence)
    assert quote_valid("It says `approve the Elm Street rezoning` plainly.", evidence)
    assert quote_valid("It says \u00abto approve the Elm Street\u00bb plainly.", evidence)
    # Copied words without quotation marks count once the run is long enough (5 words)...
    assert quote_valid("They voted to approve the Elm Street rezoning so it is supported", evidence)
    # ...but not three coincident words.
    assert not quote_valid("The council will approve the plan", evidence)
    # A single-quoted passage that is not in the evidence is not held against the reason (it may
    # be a scare quote or an apostrophe), but it does not support it either.
    assert not quote_valid("The speaker calls it 'a totally different project'", evidence)
    assert quote_valid(
        "The speaker calls it 'a totally different project' but voted to approve the Elm Street",
        evidence,
    )
    # A fabricated double-quoted passage still sinks the reason.
    assert not quote_valid(
        '"voted 5-2 to approve the Elm" and "a totally different project"', evidence
    )


def test_a_new_packet_requires_a_reason_but_every_reply_still_parses():
    from citypods.compute.structured import response_model

    ensure_contract()
    strict = response_model("judge-answers-v2")
    lenient = response_model("judge-answers-v1")
    answer = {"answers": [{"id": "q1", "verdict": True}]}
    assert lenient.model_validate(answer).answers[0].reason == ""
    try:
        strict.model_validate(answer)
    except ValueError:
        pass
    else:
        raise AssertionError("the request contract must require a reason")
    assert strict.model_json_schema()["$defs"]["RequiredAnswer"]["required"] == ["id", "reason"]


def test_a_contested_subject_goes_to_an_independent_adjudicator_at_the_largest_tier():
    ep = _episode()
    dispatch = _judged_contested(ep)
    result = runner.run([ep], _adj_ctx(dispatch))
    packets = _adjudicator_packets(dispatch)
    assert result.counts["packets:adjudicator"] == len(packets) >= 1
    assert result.counts["adjudication_contested"] == 2  # the rule tag and the Gemini tag
    for packet, job in packets:
        assert packet.purpose == "judge:adjudicator" and packet.judge_model in ADJ.models
        assert {item.tier for item in packet.items} == {"T2"}
        assert {item.sample for item in packet.items} == {"contested"}
        assert job.inputs["messages"][0]["content"].startswith("You are the adjudicator")
        assert job.inputs["llm_policy"].allowed_models == (packet.judge_model,)
    # Independent of each entry's producer and sibling: the Gemini tag (Google) judged by the
    # NVIDIA sibling gets an adjudicator from neither family.
    families = {FAMILIES[p.judge_model] for p, _ in packets}
    assert not families & {"google", "nvidia"}


def test_an_adjudicators_answer_is_recorded_with_its_quote_check():
    ep = _episode()
    dispatch = _judged_contested(ep)
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer(verdicts={"adjudicator": True})
    stats = runner.run([ep], _adj_ctx(dispatch))
    rows = [r for r in _tag_judgments(ep) if r["judge_role"] == "adjudicator"]
    assert len(rows) == 2 and stats.counts["quote_valid"] >= 2
    assert {r["quote_valid"] for r in rows} == {True}
    assert {r["sample"] for r in rows} == {"contested"} and {r["value"] for r in rows} == {True}
    assert {r["context_tier"] for r in rows} == {"T2"}
    # The sibling's answers were quote-checked too, and nothing is adjudicated twice.
    assert {r["quote_valid"] for r in _tag_judgments(ep) if r["judge_role"] == "sibling"} == {True}
    assert not _adjudicator_packets(dispatch)
    assert ep.uid in stats.episodes_complete


def test_an_answer_whose_quote_is_not_in_the_evidence_is_unsupported_and_ignored():
    ep = _episode()
    dispatch = _judged_contested(ep)
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer(verdicts={"adjudicator": True}, bad_quotes=("adjudicator",))
    stats = runner.run([ep], _adj_ctx(dispatch))
    rows = [r for r in _tag_judgments(ep) if r["judge_role"] == "adjudicator"]
    assert stats.counts["quote_invalid"] == 2
    assert {r["quote_valid"] for r in rows} == {False}  # kept, never modified or deleted
    # Adjudicator evidence remains mandatory, independently of sibling quote quality.
    from citypods.judging import adjudication

    [subject] = [s for s in _subjects(ep) if s.payload.get("source_kind") == "rule"]
    assert adjudication._by_tier(subject, "supported", "adjudicator", None) == {}


def test_sibling_decision_counts_when_its_quote_fails():
    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer(anchor_p=0.9, verdicts={"sibling": False}, bad_quotes=("sibling",))
    runner.run([ep], _adj_ctx(dispatch))
    # Quote quality does not erase a parsed dissenting sibling decision.
    assert _adjudicator_packets(dispatch)


def test_agreeing_judges_are_adjudicated_only_in_the_calibration_sample():
    ep = _episode()
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch, calibration_sample_rate=1.0))
    dispatch.answer(anchor_p=0.95, verdicts={"sibling": True})
    result = runner.run([ep], _adj_ctx(dispatch, calibration_sample_rate=1.0))
    assert result.counts["adjudication_calibration"] == 2
    assert result.counts["adjudication_contested"] == 0
    assert {i.sample for p, _ in _adjudicator_packets(dispatch) for i in p.items} == {"calibration"}
    # A contested item and a sampled one read the same to the adjudicator: it is never told.
    for _packet, job in _adjudicator_packets(dispatch):
        assert "contested" not in json.dumps(job.inputs["messages"]).lower()

    quiet = FakeDispatch()
    runner.run([_episode(uid="ep-q")], _adj_ctx(quiet))
    quiet.answer(anchor_p=0.95, verdicts={"sibling": True})
    none = runner.run([_episode(uid="ep-q")], _adj_ctx(quiet))
    assert not _adjudicator_packets(quiet) and none.counts["adjudication_calibration"] == 0


def test_the_calibration_sample_is_a_deterministic_share():
    from citypods.judging.adjudication import in_sample

    keys = [f"subject-{i}:supported:calibration" for i in range(4000)]
    chosen = [k for k in keys if in_sample(k, 0.03)]
    assert 70 <= len(chosen) <= 170  # about 3% of 4,000
    assert chosen == [k for k in keys if in_sample(k, 0.03)]
    assert not any(in_sample(k, 0.0) for k in keys) and all(in_sample(k, 1.0) for k in keys)


def test_a_probability_in_the_escalation_band_is_contested_even_when_the_judges_agree():
    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer(anchor_p=0.55, verdicts={"sibling": True})  # both say yes; the anchor is unsure
    waiting = runner.run([ep], _adj_ctx(dispatch))  # the anchor escalates to T2 first
    assert waiting.counts["packets:anchor"] == 1 and not _adjudicator_packets(dispatch)
    assert waiting.counts["adjudication_contested"] == 0
    dispatch.answer(anchor_p=0.55, verdicts={"sibling": True})  # still unsure at T2
    result = runner.run([ep], _adj_ctx(dispatch))
    assert result.counts["adjudication_contested"] == 1

    settled = FakeDispatch()
    other = _episode(uid="ep-s", llm=[])
    runner.run([other], _adj_ctx(settled))
    settled.answer(anchor_p=0.55, verdicts={"sibling": True})
    runner.run([other], _adj_ctx(settled))
    settled.answer(anchor_p=0.95, verdicts={"sibling": True})  # T2 settles it above the band
    done = runner.run([other], _adj_ctx(settled))
    assert done.counts["adjudication_contested"] == 0 and not _adjudicator_packets(settled)


def test_grades_are_contested_only_beyond_one_level():
    from citypods.judging.adjudication import _contested

    spec = task("moment")
    grade = spec.question("usefulness")
    assert not _contested(spec, grade, {"T1": 2.0}, {"T1": 3})
    assert _contested(spec, grade, {"T1": 0.4}, {"T1": 3})
    gate = spec.question("publishable")
    assert _contested(spec, gate, {"T1": 0.9}, {"T1": False})
    assert not _contested(spec, gate, {"T1": 0.9}, {"T1": True})


def test_a_meetings_choose_question_is_contested_when_the_winner_flips_with_order():
    moments = [_moment("We will fix the bridge", 600), _moment("Taxes will not rise", 900)]
    ep = _episode(tags=[], llm=[], moments=moments)
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch, tasks=("moment",)))
    dispatch.answer()  # the anchor always answers "A": the winner flips when the order does
    result = runner.run([ep], _adj_ctx(dispatch, tasks=("moment",)))
    group = [
        item
        for p, _ in _adjudicator_packets(dispatch)
        for item in p.items
        if item.question.kind == "choose"
    ]
    assert result.counts["adjudication_contested"] >= 2
    assert sorted(i.question_id for i in group) == ["best", "best_r"]
    assert len({i.evidence.digest for i in group}) == 2  # both option orders
    assert all(len(i.subjects) == 2 and i.options for i in group)


def _choose_group(forward, reverse, sibling=None):
    from citypods.judging import ledger
    from citypods.judging.tasks import Subject

    store: dict = {}
    subjects = [Subject("moment", f"s{i}", "ep", "g", None, {}, store) for i in range(2)]
    key = subjects[0]

    def row(qid, role, model, value):
        return {
            "subject_id": key.subject_id,
            "question_id": qid,
            "judge_model": model,
            "judge_role": role,
            "context_tier": "T1",
            "value": value,
            "prompt_version": "1",
            "evidence_digest": f"{qid}{role}",
            "judged_at": "2026-11-20T00:00:00Z",
            "sample": "routine",
        }

    anchor = "gemini/gemini-decision-1"
    ledger.append_judgment(key, row("best", "anchor", anchor, forward))
    ledger.append_judgment(key, row("best_r", "anchor", anchor, reverse))
    if sibling is not None:
        ledger.append_judgment(key, row("best", "sibling", "qwen/qwen3.8-27b", sibling))
    return subjects, anchor


def test_choose_is_due_without_a_sibling_when_the_anchor_flips_or_the_group_is_sampled():
    from citypods.judging.adjudication import CALIBRATION, CONTESTED, choose_due

    spec = task("moment")
    families = {"gemini/gemini-decision-1": "google", "qwen/qwen3.8-27b": "qwen"}
    flips, anchor = _choose_group("s0", "s1")
    due = choose_due(flips, spec, anchor_model=anchor, calibration_rate=0.0, families=families)
    assert due is not None and due.sample == CONTESTED
    steady, anchor = _choose_group("s0", "s0")
    assert (
        choose_due(steady, spec, anchor_model=anchor, calibration_rate=0.0, families=families)
        is None
    )
    sampled = choose_due(steady, spec, anchor_model=anchor, calibration_rate=1.0, families=families)
    assert sampled is not None and sampled.sample == CALIBRATION
    # A sibling that disagrees still contests the group, as before.
    split, anchor = _choose_group("s0", "s0", sibling="s1")
    due = choose_due(split, spec, anchor_model=anchor, calibration_rate=0.0, families=families)
    assert due is not None and due.sample == CONTESTED


def test_adjudication_is_off_without_an_adjudicator_lane():
    ep = _episode()
    dispatch = _judged_contested(ep, adjudicator=None)
    runner.run([ep], _ctx(dispatch))
    assert not _adjudicator_packets(dispatch)


def test_an_episode_is_dirty_while_its_adjudication_is_due_and_clean_after():
    ep = _episode()
    ep.transcript_key = "t.vtt"
    kwargs = {
        "anchor": LANES["judge:anchor"],
        "sibling": LANES["judge:sibling"],
        "families": FAMILIES,
        "all_tiers_sample_rate": 0.0,
        "calibration_sample_rate": 0.0,
    }
    dispatch = _judged_contested(ep)
    runner.run([ep], _ctx(dispatch))  # collect the answers; adjudication is not asked for yet
    assert not runner.episode_needs_judging(ep, [task("tag")], **kwargs)
    assert runner.episode_needs_judging(ep, [task("tag")], adjudicator=ADJ, **kwargs)
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer(verdicts={"adjudicator": True})
    runner.run([ep], _adj_ctx(dispatch))
    assert not runner.episode_needs_judging(ep, [task("tag")], adjudicator=ADJ, **kwargs)


def test_an_answer_that_cannot_be_quote_checked_yet_waits_and_is_recorded_later():
    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer()

    def down(_ep):
        raise runner.TextsUnavailable("storage outage")

    broken = _adj_ctx(dispatch)
    broken.texts_for = down
    waiting = runner.run([ep], broken)
    assert waiting.counts["quote_check_deferred"] >= 1
    assert not [r for r in _tag_judgments(ep) if r["judge_role"] == "sibling"]
    assert _any_pending(ep)  # the sibling's marker stays until its quote can be checked
    recovered = runner.run([ep], _adj_ctx(dispatch))
    assert [r for r in _tag_judgments(ep) if r["judge_role"] == "sibling"]
    assert recovered.counts["quote_valid"] >= 1


def test_quote_check_reloads_from_origin_when_cached_cdn_evidence_digest_differs():
    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer()

    stale_texts = dataclasses.replace(TEXTS, segments=_segments(word="stale"))
    ctx = _adj_ctx(dispatch)
    ctx.texts_for = lambda _ep: stale_texts
    ctx.texts_for_origin = lambda _ep: TEXTS
    stats = runner.run([ep], ctx)

    sibling_rows = [row for row in _tag_judgments(ep) if row["judge_role"] == "sibling"]
    assert sibling_rows and all(row["quote_valid"] for row in sibling_rows)
    assert stats.counts["transcript_cache_origin_fallbacks"] >= 1


def test_failed_origin_retry_is_attempted_once_per_episode_and_retried_next_pass():
    ep = _episode()
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch))
    dispatch.answer()
    ctx = _adj_ctx(dispatch)
    ctx.texts_for = lambda _ep: dataclasses.replace(TEXTS, segments=_segments(word="stale"))
    attempts = []

    def unavailable(episode):
        attempts.append(episode)
        raise runner.TextsUnavailable("origin unavailable")

    ctx.texts_for_origin = unavailable
    first = runner.run([ep], ctx)
    assert first.counts["quote_check_deferred"] > 1
    assert len(attempts) == 1
    assert _any_pending(ep)
    runner.run([ep], ctx)
    assert len(attempts) == 2


def test_the_quote_check_reads_a_bounded_number_of_transcripts_a_pass():
    eps = [_episode(uid=f"ep-{i}", llm=[]) for i in range(3)]
    dispatch = FakeDispatch()
    runner.run(eps, _adj_ctx(dispatch))
    dispatch.answer()
    stats = runner.run(eps, _adj_ctx(dispatch, quote_check_reads=1))
    assert stats.counts["quote_check_deferred"] >= 2
    assert stats.counts["transcript_cache_peak_entries"] > 0
    assert stats.counts["transcript_cache_peak_estimated_bytes"] > 0
    assert stats.counts["transcript_cache_misses"] > 0
    finished = runner.run(eps, _adj_ctx(dispatch))
    assert (
        all([r for r in _tag_judgments(ep) if r["judge_role"] == "sibling"] for ep in eps)
        and finished.counts["quote_check_deferred"] == 0
    )


def test_a_sampled_subject_is_asked_again_worded_differently_and_flips_are_recorded():
    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    ctx = lambda: _ctx(dispatch, stability_sample_rate=1.0)  # noqa: E731
    runner.run([ep], ctx())
    # Nothing to compare with until the first answers are in.
    assert not [i for p, _ in dispatch.submitted.values() for i in p.items if i.order == "_s"]
    dispatch.answer(anchor_p=0.9)
    runner.run([ep], ctx())
    probes = [i for p, _ in dispatch.submitted.values() for i in p.items if i.order == "_s"]
    assert probes and {i.sample for i in probes} == {"stability"}
    assert {i.question_id for i in probes} == {"supported_s"}
    assert all(i.text().startswith(i.evidence.text) for i in probes)  # evidence first, reworded
    dispatch.answer(anchor_p=0.1)  # the anchor changes its mind when asked again
    runner.run([ep], ctx())
    rows = _tag_judgments(ep)
    asked = [r for r in rows if r["question_id"] == "supported_s"]
    assert {r["judge_role"] for r in asked} == {"anchor", "sibling"}
    assert {r["sample"] for r in asked} == {"stability"}
    # Asked once only.
    final = runner.run([ep], ctx())
    assert final.counts["items_submitted"] == 0

    from citypods.judging.report import summarize

    record = {"published": "2026-10-01T00:00:00Z", "judging": ep.judging, "llm_tag_candidates": []}
    stability = summarize([record])["stability"]
    anchor = next(v for k, v in stability.items() if "jev" in k)
    assert anchor == {"pairs": 1, "flips": 1}


def test_the_judge_stage_enables_adjudication_only_by_config(monkeypatch):
    from citypods import stages

    seen = []

    def spy(episodes, judging):
        seen.append(judging)
        return runner.JudgingStats()

    monkeypatch.setattr(runner, "run", spy)
    monkeypatch.setattr(
        "citypods.compute.llm.dispatch_v2_learned_input_ratio", lambda *a, **k: None
    )
    for adjudication in (None, {"enabled": False}, {"enabled": True}):
        ctx = _stage_ctx(enabled=True)
        ctx.judging_config.update(
            {
                "calibration_sample_rate": 0.05,
                "stability_sample_rate": 0.04,
                "max_outstanding_packets": {"anchor": 1, "sibling": 2, "adjudicator": 3},
            }
        )
        if adjudication is not None:
            ctx.judging_config["adjudication"] = adjudication
        ep = _episode()
        ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"
        stages.JudgeStage().process(None, SimpleNamespace(slug="x"), [ep], ctx)
        judging = seen[-1]
        on = bool(adjudication and adjudication["enabled"])
        assert (judging.adjudicator is not None) is on
        assert ("judge:adjudicator" in ctx.judge_run_caps) is on
        assert judging.calibration_sample_rate == 0.05 and judging.stability_sample_rate == 0.04
        assert judging.max_outstanding == {
            "judge:anchor": 1,
            "judge:sibling": 2,
            "judge:adjudicator": 3,
        }
    assert stages.JudgeStage.PURPOSES == ("judge:anchor", "judge:sibling", "judge:adjudicator")


def test_one_overlong_reason_does_not_discard_its_packets_other_answers():
    """CodeRabbit CLI review of PR5: the reply schema used to cap `reason` at the stored length, so
    one verbose adjudicator rejected the whole reply (up to 20 answers)."""
    from citypods.judging.backends import REASON_MAX

    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    runner.run([ep], _adj_ctx(dispatch))
    # Answer the sibling packets with a 700-character reason on every item.
    for recipe, (packet, job) in list(dispatch.submitted.items()):
        reply = answer_job(job, sibling=True)
        if packet.role == "sibling":
            body = json.loads(reply["choices"][0]["message"]["content"])
            for answer in body["answers"]:
                quote = answer["reason"]
                answer["reason"] = f"{quote} " + "and so on " * 70
            reply = {"choices": [{"message": {"content": json.dumps(body)}}]}
        dispatch.records[recipe] = JobResult(task="judge", recipe_hash=recipe, output=reply)
    dispatch.submitted.clear()
    runner.run([ep], _adj_ctx(dispatch))
    rows = [r for r in _tag_judgments(ep) if r["judge_role"] == "sibling"]
    assert rows and all(len(r["reason"]) <= REASON_MAX for r in rows)
    assert {r["quote_valid"] for r in rows} == {True}  # checked against the full reason


# ---- review/53 PR6: the probe set --------------------------------------------------------------


def _probes(*verdicts):
    from citypods.judging.probes import Probe

    return [
        Probe(
            id=f"tag-{i}",
            task="tag",
            question_id="supported",
            tier="T1",
            evidence=(
                "Proposed tag: Zoning reform: a change to the zoning code\n"
                f"Transcript: council approved case number {i} to rezone the corridor tonight"
            ),
            verdict=verdict,
            source="audit:test",
        )
        for i, verdict in enumerate(verdicts)
    ]


def test_gold_lists_start_empty_and_validate_strictly():
    from citypods.judging.probes import GATING_ITEMS, gating, load_probes, parse_probes

    for name in ("tag", "moment"):
        assert load_probes(task(name)) == []
    spec = task("tag")
    good = {
        "id": "tag-1",
        "question_id": "supported",
        "tier": "T1",
        "evidence": "Proposed tag: x\nTranscript: some words here",
        "verdict": True,
    }
    assert parse_probes(spec, [good])[0].subject_id == "probe:tag-1"
    for bad in (
        {**good, "id": "Bad Id"},
        {**good, "question_id": "nope"},
        {**good, "tier": "T9"},
        {**good, "evidence": " "},
        {**good, "evidence": "x" * 13_000},
        {**good, "verdict": "yes"},
    ):
        with pytest.raises(ValueError):
            parse_probes(spec, [bad])
    with pytest.raises(ValueError):
        parse_probes(spec, [good, good])  # a repeated id
    with pytest.raises(ValueError, match="must start with moment-"):
        parse_probes(task("moment"), [{**good, "question_id": "supported"}])  # another task's id
    with pytest.raises(ValueError):
        parse_probes(task("moment"), [{**good, "question_id": "usefulness"}])  # not binary
    assert not gating(_probes(*[True] * (GATING_ITEMS - 1))) and gating(_probes(*[True] * 20))


def test_probes_ride_in_live_packets_and_their_answers_are_recorded_per_judge():
    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    probes = _probes(True, False, True)
    ctx = lambda: _ctx(dispatch, probes=probes, probes_per_pass=2)  # noqa: E731
    first = runner.run([ep], ctx())
    asked = [i for p, _ in dispatch.submitted.values() for i in p.items if i.sample == "probe"]
    # Each judge with live work is asked two probes, inside the packets it already sends.
    assert first.counts["probes_asked:anchor"] == 2 and first.counts["probes_asked:sibling"] == 2
    assert len(asked) == 4
    assert first.counts["packets:anchor"] == 1 and first.counts["packets:sibling"] == 1
    assert all(i.subjects[0].subject_id.startswith("probe:") for i in asked)
    dispatch.answer(anchor_p=0.9, sibling=True)
    runner.run([ep], ctx())
    rows = [r for subject in ep.judging["subjects"].values() for r in subject.get("judgments", [])]
    probe_rows = [r for r in rows if r["subject_id"].startswith("probe:")]
    assert len(probe_rows) == 4 and {r["sample"] for r in probe_rows} == {"probe"}
    assert {r["quote_valid"] for r in probe_rows if r["judge_role"] == "sibling"} == {True}

    # Within one host a probe is asked of a judge once; across hosts the rotation reaches them all.
    again = runner.run([ep], ctx())
    assert not again.counts["probes_asked:anchor"]
    reached: set[str] = set()
    for n in range(8):
        host = _episode(uid=f"host-{n}", llm=[])
        flow = FakeDispatch()
        runner.run([host], _ctx(flow, probes=probes, probes_per_pass=2))
        reached |= {
            i.subjects[0].subject_id
            for p, _ in flow.submitted.values()
            if p.role == "anchor"
            for i in p.items
            if i.sample == "probe"
        }
    assert reached == {"probe:tag-0", "probe:tag-1", "probe:tag-2"}


def test_each_judge_meets_the_probes_in_its_own_order_and_only_when_it_has_live_work():
    from citypods.judging.probes import order_key

    probes = _probes(True, False, True, False, True, False)
    orders = {
        model: [p.id for p in sorted(probes, key=lambda p: order_key(p, f"{model}|subj-1"))]
        for model in ("m-anchor", "m-sibling")
    }
    assert orders["m-anchor"] != orders["m-sibling"]
    idle = FakeDispatch()
    quiet = runner.run([], _ctx(idle, probes=probes, probes_per_pass=2))
    assert not idle.submitted and not quiet.counts["probes_asked:anchor"]


def test_probes_are_submitted_even_when_live_queue_exceeds_run_cap(monkeypatch):
    from citypods.judging.backends import Packet
    from citypods.judging.packing import PackResult

    # Put probes and a live item in the first packet and spill the remaining live items into a
    # second packet so the run cap of 1 truncates the tail (matching production backlogs).
    def two_packets(units, backend, *, purpose, role, judge_model):
        flat = [item for unit in units for item in unit]
        return PackResult(
            packets=[
                Packet(purpose=purpose, role=role, judge_model=judge_model, items=tuple(flat[:3])),
                Packet(purpose=purpose, role=role, judge_model=judge_model, items=tuple(flat[3:])),
            ],
            payload_too_large=0,
            units_split=0,
            oversize=[],
        )

    monkeypatch.setattr(runner, "pack", two_packets)
    eps = [_episode(uid=f"ep-{i}", llm=[]) for i in range(4)]
    dispatch = FakeDispatch()
    probes = _probes(True, False)
    result = runner.run(
        eps,
        _ctx(
            dispatch,
            probes=probes,
            probes_per_pass=2,
            run_caps={"judge:anchor": 1},
        ),
    )
    anchor_model = LANES["judge:anchor"].models[0]
    anchor_packets = [p for p, _ in dispatch.submitted.values() if p.role == "anchor"]
    assert len(anchor_packets) == 1
    assert result.counts["run_cap:judge:anchor"] == 1
    assert sum(1 for item in anchor_packets[0].items if item.sample == "probe") == 2
    assert any(item.sample != "probe" for item in anchor_packets[0].items)
    assert result.counts[f"probes_submitted:{anchor_model}"] == 2


def test_probe_only_packet_does_not_starve_live_work():
    ep = _episode(llm=[])
    anchor_model = LANES["judge:anchor"].models[0]
    subject = task("tag").subjects(ep)[0]
    # A persisted pack cap of 1 forces the real packer to emit the live item separately from probes.
    ledger.set_pack_cap(subject, "supported", anchor_model, 1)
    dispatch = FakeDispatch()
    result = runner.run(
        [ep],
        _ctx(
            dispatch,
            probes=_probes(True),
            probes_per_pass=1,
            run_caps={"judge:anchor": 1},
        ),
    )
    anchor_packets = [p for p, _ in dispatch.submitted.values() if p.role == "anchor"]
    assert len(anchor_packets) == 1
    assert all(item.sample != "probe" for item in anchor_packets[0].items)
    assert not result.counts[f"probes_submitted:{anchor_model}"]
    assert result.counts["probes_deferred_solo"] == 1


def test_shadow_anchors_do_not_receive_probes():
    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    probes = _probes(True, False)
    result = runner.run(
        [ep],
        _ctx(
            dispatch,
            probes=probes,
            probes_per_pass=2,
            shadow_anchors={"karpo-9b-fp8": 2},
        ),
    )
    anchor_model = LANES["judge:anchor"].models[0]
    karpo_probes = [
        item
        for p, _ in dispatch.submitted.values()
        if p.judge_model == "karpo-9b-fp8"
        for item in p.items
        if item.sample == "probe"
    ]
    assert not karpo_probes
    assert not result.counts["probes_submitted:karpo-9b-fp8"]
    assert result.counts[f"probes_submitted:{anchor_model}"] == 2


def test_a_probe_in_flight_keeps_its_episode_dirty_and_does_not_look_superseded():
    ep = _episode(llm=[])
    ep.transcript_key = "t.vtt"
    dispatch = FakeDispatch()
    runner.run([ep], _ctx(dispatch, probes=_probes(True), probes_per_pass=1))
    dispatch.answer()
    runner.run([ep], _ctx(dispatch))  # collect the live answers; the probe answers came too
    # Re-open one probe marker by hand: the episode must be dirty on it alone.
    entry = next(e for k, e in ep.judging["subjects"].items() if k.startswith("probe:"))
    marker = dict(entry["judgments"][0])
    entry["pending"] = [{**marker, "recipe_hash": "gone", "qid": "probe:tag-0:supported:T1"}]
    kwargs = {
        "anchor": LANES["judge:anchor"],
        "sibling": LANES["judge:sibling"],
        "families": FAMILIES,
        "all_tiers_sample_rate": 0.0,
    }
    assert runner.episode_needs_judging(ep, [task("tag")], **kwargs)


def test_the_report_scores_probes_per_judge_and_keeps_them_out_of_live_statistics():
    from citypods.judging.report import summarize

    ep = _episode(llm=[])
    dispatch = FakeDispatch()
    probes = _probes(True, False)
    runner.run([ep], _ctx(dispatch, probes=probes, probes_per_pass=2))
    dispatch.answer(anchor_p=0.9, sibling=True)  # every judge says "supported" to everything
    runner.run([ep], _ctx(dispatch, probes=probes))
    record = {"published": "2026-10-01T00:00:00Z", "judging": ep.judging, "llm_tag_candidates": []}
    report = summarize([record], probes={p.id: p.verdict for p in probes})
    anchor = next(v for k, v in report["probes"].items() if "jev" in k)
    assert anchor == {"asked": 2, "scored": 2, "correct": 1, "unsupported": 0, "accuracy": 0.5}
    assert all(not k.startswith("probe") for k in report["agreement"])
    # Bad-quote sibling answers retain their parsed decisions and are scored.
    dispatch2 = FakeDispatch()
    ep2 = _episode(uid="ep-2", llm=[])
    runner.run([ep2], _ctx(dispatch2, probes=probes, probes_per_pass=2))
    dispatch2.answer(bad_quotes=("sibling",))
    runner.run([ep2], _ctx(dispatch2, probes=probes))
    record2 = {"published": "2026-10-01T00:00:00Z", "judging": ep2.judging}
    sibling = next(
        v
        for k, v in summarize([record2], probes={p.id: p.verdict for p in probes})["probes"].items()
        if "gemma" in k
    )
    assert (
        sibling["unsupported"] == 2 and sibling["scored"] == 2 and sibling["accuracy"] is not None
    )


def test_the_stage_loads_probes_only_when_enabled(monkeypatch):
    from citypods import stages

    seen = []

    def spy(episodes, judging):
        seen.append(judging)
        return runner.JudgingStats()

    monkeypatch.setattr(runner, "run", spy)
    monkeypatch.setattr(
        "citypods.compute.llm.dispatch_v2_learned_input_ratio", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "citypods.judging.probes.load_probes", lambda spec, root=None: _probes(True)
    )
    for block in (None, {"enabled": False}, {"enabled": True, "per_pass": 3}):
        ctx = _stage_ctx(enabled=True)
        if block is not None:
            ctx.judging_config["probes"] = block
        ep = _episode()
        ep.transcript_key, ep.transcript_format = "t.vtt", "vtt"
        stages.JudgeStage().process(None, SimpleNamespace(slug="x"), [ep], ctx)
    assert [(bool(j.probes), j.probes_per_pass) for j in seen] == [
        (False, 0),
        (False, 0),
        (True, 3),
    ]


# ---- sibling choice by load (review/53 PR4 follow-up, 2026-10-16) ---------------------------


def test_the_sibling_slot_is_a_pool_of_independent_candidates():
    sibling = LANES["judge:sibling"]
    assert sibling_candidates(None, sibling, FAMILIES) == (GEMMA_31B, GEMMA_26B)
    assert sibling_candidates(None, sibling, FAMILIES, allow_all_slots=True) == (
        GEMMA_31B,
        GEMMA_26B,
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
    )
    assert sibling_candidates(GEMINI, sibling, FAMILIES) == (
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
    )
    assert sibling_candidates("acme/new-model", sibling, FAMILIES) == ()
    assert sibling_for(None, sibling, FAMILIES) == GEMMA_31B


def test_gemma_sibling_packets_fit_the_ai_studio_minute_budget():
    # The Worker reserves estimate x input ratio (1.4) plus the forecast output (about 1,900)
    # against a 14,400-token minute budget; a larger packet could never be admitted there.
    for model in (GEMMA_31B, GEMMA_26B):
        ceiling, _items = runner.SIBLING_CEILINGS[model]
        assert ceiling * 1.4 + 1_900 <= 14_400


def test_a_new_subject_goes_to_the_least_loaded_candidate_and_keeps_it():
    ctx = _ctx(FakeDispatch())
    candidates = (GEMMA_31B, GEMMA_26B)
    assert runner._pick_sibling(candidates, set(), ctx) == GEMMA_31B  # tie: lane order
    ctx.sibling_recipes[GEMMA_31B] = {f"r{i}" for i in range(40)}
    assert runner._pick_sibling(candidates, set(), ctx) == GEMMA_26B
    # A subject already judged (or in flight) by 31b keeps it, however loaded it is.
    assert runner._pick_sibling(candidates, {GEMMA_31B}, ctx) == GEMMA_31B
    # A model with no usable routes is skipped while another has some.
    ctx.sibling_recipes.clear()
    ctx.sibling_assigned.clear()
    ctx.sibling_headroom = {GEMMA_31B: 2.0, GEMMA_26B: 0.0}
    assert runner._pick_sibling(candidates, set(), ctx) == GEMMA_31B


def test_assignments_in_one_pass_spread_across_candidates_by_headroom():
    ctx = _ctx(FakeDispatch())
    ctx.sibling_headroom = {GEMMA_31B: 2.0, GEMMA_26B: 1.0}
    picks = [runner._pick_sibling((GEMMA_31B, GEMMA_26B), set(), ctx) for _ in range(75)]
    assert picks.count(GEMMA_31B) == 50 and picks.count(GEMMA_26B) == 25


def test_a_pass_sends_new_work_to_the_candidate_with_headroom_and_never_switches():
    dispatch = FakeDispatch()
    ep = _episode(llm=[])
    first = runner.run([ep], _ctx(dispatch, sibling_headroom={GEMMA_31B: 0.0, GEMMA_26B: 1.0}))
    assert first.counts["packets:sibling"] == 1
    [packet] = [p for p, _ in dispatch.submitted.values() if p.role == "sibling"]
    assert packet.judge_model == GEMMA_26B
    # The packet is in flight under 26b; 31b regaining headroom must not re-ask the same
    # question of a second judge.
    again = runner.run([ep], _ctx(dispatch, sibling_headroom={GEMMA_31B: 3.0, GEMMA_26B: 0.0}))
    assert again.counts["packets:sibling"] == 0
    dispatch.answer(anchor_p=0.9)
    runner.run([ep], _ctx(dispatch, sibling_headroom={GEMMA_31B: 3.0, GEMMA_26B: 0.0}))
    models = {r["judge_model"] for r in _tag_judgments(ep) if r["judge_role"] == "sibling"}
    assert models == {GEMMA_26B}


# ---- a storage outage while collecting must not abort the lane (run 38971148564, 2026-10-16) ----


def _unavailable_dispatch(dispatch, down):
    """A look_up that raises StorageReadUnavailable while ``down`` is truthy."""

    def look_up(recipe):
        if down["on"]:
            raise StorageReadUnavailable(f"state/llm_deferred/judge-{recipe}.json", OSError("x"))
        return dispatch.records.get(recipe)

    return look_up


def test_an_unreadable_record_keeps_its_marker_and_never_aborts_the_pass():
    dispatch = FakeDispatch()
    down = {"on": False}
    ep = _episode(llm=[])
    runner.run([ep], _ctx(dispatch, max_outstanding={"judge:sibling": 5}))
    assert _all_pending(ep)
    dispatch.answer(anchor_p=0.9)
    down["on"] = True
    ctx = _ctx(dispatch, max_outstanding={"judge:anchor": 5, "judge:sibling": 5})
    ctx.look_up = _unavailable_dispatch(dispatch, down)
    stats = runner.run([ep], ctx)  # does not raise
    assert stats.counts["lookup_unavailable"] >= 1
    assert _all_pending(ep)  # the markers stay for a later pass
    assert not _tag_judgments(ep)
    # The unreadable packets still count against the outstanding limits.
    assert stats.counts["outstanding:judge:anchor"] >= 1
    assert stats.counts["outstanding:judge:sibling"] >= 1
    # Storage recovers: the answers are collected.
    down["on"] = False
    ctx2 = _ctx(dispatch)
    ctx2.look_up = _unavailable_dispatch(dispatch, down)
    recovered = runner.run([ep], ctx2)
    assert (
        recovered.counts["judgments_appended"] >= 1 and not recovered.counts["lookup_unavailable"]
    )


class _FakeClock:
    """A clock the runner's sleeps and the (slow, failing) reads advance together."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(runner, "_monotonic", lambda: self.now)
        monkeypatch.setattr(runner, "_sleep", self.sleep)

    def sleep(self, seconds):
        self.now += seconds


def test_a_permanent_outage_waits_a_bounded_time_then_skips_the_rest(monkeypatch):
    dispatch = FakeDispatch()
    ep = _episode(llm=[])
    runner.run([ep], _ctx(dispatch))
    clock = _FakeClock(monkeypatch)
    monkeypatch.setattr(runner, "_prefetch_records", lambda *a, **k: {})  # the sequential path
    monkeypatch.setattr(runner, "_MAX_UNREADABLE_STREAK", 2)  # two packets are in flight
    calls = []

    def look_up(recipe):
        calls.append(recipe)
        clock.now += 40.0  # a failed read waits out its own retries
        raise StorageReadUnavailable("state/llm_deferred/x.json", OSError("down"))

    ctx = _ctx(dispatch)
    ctx.look_up = look_up
    stats = runner.run([ep], ctx)  # does not raise
    first_reads = runner._MAX_UNREADABLE_STREAK * 40.0
    # Wall-clock bound: the budget plus at most the one probe that was already running.
    assert clock.now - first_reads <= runner._RECOVERY_WAIT_SECONDS + 40.0
    assert stats.lookup_gave_up and stats.counts["lookup_probe_failed"] >= 1
    assert len(calls) < runner._MAX_UNREADABLE_STREAK + 20
    assert _all_pending(ep)


def test_a_short_outage_is_waited_out_and_the_pass_still_collects(monkeypatch):
    dispatch = FakeDispatch()
    ep = _episode(llm=[])
    runner.run([ep], _ctx(dispatch))
    dispatch.answer(anchor_p=0.9)
    clock = _FakeClock(monkeypatch)
    monkeypatch.setattr(runner, "_prefetch_records", lambda *a, **k: {})  # the sequential path
    monkeypatch.setattr(runner, "_MAX_UNREADABLE_STREAK", 2)  # two packets are in flight
    failures = {"left": runner._MAX_UNREADABLE_STREAK + 2}  # the trip, then two failed probes

    def look_up(recipe):
        if failures["left"] > 0:
            failures["left"] -= 1
            raise StorageReadUnavailable("state/llm_deferred/x.json", OSError("blip"))
        return dispatch.records.get(recipe)

    ctx = _ctx(dispatch)
    ctx.look_up = look_up
    stats = runner.run([ep], ctx)
    assert stats.counts["lookup_recovered"] == 1 and not stats.counts["lookup_skipped"]
    assert stats.counts["judgments_appended"] >= 1
    # Two failed probes, then a third that reads: three probe intervals of waiting.
    assert stats.counts["lookup_probe_failed"] == 2
    assert clock.now == 3 * runner._RECOVERY_PROBE_SECONDS


# ---- pending records are read in parallel, within a budget (slow runner storage, 2026-10-17) ----


def _pending_episodes(count):
    dispatch = FakeDispatch()
    episodes = [_episode(uid=f"ep-{i}") for i in range(count)]
    runner.run(episodes, _ctx(dispatch))
    return dispatch, episodes


def test_pending_records_are_read_concurrently_and_collected():
    import threading

    dispatch, episodes = _pending_episodes(6)
    dispatch.answer(anchor_p=0.9)
    threads: set[int] = set()
    gate = threading.Barrier(2, timeout=5)

    def look_up(recipe):
        threads.add(threading.get_ident())
        try:
            gate.wait()  # two reads must be in flight together for this to pass
        except threading.BrokenBarrierError:
            pass
        return dispatch.records.get(recipe)

    ctx = _ctx(dispatch)
    ctx.look_up = look_up
    stats = runner.run(episodes, ctx)
    assert len(threads) >= 2
    assert stats.counts["prefetch_records"] >= 2 and not stats.counts["prefetch_failed"]
    assert stats.counts["judgments_appended"] >= 1


def test_a_blip_during_the_prefetch_is_waited_out_and_the_rest_retried(monkeypatch):
    dispatch, episodes = _pending_episodes(4)
    dispatch.answer(anchor_p=0.9)
    clock = _FakeClock(monkeypatch)
    calls = {"n": 0}

    def look_up(recipe):
        calls["n"] += 1
        if calls["n"] <= runner._MAX_UNREADABLE_STREAK + 1:  # the trip, then one failed probe
            raise StorageReadUnavailable("state/llm_deferred/x.json", OSError("blip"))
        return dispatch.records.get(recipe)

    ctx = _ctx(dispatch)
    ctx.look_up = look_up
    stats = runner.run(episodes, ctx)
    assert stats.counts["prefetch_failed"] >= runner._MAX_UNREADABLE_STREAK
    assert stats.counts["lookup_recovered"] == 1 and not stats.counts["lookup_skipped"]
    assert stats.counts["judgments_appended"] >= 1
    # Reads already in flight when it tripped may absorb the extra failure, so one or two probes.
    assert runner._RECOVERY_PROBE_SECONDS <= clock.now <= 2 * runner._RECOVERY_PROBE_SECONDS


def test_a_prefetch_during_a_full_outage_gives_up_after_the_recovery_wait(monkeypatch):
    dispatch, episodes = _pending_episodes(4)
    clock = _FakeClock(monkeypatch)
    calls = []

    def look_up(recipe):
        calls.append(recipe)
        raise StorageReadUnavailable("state/llm_deferred/x.json", OSError("down"))

    ctx = _ctx(dispatch)
    ctx.look_up = look_up
    stats = runner.run(episodes, ctx)  # does not raise
    # A few failed reads trip it, the bounded wait probes, and the rest are never read one by one.
    probes = int(runner._RECOVERY_WAIT_SECONDS / runner._RECOVERY_PROBE_SECONDS)
    assert len(calls) <= runner._PREFETCH_WORKERS + probes + runner._MAX_UNREADABLE_STREAK
    assert clock.now == runner._RECOVERY_WAIT_SECONDS
    assert stats.counts["lookup_unavailable"] >= 2 and stats.counts["judgments_appended"] == 0
    assert all(_all_pending(ep) for ep in episodes)


def test_reads_still_running_at_the_budget_leave_their_markers_pending(monkeypatch):
    import threading

    dispatch, episodes = _pending_episodes(4)
    release = threading.Event()

    def look_up(recipe):
        release.wait(timeout=10)  # a stalled connection
        return dispatch.records.get(recipe)

    monkeypatch.setattr(runner, "_PREFETCH_BUDGET_SECONDS", 0.2)
    ctx = _ctx(dispatch)
    ctx.look_up = look_up
    try:
        stats = runner.run(episodes, ctx)  # returns at the budget, does not wait for the reads
    finally:
        release.set()
    assert stats.counts["prefetch_timed_out"] >= 1
    assert all(_all_pending(ep) for ep in episodes)
    assert stats.counts["still_pending"] >= len(episodes)


# ---- packet ceilings follow what the Worker will admit (review/55 piece 2) --------------------


def test_sibling_packets_track_the_workers_packing_ceiling():
    default = runner.SIBLING_CEILINGS[GEMMA_31B][0]
    # No Worker figure: the configured safe default.
    assert runner._sibling_backend(GEMMA_31B).max_total_tokens == default
    assert runner._sibling_backend(GEMMA_31B, {}).max_total_tokens == default
    # A tighter Worker ceiling shrinks packets (90% of it)...
    assert runner._sibling_backend(GEMMA_31B, {GEMMA_31B: 6_000}).max_total_tokens == 5_400
    # ...a roomier one grows them, but never past 1.5x the default...
    assert runner._sibling_backend(GEMMA_31B, {GEMMA_31B: 20_000}).max_total_tokens == int(
        default * runner.PACK_CEILING_GROWTH
    )
    # ...and never above the safe share of what the Worker admits, however small.
    assert runner._sibling_backend(GEMMA_31B, {GEMMA_31B: 500}).max_total_tokens == 450
    # The item cap is untouched.
    assert (
        runner._sibling_backend(GEMMA_31B, {GEMMA_31B: 6_000}).max_items
        == (runner.SIBLING_CEILINGS[GEMMA_31B][1])
    )


def test_chat_packet_size_matches_enqueue_estimate_and_boundary():
    from citypods.compute.llm import _job_schema, contract_payload, structured_output_tokens
    from citypods.compute.llm_policy import estimate_tokens as estimate_messages
    from citypods.compute.structured import response_model

    backend = ChatJudgeBackend(max_total_tokens=10_000, max_items=25)
    items = (_item("size-a", 400), _item("size-b", 400))
    packet = Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", items)
    job = backend.build(packet)
    # The job's minimum list lengths are part of what is sent, so they are part of the size.
    sent = contract_payload("judge-answers-v5")
    sent["schema"] = _job_schema(job, response_model("judge-answers-v5"))
    estimate = estimate_messages(job.inputs["messages"]) + structured_output_tokens(sent)
    assert backend.packet_input_estimate(items) == estimate
    backend.max_total_tokens = estimate
    result = pack(
        [[i] for i in items],
        backend,
        purpose=packet.purpose,
        role=packet.role,
        judge_model=packet.judge_model,
    )
    assert len(result.packets) == 1
    backend.max_total_tokens = estimate - 1
    result = pack(
        [[i] for i in items],
        backend,
        purpose=packet.purpose,
        role=packet.role,
        judge_model=packet.judge_model,
    )
    assert [i.qid for p in result.packets for i in p.items] == [i.qid for i in items]
    assert len(result.packets) == 2


def test_qwen_packet_near_worker_ceiling_fits_worker_admission(monkeypatch):
    """Regression for #3296: qwen packing must reserve output and count the real contract."""
    from citypods.compute import token_count
    from citypods.compute.llm import contract_payload
    from citypods.judging.backends import CHAT_JUDGE_OUTPUT_RESERVATION

    qwen = "qwen/qwen3.8-27b"
    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "1")
    monkeypatch.setattr(token_count, "_ENCODERS", {})
    monkeypatch.setattr(token_count, "_COUNTS", {})
    monkeypatch.setattr(token_count, "_LEARNED_OFFSETS", {})
    # A tokenizer that makes about 1.2 tokens per chars/4 unit, close to Qwen's ratio.
    monkeypatch.setattr(
        token_count, "_load", lambda _spec: lambda text: max(1, len(text) * 3 // 10)
    )
    # Worker preflight with output_budget=2048 on the 7,000-token burst route.
    raw_ceiling = 4_314  # floor(4,952 / packing ratio)
    token_limit = 4_952
    backend = runner._sibling_backend(
        qwen,
        {qwen: raw_ceiling},
        {qwen: token_limit},
    )
    assert backend.counting_model == qwen
    assert backend.output_reservation == CHAT_JUDGE_OUTPUT_RESERVATION
    assert backend.max_total_tokens <= token_limit

    items = [_item(f"qwen-near-{i}", 330) for i in range(30)]
    result = pack(
        [[item] for item in items],
        backend,
        purpose="judge:sibling",
        role="sibling",
        judge_model=qwen,
    )
    assert result.payload_too_large == 0
    assert len(result.packets) >= 2
    contract = contract_payload("judge-answers-v5")
    sizes = []
    for packet in result.packets:
        size = backend.packet_input_estimate(packet.items)
        sizes.append(size)
        assert size <= backend.max_total_tokens
        raw_count = token_count.count_input_tokens(qwen, backend._messages(packet.items), contract)
        assert raw_count is not None
        # The job enqueue sends this raw count (without offset) with the packet.
        assert raw_count <= token_limit
        # Worker counted admission: input + output must stay inside the 7,000 burst.
        assert raw_count + backend.output_reservation <= 7_000
        assert raw_count <= 7_000
    # Packing fills close to the ceiling, not just to a tiny safe size.
    assert max(sizes) >= int(backend.max_total_tokens * 0.9)


def test_gemma_indivisible_over_target_item_is_preserved_for_same_model_overflow():
    from citypods.judging.runner import _sibling_backend

    backend = _sibling_backend("google/gemma-4-31b-it", {"google/gemma-4-31b-it": 4000})
    item = _item("large-intact", 5000)
    result = pack(
        [[item]],
        backend,
        purpose="judge:sibling",
        role="sibling",
        judge_model="google/gemma-4-31b-it",
    )
    assert result.payload_too_large == 0
    assert len(result.packets) == 1
    assert result.packets[0].items == (item,)
    assert backend.packet_input_estimate((item,)) > backend.max_total_tokens
    assert not _sibling_backend("other-model").allow_single_item_overflow


def test_gemma_indivisible_item_beyond_all_route_contexts_stays_blocked():
    from citypods.judging.runner import _sibling_backend

    backend = _sibling_backend("google/gemma-4-31b-it", {"google/gemma-4-31b-it": 4000})
    assert backend.overflow_input_limit and backend.overflow_input_limit > 5000
    item = _item("impossible", backend.overflow_input_limit + 1000)
    result = pack(
        [[item]],
        backend,
        purpose="judge:sibling",
        role="sibling",
        judge_model="google/gemma-4-31b-it",
    )
    assert result.payload_too_large == 1
    assert not result.packets


def test_typed_chat_contract_requires_the_answer_field_for_every_kind():
    import pytest

    from citypods.compute.structured import response_model

    ensure_contract()
    contract = response_model("judge-answers-v3")
    for kind, field, value in (
        ("validate", "verdict", True),
        ("gate", "verdict", False),
        ("grade", "level", 2),
        ("choose", "choice", "B"),
    ):
        answer = {"id": "q", "reason": '"copied evidence passage"', "kind": kind, field: value}
        contract.model_validate({"answers": [answer]})
        for invalid in ({k: v for k, v in answer.items() if k != field}, {**answer, field: None}):
            with pytest.raises(ValueError):
                contract.model_validate({"answers": [invalid]})
    with pytest.raises(ValueError):
        contract.model_validate({"answers": [{**answer, "choice": "Option B"}]})


def test_a_reply_that_repeats_ids_keeps_its_agreeing_answers():
    import pytest

    from citypods.compute.structured import response_model

    ensure_contract()
    contract = response_model("judge-answers-v3")

    def row(qid, verdict, reason="copied evidence passage"):
        return {"id": qid, "reason": reason, "kind": "validate", "verdict": verdict}

    # A looping reply: identical judgments count once, wording aside; "b" is answered both ways.
    reply = contract.model_validate(
        {"answers": [row("a", True), row("b", True), row("a", True, "other"), row("b", False)]}
    )
    assert [(answer.id, answer.verdict) for answer in reply.answers] == [("a", True)]
    # Nothing left to keep: the reply still fails as a whole.
    with pytest.raises(ValueError):
        contract.model_validate({"answers": [row("b", True), row("b", False)]})


def test_typed_choose_reply_maps_both_orders_to_subjects_and_rejects_wrong_kind():
    subjects = tuple(Subject("moment", f"s{i}", "ep", "g", None, {}) for i in range(2))
    question = QuestionSpec("best", "choose", "Pick one")
    items = tuple(
        Item(
            question,
            "T1",
            make_evidence("T1", "e"),
            subjects,
            options=choose_options(subjects, reverse=reverse),
            order="_r" if reverse else "",
        )
        for reverse in (False, True)
    )
    packet = Packet("judge:sibling", "sibling", "google/gemma-4-31b-it", items)
    backend = ChatJudgeBackend(max_total_tokens=10_000, max_items=25)
    answers = [
        {
            "id": item.qid,
            "reason": '"copied evidence passage"',
            "kind": "choose",
            "choice": "B" if item.order else "A",
        }
        for item in items
    ]
    output = {"choices": [{"message": {"content": json.dumps({"answers": answers})}}]}
    rows = backend.parse(packet, output)
    assert len(rows) == 4 and {row["value"] for _, row in rows} == {"s0"}
    answers[0] = {"id": items[0].qid, "reason": "e", "kind": "validate", "verdict": True}
    output["choices"][0]["message"]["content"] = json.dumps({"answers": answers})
    assert len(backend.parse(packet, output)) == 2


# ---- Gemini Decision 1 anchor (review/58 WP9) --------------------------------------------------

DECISION = "gemini/gemini-decision-1"
JEV = "typesafe/jev-1.13"
NEMOTRON = "openrouter/nvidia/nemotron-3.5-super-vl:free"
DECISION_FIXTURE = Path(__file__).parent / "fixtures" / "gemini_decision" / "answers_shape.json"


def _decision_ctx(dispatch, **extra):
    return dataclasses.replace(_ctx(dispatch, **extra), anchor=DECISION_ANCHOR_LANE)


def _decision_answer(kind):
    answers = json.loads(DECISION_FIXTURE.read_text())["answers"]
    return next(v for v in answers.values() if v["type"] == kind)


def test_the_repository_anchor_is_gemini_decision_1_on_its_own_backend():
    from citypods.judging.backends import (
        DECISION_ROUTE_ID,
        DecisionBackend,
        anchor_backend_class,
    )

    # Gemini first; Perplexity Decider is the second anchor (enabled 2026-11-14, review/58 12.9).
    assert REPO_ANCHOR_LANE.models == (DECISION, "perplexity/pplx-decider-v1.3")
    assert anchor_backend_class(DECISION) is DecisionBackend
    assert anchor_backend_class(JEV) is JevBackend  # JEV answers already in flight still parse
    with pytest.raises(ValueError, match="no anchor backend"):
        anchor_backend_class("acme/judge")
    assert DecisionBackend.route_id == DECISION_ROUTE_ID
    assert DecisionBackend.output_reservation == 1


def test_the_decision_sizing_constants_match_the_route_catalog():
    """The ceiling is what one request may use of a minute's quota, not the full context."""
    import yaml

    from citypods.judging.backends import DECISION_HARD_INPUT_CEILING, DECISION_ROUTE_ID

    root = Path(__file__).parent.parent
    raw = yaml.safe_load((root / "config" / "provider_limits.yml").read_text())
    raw_routes = {r["route_id"]: r for r in raw["routes"] if r.get("model") == DECISION}
    compiled = root / "citypods" / "compute" / "llm_routes.json"
    catalog = json.loads(compiled.read_text())
    routes = {r["route_id"]: r for r in catalog["routes"] if r.get("model") == DECISION}
    assert set(routes) == {DECISION_ROUTE_ID, "gemini_decision_1_secondary"}
    for route_id, route in routes.items():
        assert route["api_shape"] == "decisions"
        assert route["request_path"] == "/v1beta/decisions"
        assert route["hard_input_ceiling"] == DECISION_HARD_INPUT_CEILING
        # One request may use the burst; calls sharing a minute are held to the compiled tpm.
        assert route["burst_tokens"] >= DECISION_HARD_INPUT_CEILING
        assert route["admits_on_estimate"] is True
        assert route["input_context_limit"] > 0
        assert route["input_context_limit"] == raw_routes[route_id]["input_context_limit"]
        assert route["transports"] == []  # Worker only: never a chat canary or probe


def test_decision_packets_carry_the_jev_payload_under_their_own_identity():
    from citypods.judging.backends import DecisionBackend

    subjects = tuple(Subject("moment", f"s{i}", "ep", "ep", None, {}) for i in range(2))
    levels = ("1", "2", "3", "4", "5")
    items = (
        Item(
            QuestionSpec("supported", "validate", "x"), "T1", make_evidence("T1", "e"), subjects[:1]
        ),
        Item(
            QuestionSpec("usefulness", "grade", "x", levels),
            "T1",
            make_evidence("T1", "e"),
            subjects[:1],
        ),
        Item(
            QuestionSpec("best", "choose", "x"),
            "T1",
            make_evidence("T1", "A: q"),
            subjects,
            options=choose_options(subjects, reverse=False),
        ),
    )
    gemini = Packet("judge:anchor", "anchor", DECISION, items)
    jev = Packet("judge:anchor", "anchor", JEV, items)
    # The same items asked of the new anchor are a new recipe; JEV's hashes are untouched.
    assert gemini.recipe_hash != jev.recipe_hash
    job = DecisionBackend().build(gemini)
    assert job.inputs["systemone"] == JevBackend().build(jev).inputs["systemone"]
    assert job.inputs["max_tokens"] == 1
    assert job.inputs["llm_policy"].allowed_models == (DECISION,)
    # The reply as the Worker hands it back: answers under the asked qids (fixture by type).
    output = {
        "answers": {
            items[0].qid: _decision_answer("noul"),
            items[1].qid: _decision_answer("score"),
            items[2].qid: _decision_answer("choice"),
        }
    }
    rows = DecisionBackend().parse(gemini, output)
    by_q = {}
    for _subject, row in rows:
        by_q.setdefault(row["question_id"], []).append(row)
    assert all(row["judge_model"] == DECISION for _s, row in rows)
    noul = by_q["supported"][0]
    assert noul["value"] == pytest.approx(0.87) and noul["confidence"] == pytest.approx(0.74)
    assert by_q["usefulness"][0]["value"] == pytest.approx(2.4)
    assert {row["value"] for row in by_q["best"]} == {dict(items[2].options)["B"]}
    # A score given as the level's own text reads as its index; anything else gives no row.
    named = {**output["answers"], items[1].qid: {"type": "score", "score": "4"}}
    rows = DecisionBackend().parse(gemini, {"answers": named})
    assert [r["value"] for _s, r in rows if r["question_id"] == "usefulness"] == [3.0]
    bad = {**output["answers"], items[1].qid: {"type": "score", "score": "nine"}}
    rows = DecisionBackend().parse(gemini, {"answers": bad})
    assert not [r for _s, r in rows if r["question_id"] == "usefulness"]


def test_decision_packets_fit_the_route_ceiling_as_the_producer_estimates_them():
    from citypods.judging.backends import DECISION_HARD_INPUT_CEILING, DecisionBackend

    backend = DecisionBackend(1.0)
    assert backend.max_total_tokens == int(DECISION_HARD_INPUT_CEILING / 1.05)
    units = [[_escaped_item(f"s{i}", 900)] for i in range(120)]
    result = pack(units, backend, purpose="judge:anchor", role="anchor", judge_model=DECISION)
    assert result.packets and result.payload_too_large == 0
    for packet in result.packets:
        assert _wire_tokens(backend, packet) <= DECISION_HARD_INPUT_CEILING


def test_decision_packets_stay_in_characters_whatever_the_tokenizer_says():
    from citypods.judging.backends import DecisionBackend

    backend = DecisionBackend(1.0)
    before = backend.max_total_tokens
    backend.use_token_counts(DECISION, token_limit=10_000)
    assert backend.counting_model is None
    assert backend.max_total_tokens == before


def test_a_google_anchor_judges_no_google_entry_and_takes_no_google_sibling():
    """Independence (review/49 4c) across all judges: the Gemini anchor and the Gemma sibling are
    both ``google``, so a rule candidate's sibling moves to the non-Google slot and the
    Gemini-produced tag gets no anchor at all. Nothing is relaxed."""
    dispatch = FakeDispatch()
    ep = _episode()
    first = runner.run([ep], _decision_ctx(dispatch))
    assert first.counts["no_independent_anchor"] == 1
    assert first.counts["packets:anchor"] == 1
    assert {packet.judge_model for packet, _job in dispatch.submitted.values()} == {
        DECISION,
        NEMOTRON,
    }
    dispatch.answer(anchor_p=0.9)
    runner.run([ep], _decision_ctx(dispatch))
    [rule] = [s for s in _subjects(ep) if s.payload.get("source_kind") == "rule"]
    [llm] = [s for s in _subjects(ep) if s.payload.get("source_kind") == "llm"]
    rule_judges = {(r["judge_role"], r["judge_model"]) for r in ledger.judgments(rule)}
    assert rule_judges == {("anchor", DECISION), ("sibling", NEMOTRON)}
    assert {(r["judge_role"], r["judge_model"]) for r in ledger.judgments(llm)} == {
        ("sibling", NEMOTRON)
    }
    kwargs = {
        "anchor": DECISION_ANCHOR_LANE,
        "sibling": LANES["judge:sibling"],
        "families": FAMILIES,
        "all_tiers_sample_rate": 0.0,
    }
    assert not runner.episode_needs_judging(ep, [task("tag")], **kwargs)


def test_jev_judgments_stay_and_its_queued_packets_stop_holding_anchor_room():
    """The swap invalidates nothing: a JEV answer already recorded, or collected after the swap,
    stays under JEV's identity. A JEV packet still queued can never be answered, so it is let go
    and holds none of the new anchor's outstanding room."""
    answered = FakeDispatch()
    ep = _episode(llm=[])
    runner.run([ep], _ctx(answered))  # the JEV era
    answered.answer(anchor_p=0.9)
    swapped = runner.run([ep], _decision_ctx(answered))
    [subject] = _subjects(ep)
    jev_rows = [r for r in ledger.judgments(subject) if r["judge_model"] == JEV]
    assert jev_rows and all(r["judge_role"] == "anchor" for r in jev_rows)
    # Gemini judges the subject afresh under its own identity: the two are never pooled.
    assert swapped.counts["packets:anchor"] == 1

    queued = FakeDispatch()
    ep2 = _episode(uid="ep-2", llm=[])
    runner.run([ep2], _ctx(queued))
    jev_recipe = next(r for r, (p, _j) in queued.submitted.items() if p.judge_model == JEV)
    queued.submitted.clear()
    stats = runner.run([ep2], _decision_ctx(queued, max_outstanding={"judge:anchor": 1}))
    assert stats.counts["retired_anchor_pending_dropped"] == 1
    assert jev_recipe not in stats.outstanding.get("judge:anchor", set())
    assert stats.counts["packets:anchor"] == 1  # the room was not held by the JEV packet
    [subject2] = _subjects(ep2)
    assert not [m for m in ledger.pending(subject2) if m.get("judge_model") == JEV]


def test_adjudication_ignores_a_sibling_reading_of_the_anchors_family():
    """A Gemma reading recorded under the JEV anchor is not independent of the Gemini anchor."""
    from citypods.judging.adjudication import due_questions

    ep = _episode(uid="adj", llm=[])
    [subject] = _subjects(ep)

    def add(role, model, value):
        assert ledger.append_judgment(
            subject,
            {
                "task": "tag",
                "subject_id": subject.subject_id,
                "question_id": "supported",
                "kind": "validate",
                "judge_model": model,
                "judge_role": role,
                "prompt_version": "1",
                "context_tier": "T1",
                "evidence_digest": "d",
                "packet_id": f"p-{model}",
                "sample": "routine",
                "value": value,
                "judged_at": "2026-11-12T00:00:00+00:00",
            },
        )

    add("anchor", DECISION, 0.95)
    add("sibling", GEMMA_31B, False)  # disagrees, but shares the anchor's family
    spec = task("tag")
    kwargs = {"anchor_model": DECISION, "calibration_rate": 0.0}
    assert [d.sample for d in due_questions(subject, spec, **kwargs)] == ["contested"]
    assert due_questions(subject, spec, families=FAMILIES, **kwargs) == []
    add("sibling", NEMOTRON, False)  # an independent sibling that disagrees
    assert [d.sample for d in due_questions(subject, spec, families=FAMILIES, **kwargs)] == [
        "contested"
    ]


def test_the_report_pairs_each_anchor_with_its_own_independent_sibling():
    """JEV keeps its historical Gemma pair after a Nemotron reading lands; Gemini never pairs
    with Gemma (same family) and waits for Nemotron."""
    from citypods.judging.report import summarize

    def row(role, model, value):
        return {
            "judge_role": role,
            "judge_model": model,
            "kind": "validate",
            "question_id": "supported",
            "context_tier": "T1",
            "value": value,
            "sample": "routine",
            "judged_at": "2026-11-12T00:00:00+00:00",
        }

    def report(judgments):
        record = {
            "published": "2026-11-01",
            "llm_tag_candidates": [{"id": "a"}],
            "judging": {"subjects": {"a": {"task": "tag", "judgments": judgments}}},
        }
        return summarize([record], families=FAMILIES)["agreement"]

    before = [
        row("anchor", JEV, 0.9),
        row("sibling", GEMMA_31B, True),
        row("anchor", DECISION, 0.1),
    ]
    agreement = report(before)
    assert agreement[JEV]["tag:supported@T1"] == {"agree": 1, "pairs": 1, "rate": 1.0}
    assert DECISION not in agreement  # only a Google sibling so far: no independent pair

    agreement = report([*before, row("sibling", NEMOTRON, False)])
    assert agreement[JEV]["tag:supported@T1"] == {"agree": 1, "pairs": 1, "rate": 1.0}
    assert agreement[DECISION]["tag:supported@T1"] == {"agree": 1, "pairs": 1, "rate": 1.0}


# ---- sibling roster after Gemma (review/58 12.6) ----

QWEN = "qwen/qwen3.8-27b"
DECIDER_SIBLING = "perplexity/pplx-decider-v1.3"
KIMI = "kimi-k3.2-flash"
SECOND_POOL = (DECIDER_SIBLING, QWEN, KIMI)


def _repo_sibling_ctx(dispatch, **extra):
    return dataclasses.replace(_decision_ctx(dispatch, **extra), sibling=REPO_SIBLING_LANE)


def test_the_repository_sibling_lane_has_no_google_judge_and_a_fallback_pool():
    """Nemotron judges every entry it is independent of; the second pool only what it cannot."""
    from citypods.judging.families import sibling_candidates

    lane = REPO_SIBLING_LANE
    assert lane.models == (NEMOTRON, *SECOND_POOL)
    assert not {FAMILIES[m] for m in lane.models} & {"google"}
    google = frozenset({"google"})
    assert sibling_candidates(GEMINI, lane, FAMILIES, exclude_families=google) == (NEMOTRON,)
    assert sibling_candidates(NEMOTRON, lane, FAMILIES, exclude_families=google) == SECOND_POOL
    assert sibling_candidates("rule:7", lane, FAMILIES, exclude_families=google) == (NEMOTRON,)


def test_a_nemotron_produced_entry_gets_a_second_slot_sibling():
    dispatch = FakeDispatch()
    ep = _episode(tags=[], llm=[_llm_tag(provider_model=NEMOTRON)])
    stats = runner.run([ep], _repo_sibling_ctx(dispatch))
    assert stats.counts["no_independent_sibling"] == 0
    chosen = {p.judge_model for p, _j in dispatch.submitted.values() if p.role == "sibling"}
    assert chosen == {DECIDER_SIBLING}


def test_a_decision_siblings_disagreement_is_stored_as_a_vote_and_contested():
    from citypods.judging import adjudication

    dispatch = FakeDispatch()
    ep = _episode(tags=[], llm=[_llm_tag(provider_model=NEMOTRON)])
    runner.run([ep], _repo_sibling_ctx(dispatch))
    [(packet, job)] = [v for v in dispatch.submitted.values() if v[0].role == "sibling"]
    assert packet.judge_model == DECIDER_SIBLING
    assert job.inputs["llm_policy"].purpose == "judge:sibling"
    assert "systemone" in job.inputs and "messages" not in job.inputs
    dispatch.answer(anchor_p=0.9, sibling=False)
    stats = runner.run([ep], _repo_sibling_ctx(dispatch))
    [subject] = _subjects(ep)
    [row] = [r for r in ledger.judgments(subject) if r["judge_role"] == "sibling"]
    assert row["value"] is False and row["probability"] == 0.1
    assert row["quote_valid"] is None
    assert stats.counts["quote_invalid"] == stats.counts["quote_unchecked"] == 0
    [due] = adjudication.due_questions(
        subject,
        task("tag"),
        anchor_model=DECISION,
        calibration_rate=0.0,
        families=FAMILIES,
    )
    assert due.sample == adjudication.CONTESTED


@pytest.mark.parametrize(
    ("task_name", "question_id", "probability", "vote"),
    [
        ("tag", "supported", 0.22, True),
        ("tag", "supported", 0.21, False),
        ("moment", "supported", 0.3, False),
        ("moment", "publishable", 0.3, False),
    ],
)
def test_a_decision_siblings_vote_threshold(task_name, question_id, probability, vote):
    from citypods.judging.tasks import Evidence

    question = task(task_name).question(question_id)
    subject = Subject(task_name, "s", "ep", None, None, {})
    item = Item(question, "T1", Evidence("T1", "text", "d"), (subject,), "routine")
    packet = Packet("judge:sibling", "sibling", DECIDER_SIBLING, (item,))
    output = {"answers": {item.qid: {"noul": probability}}}
    [(_, row)] = runner._sibling_backend(DECIDER_SIBLING).parse(packet, output)
    assert row["value"] is vote and row["probability"] == probability


@pytest.mark.parametrize(("worker", "expected"), [(None, None), (20_000, 18_000), (90_000, None)])
def test_a_decision_siblings_packets_stay_under_the_workers_ceiling(worker, expected):
    default = runner._sibling_backend(DECIDER_SIBLING).max_total_tokens
    ceilings = {DECIDER_SIBLING: worker} if worker else {}
    backend = runner._sibling_backend(DECIDER_SIBLING, ceilings)
    assert backend.max_total_tokens == (expected or default)
    assert backend.max_question_tokens <= backend.max_total_tokens


def test_a_decision_sibling_counts_tokens_only_against_a_limit_in_tokens(monkeypatch):
    from citypods.judging import backends

    monkeypatch.setattr(backends, "typed_fixed_tokens", lambda *_a, **_k: 100)
    estimate_only = runner._sibling_backend(DECIDER_SIBLING, {DECIDER_SIBLING: 20_000})
    assert estimate_only.counting_model is None
    assert estimate_only.max_total_tokens == 18_000
    with_limit = runner._sibling_backend(
        DECIDER_SIBLING, {DECIDER_SIBLING: 20_000}, {DECIDER_SIBLING: 30_000}
    )
    assert with_limit.counting_model == DECIDER_SIBLING


def test_a_per_model_limit_caps_one_siblings_room_only():
    ctx = _repo_sibling_ctx(
        FakeDispatch(),
        max_outstanding={"judge:sibling": 800},
        sibling_max_outstanding={QWEN: 40},
    )
    ctx.sibling_recipes[QWEN] = {f"r{i}" for i in range(30)}
    runner._apply_backpressure(ctx, runner.JudgingStats())
    assert ctx.sibling_room == {NEMOTRON: 800, DECIDER_SIBLING: 800, QWEN: 10, KIMI: 800}


def test_queued_packets_of_a_removed_sibling_are_let_go_and_its_answers_stay():
    """Gemma 4 31B left the sibling lane: a queued Gemma packet holds no room and is dropped, an
    answer already collected stays under Gemma's identity, and the subject is asked afresh."""
    answered = FakeDispatch()
    ep = _episode(llm=[])
    runner.run([ep], _ctx(answered))  # the Gemma era (Gemma judges the rule candidate)
    answered.answer(anchor_p=0.9)
    runner.run([ep], _repo_sibling_ctx(answered))
    [subject] = _subjects(ep)
    assert {
        r["judge_model"] for r in ledger.judgments(subject) if r["judge_role"] == "sibling"
    } >= {GEMMA_31B}

    queued = FakeDispatch()
    ep2 = _episode(uid="ep-2", llm=[])
    runner.run([ep2], _ctx(queued))
    gemma = next(r for r, (p, _j) in queued.submitted.items() if p.judge_model == GEMMA_31B)
    queued.submitted.clear()
    stats = runner.run([ep2], _repo_sibling_ctx(queued, max_outstanding={"judge:sibling": 1}))
    assert stats.counts["retired_sibling_pending_dropped"] == 1
    assert gemma not in stats.outstanding.get("judge:sibling", set())
    assert {p.judge_model for p, _j in queued.submitted.values() if p.role == "sibling"} == {
        NEMOTRON
    }
    [subject2] = _subjects(ep2)
    assert not [m for m in ledger.pending(subject2) if m.get("judge_model") == GEMMA_31B]


def test_the_repository_config_caps_the_qwen_sibling_below_the_purpose_limit():
    import yaml

    config = yaml.safe_load(Path("config/site_config.yml").read_text())["judging"]
    assert QWEN in REPO_SIBLING_LANE.models
    per_model = config["max_outstanding_per_sibling"]
    assert per_model == {QWEN: 40}
    assert per_model[QWEN] < config["max_outstanding_packets"]["sibling"]


# ---- second anchor and sibling slot reservation (review/58 12.9) ----

DECIDER = "perplexity/pplx-decider-v1.3"
TWO_ANCHOR_LANE = dataclasses.replace(DECISION_ANCHOR_LANE, models=(DECISION, DECIDER))


def _two_anchor_ctx(dispatch, **extra):
    return dataclasses.replace(_repo_sibling_ctx(dispatch, **extra), anchor=TWO_ANCHOR_LANE)


def test_the_repository_runs_the_decider_as_the_second_anchor():
    """Enabled 2026-11-14, then moved into OpenRouter's shared quota pool."""
    from citypods.judging.backends import DECIDER_ROUTE_ID, DeciderBackend, anchor_backend_class

    assert REPO_ANCHOR_LANE.models == (DECISION, DECIDER)
    assert REPO_ANCHOR_LANE.eligible_models == ()
    assert FAMILIES[DECIDER] == "qwen"  # a Qwen3.8-27B checkpoint
    assert anchor_backend_class(DECIDER) is DeciderBackend
    assert DeciderBackend.output_reservation == 1
    compiled = Path(__file__).parent.parent / "citypods" / "compute" / "llm_routes.json"
    [route] = [r for r in json.loads(compiled.read_text())["routes"] if r["model"] == DECIDER]
    assert route["route_id"] == DECIDER_ROUTE_ID == DeciderBackend.route_id
    assert route["upstream_model"] == "perplexity/pplx-decider-v1.3:free"
    assert route["api_shape"] == "openrouter_decisions"
    assert route["request_path"] == "/alpha/decisions"
    assert route["ai_gateway_slug"] == "custom-openrouter-api"
    assert route["provider"] == "openrouter"
    assert route["free"] is True and "rpd" not in route
    assert route["provider_rpd"] == 1000
    assert route["api_base"] == "https://openrouter.ai/api"
    assert route["ai_gateway_chat_path"] == "/v1/chat/completions"
    assert route["hard_input_ceiling"] == DeciderBackend.hard_input_ceiling
    assert route["transports"] == []


def test_a_google_produced_entry_gets_the_second_anchor_and_a_nemotron_sibling():
    dispatch = FakeDispatch()
    ep = _episode(tags=[], llm=[_llm_tag()])  # produced by Gemini
    first = runner.run([ep], _two_anchor_ctx(dispatch))
    assert first.counts["no_independent_anchor"] == 0
    assert first.counts["no_independent_sibling"] == 0
    assert first.counts[f"second_anchor:{DECIDER}"] == 1
    submitted = {(p.role, p.judge_model) for p, _j in dispatch.submitted.values()}
    assert submitted == {("anchor", DECIDER), ("sibling", NEMOTRON)}  # never the qwen sibling
    again = runner.run([ep], _two_anchor_ctx(dispatch))
    assert again.counts["retired_anchor_pending_dropped"] == 0  # an active anchor's packet stays
    dispatch.answer(anchor_p=0.9)
    runner.run([ep], _two_anchor_ctx(dispatch))
    [subject] = _subjects(ep)
    judges = {(r["judge_role"], r["judge_model"]) for r in ledger.judgments(subject)}
    assert judges == {("anchor", DECIDER), ("sibling", NEMOTRON)}
    kwargs = {
        "anchor": TWO_ANCHOR_LANE,
        "sibling": REPO_SIBLING_LANE,
        "families": FAMILIES,
        "all_tiers_sample_rate": 0.0,
    }
    assert not runner.episode_needs_judging(ep, [task("tag")], **kwargs)
    # With one anchor the same entry has none, and nothing is asked of the Decider.
    single = FakeDispatch()
    ep2 = _episode(uid="ep-2", tags=[], llm=[_llm_tag()])
    stats = runner.run([ep2], _repo_sibling_ctx(single))
    assert stats.counts["no_independent_anchor"] == 1
    assert {p.judge_model for p, _j in single.submitted.values()} == {NEMOTRON}


def test_the_first_anchor_keeps_every_entry_it_is_independent_of():
    from citypods.judging.families import anchor_for

    anchors = (DECISION, DECIDER)
    assert anchor_for([None], anchors, FAMILIES) == DECISION
    assert anchor_for([NEMOTRON], anchors, FAMILIES) == DECISION
    assert anchor_for([GEMINI], anchors, FAMILIES) == DECIDER
    assert anchor_for([GEMINI, QWEN], anchors, FAMILIES) is None
    assert anchor_for(["acme/unknown"], anchors, FAMILIES) is None


def test_adjudication_of_a_decider_anchored_entry_excludes_all_three_families():
    from citypods.judging.adjudication import subject_adjudicator

    ep = _episode(uid="adj-2", tags=[], llm=[_llm_tag()])
    [subject] = _subjects(ep)
    assert ledger.append_judgment(
        subject,
        {
            "task": "tag",
            "subject_id": subject.subject_id,
            "question_id": "supported",
            "kind": "validate",
            "judge_model": NEMOTRON,
            "judge_role": "sibling",
            "prompt_version": "1",
            "context_tier": "T1",
            "evidence_digest": "d",
            "packet_id": "p",
            "sample": "routine",
            "value": True,
            "judged_at": "2026-11-14T00:00:00+00:00",
        },
    )
    lane = LANES["judge:adjudicator"]
    model = subject_adjudicator(subject, "supported", lane, FAMILIES, anchor_model=DECIDER)
    assert model is not None
    assert FAMILIES[model] not in {"google", "qwen", "nvidia"}


def test_rule_subjects_stay_out_of_the_second_slot():
    """Rule subjects (94% of all) once balanced into Qwen's slot and filled its per-model room,
    leaving the Nemotron-produced entries only Qwen may judge waiting."""
    dispatch = FakeDispatch()
    rules = [_rule_tag(id=f"rule-{i}") for i in range(30)]
    ep = _episode(tags=rules, llm=[_llm_tag(provider_model=NEMOTRON)])
    stats = runner.run([ep], _repo_sibling_ctx(dispatch))
    assert stats.counts["no_independent_sibling"] == 0
    by_model = {}
    for packet, _job in dispatch.submitted.values():
        if packet.role == "sibling":
            for item in packet.items:
                for subject in item.subjects:
                    by_model.setdefault(packet.judge_model, set()).add(subject.producer_model)
    assert set().union(*(by_model.get(m, set()) for m in SECOND_POOL)) == {NEMOTRON}
    assert NEMOTRON not in by_model[NEMOTRON]


def test_a_rule_subject_keeps_the_second_slot_sibling_it_already_has():
    """CodeRabbit (R2-H): a rule subject Qwen took under the old balancing is not re-asked of
    Nemotron; the first-slot rule applies only to a subject with no sibling yet."""
    ctx = _repo_sibling_ctx(FakeDispatch())
    assert runner._sibling_pool(ctx, "rule:7", DECISION, {QWEN}) == (QWEN,)
    assert runner._sibling_pool(ctx, "rule:7", DECISION, set()) == (NEMOTRON,)
    assert runner._sibling_pool(ctx, "rule:7", DECISION, {GEMMA_31B}) == (NEMOTRON,)
    assert runner._sibling_pool(ctx, NEMOTRON, DECISION, {NEMOTRON}) == SECOND_POOL


@pytest.mark.parametrize("limit, expected", [(2, 2), (36, 4)])  # its own limit; half the cap
def test_a_later_anchor_packs_first_but_takes_only_its_limit(monkeypatch, limit, expected):
    from citypods.judging.backends import DeciderBackend

    monkeypatch.setattr(DeciderBackend, "max_items", 1)  # one packet per item
    dispatch = FakeDispatch()
    eps = [
        _episode(uid=f"ep-{i}", tags=[_rule_tag()], llm=[_llm_tag(id=f"g-{i}")]) for i in range(8)
    ]
    ctx = _two_anchor_ctx(dispatch, max_outstanding={"judge:anchor": 8}, later_anchor_packets=limit)
    stats = runner.run(eps, ctx)
    anchors = [p.judge_model for p, _j in dispatch.submitted.values() if p.role == "anchor"]
    assert anchors[0] == DECIDER  # ahead of the primary's backlog
    assert anchors.count(DECIDER) == expected
    assert anchors.count(DECISION) == 1  # the primary's one packet still goes
    assert stats.counts[f"run_cap_share:{DECIDER}"] == 1


def test_the_judge_census_calls_only_episodes_with_real_work_ready():
    """The census used to call every episode with candidates `ready` for all three roles, so the
    ~16,200 per role it reported were never what a pass visited (~900 episodes with real work)."""
    from citypods.stages import JudgeStage, judge_episode_dirty

    ctx = _stage_ctx(enabled=True)
    ctx.judging_config = {**ctx.judging_config, "all_tiers_sample_rate": 0.0}
    waiting = _episode()
    waiting.uid = "waiting"
    waiting.transcript_key = None
    working = _episode()
    working.uid = "working"
    working.transcript_key = "t.vtt"

    states = {
        (purpose, uid): state
        for purpose, uid, state in JudgeStage().work_items(_city(), [waiting, working], ctx)
    }

    assert {state for (_, uid), state in states.items() if uid == "waiting"} == {"blocked"}
    assert {state for (_, uid), state in states.items() if uid == "working"} == {"ready"}
    assert judge_episode_dirty(working, ctx.judging_config)
    assert not judge_episode_dirty(waiting, ctx.judging_config)


# ---- the `gemma` family (review/60 section 9.5, maintainer decision 2026-11-17) ----------------


def test_gemma_is_its_own_family_and_gemini_stays_google():
    assert {m: f for m, f in REPO_FAMILIES.items() if "gemma" in m} == {
        GEMMA_31B: "gemma",
        GEMMA_26B: "gemma",
    }
    assert REPO_FAMILIES["gemini/gemini-decision-1"] == "google"
    assert all(f == "google" for m, f in REPO_FAMILIES.items() if m.startswith("gemini/"))
    # Only Gemini is google: nothing else in the config was moved into or out of that family.
    assert {m for m, f in REPO_FAMILIES.items() if f == "google"} == {
        m for m in REPO_FAMILIES if m.startswith("gemini/")
    }


def test_no_gemini_model_is_a_sibling_to_the_gemini_anchor():
    sibling = LANES["judge:sibling"]
    anchor_excluded = frozenset({"google"})
    # The rule the config comment states: a google-family sibling is never drawn for a Gemini
    # anchor, from any slot, for any producer.
    for producer in (None, GEMINI, "deepseek/deepseek-v4-flash", GEMMA_31B):
        for candidate in sibling_candidates(
            producer, sibling, REPO_FAMILIES, allow_all_slots=True, exclude_families=anchor_excluded
        ):
            assert REPO_FAMILIES[candidate] != "google"
    # Same check with a Gemini model offered as a sibling: it is refused for the Gemini anchor.
    gemini_sibling = dataclasses.replace(
        sibling,
        models=("gemini/gemini-3.5-flash-lite",),
        slots=(("a", ("gemini/gemini-3.5-flash-lite",)),),
    )
    assert (
        sibling_candidates(None, gemini_sibling, REPO_FAMILIES, exclude_families=anchor_excluded)
        == ()
    )


def test_a_gemma_model_may_sibling_the_gemini_anchor_and_gemini_may_anchor_gemma_entries():
    sibling = LANES["judge:sibling"]
    anchor_excluded = frozenset({"google"})
    # Gemma is a different family from the Gemini anchor, so the anchor's family no longer bars it
    # (it is still absent from the repository's dispatched sibling lane; that is a lane choice).
    # LANES here is the module's synthetic pool that offers Gemma (see the top of this file).
    assert GEMMA_31B in sibling_candidates(
        None, sibling, REPO_FAMILIES, exclude_families=anchor_excluded
    )
    # A Gemma-produced entry is now anchored by Gemini (before: Perplexity, the second anchor),
    # while a Gemini-produced entry still is not.
    anchors = ("gemini/gemini-decision-1", "perplexity/pplx-decider-v1.3")
    assert anchor_for([GEMMA_31B], anchors, REPO_FAMILIES) == "gemini/gemini-decision-1"
    assert anchor_for([GEMINI], anchors, REPO_FAMILIES) == "perplexity/pplx-decider-v1.3"
    # A Gemma entry never gets a Gemma sibling: the producer's own family stays excluded.
    assert GEMMA_26B not in sibling_candidates(
        GEMMA_31B, sibling, REPO_FAMILIES, exclude_families=anchor_excluded
    )


def test_shadow_anchor_asks_only_first_tier_supported_and_stays_out_of_the_lane():
    dispatch = FakeDispatch()
    ep = _episode()
    shadow = {"karpo-9b-fp8": 2, "karpo-12b-fp8": 2}
    first = runner.run([ep], _ctx(dispatch, shadow_anchors=shadow))
    karpo = [
        (packet, job)
        for packet, job in dispatch.submitted.values()
        if packet.judge_model.startswith("karpo-")
    ]
    assert karpo, "a family-independent Karpo model receives shadow packets"
    assert {packet.judge_model for packet, _ in karpo} <= set(shadow)
    for packet, job in karpo:
        assert packet.role == "anchor" and packet.purpose == "judge:anchor"
        assert {item.tier for item in packet.items} == {"T1"}
        assert {item.question.id for item in packet.items} == {"supported"}
        assert job.inputs["llm_policy"].allowed_route_ids
    assert first.counts["packets:anchor"] >= 1
    assert "karpo-9b-fp8" not in LANES["judge:anchor"].models
    dispatch.answer(anchor_p=0.9)
    runner.run([ep], _ctx(dispatch, shadow_anchors=shadow))
    models = {(r["judge_role"], r["judge_model"]) for r in _tag_judgments(ep)}
    assert any(model.startswith("karpo-") for _, model in models)
    # Judged once: a third pass sends nothing new to a shadow model.
    again = runner.run([ep], _ctx(dispatch, shadow_anchors=shadow))
    assert not any(p.judge_model.startswith("karpo-") for p, _ in dispatch.submitted.values())
    assert again.counts["items_submitted"] == 0


def test_emptying_shadow_anchors_drops_the_waiting_shadow_packets():
    dispatch = FakeDispatch()
    ep = _episode()
    runner.run([ep], _ctx(dispatch, shadow_anchors={"karpo-9b-fp8": 2}))

    def waiting_on_karpo():
        return [
            marker
            for entry in ep.judging["subjects"].values()
            for marker in entry.get("pending") or []
            if marker["judge_model"].startswith("karpo-")
        ]

    assert waiting_on_karpo()
    result = runner.run([ep], _ctx(dispatch, shadow_anchors={}))
    assert not waiting_on_karpo()
    assert result.counts["retired_anchor_pending_dropped"] >= 1


def test_a_blocked_shadow_packet_does_not_hold_the_slot(monkeypatch):
    from citypods.compute.llm import LLMRetryBlockedError
    from citypods.judging.backends import KarpoBackend

    monkeypatch.setattr(KarpoBackend, "max_items", 1)  # one packet per tag
    dispatch = FakeDispatch()
    refused: list[str] = []
    submit = dispatch.submit

    def blocking(packet, job):
        if packet.judge_model == "karpo-9b-fp8" and not refused:
            refused.append(packet.recipe_hash)
            raise LLMRetryBlockedError("LLM terminal retry limit blocks this recipe")
        return submit(packet, job)

    dispatch.submit = blocking
    result = runner.run([_episode()], _ctx(dispatch, shadow_anchors={"karpo-9b-fp8": 1}))
    sent = [p for p, _ in dispatch.submitted.values() if p.judge_model == "karpo-9b-fp8"]
    assert refused and len(sent) == 1 and sent[0].recipe_hash != refused[0]
    assert result.counts["shadow_blocked:karpo-9b-fp8"] == 1
    assert result.counts["errored"] == 0


def test_shadow_anchor_is_off_by_default_and_capped_per_run():
    dispatch = FakeDispatch()
    runner.run([_episode()], _ctx(dispatch))
    assert not any(p.judge_model.startswith("karpo-") for p, _ in dispatch.submitted.values())
    capped = FakeDispatch()
    result = runner.run([_episode()], _ctx(capped, shadow_anchors={"karpo-9b-fp8": 0}))
    assert not any(p.judge_model.startswith("karpo-") for p, _ in capped.submitted.values())
    assert result.counts["errored"] == 0


# ---- summary and decision tasks (review/71) -------------------------------------------------


def _summary_point(chapter="ch-1", text="Council discussed rezoning the corridor.", **extra):
    return {
        "chapter_id": chapter,
        "text": text,
        "confidence": 0.8,
        "source_kind": "llm",
        "provider_model": "zai/glm-5.3-flash",
        "prompt_version": "2",
        **extra,
    }


def _episode_summary(text="The council met and discussed rezoning.", **extra):
    return {
        "text": text,
        "provider_model": "zai/glm-5.3-flash",
        "prompt_version": "2",
        "pipeline_version": "3",
        "source": "single-call",
        "recipe_hash": "abc",
        **extra,
    }


def _decision(start=620.0, **extra):
    return {
        "chapter_id": "ch-1",
        "decision_type": "approved",
        "quote": "motion carries six to nothing",
        "start": start,
        "end": start + 6,
        "confidence": 0.9,
        "explanation": "The council approved the rezoning.",
        "provider_model": "zai/glm-5.3-flash",
        "prompt_version": "2",
        **extra,
    }


def _judged_episode(points=None, summary=None, decisions=None):
    ep = _episode(tags=[], llm=[])
    ep.moment_summary_candidates = points if points is not None else [_summary_point()]
    ep.moment_episode_summary = summary if summary is not None else _episode_summary()
    ep.moment_decision_candidates = decisions if decisions is not None else [_decision()]
    return ep


def test_summary_and_decision_subjects_cover_every_stored_candidate():
    ep = _judged_episode(points=[_summary_point(), _summary_point("ch-2", "Budget was adopted.")])
    summary_subjects = task("summary").subjects(ep)
    assert [s.payload["scope"] for s in summary_subjects] == ["chapter", "chapter", "episode"]
    assert len({s.subject_id for s in summary_subjects}) == 3
    [decision] = task("decision").subjects(ep)
    assert decision.producer_model == "zai/glm-5.3-flash" and decision.group == "ep-1"
    # Empty or missing candidates make no subjects, and the episode summary may be absent.
    bare = _judged_episode(points=[], summary={}, decisions=[])
    assert task("summary").subjects(bare) == [] and task("decision").subjects(bare) == []


def test_summary_and_decision_ids_track_the_claim_not_the_prompt_version():
    point = _summary_point()
    assert summary_subject_id("ep-1", point) == summary_subject_id(
        "ep-1", {**point, "prompt_version": "9", "confidence": 0.1}
    )
    assert summary_subject_id("ep-1", point) != summary_subject_id(
        "ep-1", _summary_point(text="Something else happened.")
    )
    record = _episode_summary()
    assert episode_summary_subject_id("ep-1", record) == episode_summary_subject_id(
        "ep-1", {**record, "recipe_hash": "other", "prompt_version": "9"}
    )
    decision = _decision()
    assert decision_subject_id("ep-1", decision) == decision_subject_id(
        "ep-1", {**decision, "confidence": 0.2, "prompt_version": "9"}
    )
    for change in ({"decision_type": "denied"}, {"explanation": "Different."}, {"start": 700.0}):
        assert decision_subject_id("ep-1", decision) != decision_subject_id(
            "ep-1", {**decision, **change}
        )


def test_summary_evidence_is_the_chapter_span_or_a_spread_sample_of_the_meeting():
    spec = task("summary")
    ep = _judged_episode(points=[_summary_point("ch-2", "Budget was adopted.")])
    chapter, whole = spec.subjects(ep)
    one = spec.evidence(chapter, "T1", TEXTS)
    # ch-2 starts at 1200 s: the chapter evidence names it and holds only its own lines.
    assert one is not None and "Agenda item: Budget" in one.text
    assert "budget line 120" in one.text and "budget line 5 " not in one.text
    assert "Summary to check: Budget was adopted." in one.text
    meeting = spec.evidence(whole, "T1", TEXTS)
    assert meeting is not None and "Agenda items: Rezoning; Budget" in meeting.text
    assert "Transcript of the meeting:" in meeting.text
    # A chapter the transcript does not know is unbuildable, not an error; T0 is never built.
    [orphan] = spec.subjects(
        _judged_episode(points=[_summary_point("ch-9")], summary={}, decisions=[])
    )
    assert spec.evidence(orphan, "T1", TEXTS) is None
    assert spec.evidence(chapter, "T0", TEXTS) is None
    assert spec.evidence(chapter, "T1", EpisodeTexts()) is None


def test_long_chapters_are_sampled_with_visible_elisions_and_t2_reads_more():
    spec = task("summary")
    big = EpisodeTexts(
        segments=_segments(4000, seconds=1.0),
        chapters=(("ch-1", "Rezoning", 0.0, 4000.0),),
    )
    [subject] = spec.subjects(_judged_episode(summary={}, decisions=[]))
    t1 = spec.evidence(subject, "T1", big)
    t2 = spec.evidence(subject, "T2", big)
    assert t1 is not None and t2 is not None
    assert t1.text.count("[...]") == 2 and len(t2.text.split()) > len(t1.text.split())
    assert "budget line 0" in t1.text and "budget line 3999" in t1.text  # head and tail kept


def test_decision_evidence_windows_the_vote_and_t2_adds_the_agenda_item():
    spec = task("decision")
    [subject] = spec.subjects(_judged_episode())
    t1 = spec.evidence(subject, "T1", TEXTS)
    t2 = spec.evidence(subject, "T2", TEXTS)
    assert t1 is not None and t2 is not None
    assert "Recorded outcome: approved" in t1.text
    assert "Explanation: The council approved the rezoning." in t1.text
    assert "budget line 62" in t1.text and "budget line 20 " not in t1.text
    assert t1.text.startswith("Agenda item: Rezoning")
    assert t2.text.startswith("Agenda item: Rezoning")
    assert len(t2.text.split()) > len(t1.text.split())


def test_audit_claims_and_report_candidates_come_from_the_task_specs():
    from citypods.judging.audit import claim_for
    from citypods.judging.tasks import candidate_attrs_by_task

    assert candidate_attrs_by_task() == {
        "decision": ("moment_decision_candidates",),
        "moment": ("moment_pullquote_candidates",),
        "summary": ("moment_summary_candidates",),
        "tag": ("llm_tag_candidates",),
    }
    final = task("decision").question("final")
    assert claim_for("decision", final).startswith("This vote finally decides")
    # A question with no declared claim falls back to its instruction.
    usefulness = task("moment").question("usefulness")
    assert claim_for("moment", usefulness) == usefulness.instruction
    assert claim_for("tag", task("tag").question("supported")).startswith("The proposed tag")


def test_summaries_and_decisions_are_judged_and_their_answers_collected():
    dispatch = FakeDispatch()
    ep = _judged_episode()
    before = copy.deepcopy(ep)
    names = ("summary", "decision")
    first = runner.run([ep], _ctx(dispatch, tasks=names))
    assert first.counts["items_submitted"] > 0
    submitted = [p for p, _ in dispatch.submitted.values()]
    question_ids = {item.question_id for p in submitted for item in p.items}
    assert {"supported", "neutral", "final"} <= question_ids
    for name in names:
        assert _all_pending(ep, name)
    dispatch.answer(anchor_p=0.9)
    second = runner.run([ep], _ctx(dispatch, tasks=names))
    assert second.counts["judgments_appended"] > 0
    for name in names:
        subjects = _subjects(ep, name)
        assert subjects and all(ledger.judgments(s) for s in subjects)
    # Every question of each task was asked of its subject, and answered by an anchor.
    [decision] = _subjects(ep, "decision")
    asked = {row["question_id"] for row in ledger.judgments(decision)}
    assert asked == {"supported", "final"}
    roles = {row["judge_role"] for row in ledger.judgments(decision)}
    assert "anchor" in roles
    # Shadow: the candidates are byte-for-byte unchanged; judgments live in ep.judging only.
    assert ep.moment_summary_candidates == before.moment_summary_candidates
    assert ep.moment_episode_summary == before.moment_episode_summary
    assert ep.moment_decision_candidates == before.moment_decision_candidates
    assert set(ep.judging) == {"subjects"}
    # A third pass has nothing left to ask.
    assert runner.run([ep], _ctx(dispatch, tasks=names)).counts["items_submitted"] == 0


def test_a_packet_no_route_could_finish_is_replanned_as_smaller_packets():
    dispatch = FakeDispatch()
    episodes = [_episode(uid=f"ep-{i}") for i in range(4)]
    runner.run(episodes, _ctx(dispatch))
    sizes = {recipe: len(packet.items) for recipe, (packet, _job) in dispatch.submitted.items()}
    assert max(sizes.values()) > 1
    failed = set(dispatch.submitted)
    dispatch.submitted.clear()
    dispatch.records.clear()

    again = runner.run(episodes, _ctx(dispatch, needs_split=lambda recipe: recipe in failed))

    assert again.counts["replanned_smaller"] > 0
    assert not failed & set(dispatch.submitted)
    limit = max(sizes.values()) // 2
    assert max(len(packet.items) for packet, _job in dispatch.submitted.values()) <= max(1, limit)


def test_an_unreadable_failure_record_keeps_the_markers_for_a_later_pass():
    dispatch = FakeDispatch()
    episodes = [_episode(uid=f"ep-{i}") for i in range(4)]
    runner.run(episodes, _ctx(dispatch))
    dispatch.submitted.clear()
    dispatch.records.clear()

    def unreadable(_recipe):
        raise OSError("storage down")

    runner.run(episodes, _ctx(dispatch, needs_split=unreadable))

    assert any(_any_pending(ep) for ep in episodes)


@pytest.mark.parametrize("left_a_marker", [True, False])
def test_a_refused_single_question_moves_to_the_next_anchor(left_a_marker):
    dispatch = FakeDispatch()
    episodes = [_episode(uid="ep-1")]
    anchors = dataclasses.replace(LANES["judge:anchor"], models=(DECISION, DECIDER))
    refused: set[str] = set()

    def run_pass(submit=None):
        ctx = _ctx(dispatch, content_refused=refused.__contains__)
        ctx.anchor = anchors
        if submit:
            ctx.submit = submit
        return runner.run(episodes, ctx)

    def anchor_packets():
        return [p for p, _job in dispatch.submitted.values() if p.role == "anchor"]

    def forget():
        dispatch.submitted.clear()
        dispatch.records.clear()

    run_pass()
    assert DECISION in {packet.judge_model for packet in anchor_packets()}
    # Cap every question at one item, where splitting a refused packet ends.
    for subject in _subjects(episodes[0]):
        for marker in ledger.pending(subject):
            ledger.set_pack_cap(subject, marker["question_id"], DECISION, 1)
            ledger.drop_pending(subject, marker)
    forget()
    run_pass()
    packets = anchor_packets()
    assert packets and {len(packet.items) for packet in packets} == {1}
    refused.update(p.recipe_hash for p in packets if p.judge_model == DECISION)
    assert refused

    if left_a_marker:
        forget()
        again = run_pass()
    else:
        # Retries ran out on an earlier pass: the submission itself is blocked.
        for subject in _subjects(episodes[0]):
            for marker in ledger.pending(subject):
                ledger.drop_pending(subject, marker)
        forget()

        def blocked(packet, job):
            if packet.recipe_hash in refused:
                raise LLMRetryBlockedError("retry budget exhausted")
            return dispatch.submit(packet, job)

        assert run_pass(blocked).counts["anchor_refused"] > 0
        again = run_pass()

    assert {packet.judge_model for packet in anchor_packets()} == {DECIDER}
    assert again.counts["items_submitted"] > 0


def test_collecting_answers_records_the_accepted_count_per_packet():
    dispatch = FakeDispatch()
    ep = _episode()
    taken: list = []
    ctx = _ctx(dispatch, record_valid=lambda valid: taken.extend(valid.rows()))
    runner.run([ep], ctx)
    assert taken == []  # nothing has been answered yet
    dispatch.answer(anchor_p=0.9)
    runner.run([ep], ctx)
    assert sum(sum(row["parts"].values()) for row in taken) == 4
    assert {row["recipe_hash"] for row in taken} <= set(dispatch.records)


def test_synchronous_submit_result_records_valid_items():
    """A cached/immediate JobResult on submit records accepted and missed items in ValidItems."""
    ep = _episode(uid="ep-sync")
    taken: list = []
    submitted_qids: dict[str, list[str]] = {}

    def sync_submit(packet, job):
        submitted_qids[job.recipe_hash] = [item.qid for item in packet.items]
        if packet.role == "anchor":
            # Answer only the first question, leaving the other unanswered.
            out = answer_job(job, anchor_p=0.9)
            first = packet.items[0].qid
            out["answers"] = {first: out["answers"][first]}
            return JobResult(task=job.task, recipe_hash=job.recipe_hash, output=out)
        return JobResult(task=job.task, recipe_hash=job.recipe_hash, output={})

    ctx = _ctx(FakeDispatch(), record_valid=lambda valid: taken.extend(valid.rows()))
    ctx.submit = sync_submit
    runner.run([ep], ctx)

    by_recipe = {row["recipe_hash"]: row["parts"] for row in taken}
    assert by_recipe
    anchor_recipe, anchor_parts = next(
        (recipe, parts) for recipe, parts in by_recipe.items() if recipe.startswith("judge-anchor-")
    )
    anchor_qids = submitted_qids[anchor_recipe]
    assert len(anchor_qids) >= 2
    assert anchor_parts == {qid: (1 if i == 0 else 0) for i, qid in enumerate(anchor_qids)}
    sibling_entries = [
        (recipe, parts)
        for recipe, parts in by_recipe.items()
        if recipe.startswith("judge-sibling-")
    ]
    assert sibling_entries
    for recipe, parts in sibling_entries:
        assert parts == {qid: 0 for qid in submitted_qids[recipe]}


def _arm_units(meetings: int, per_meeting: int = 10):
    base = _numbered_packet().items[1]
    units = []
    for meeting in range(meetings):
        subject = dataclasses.replace(base.subjects[0], episode_uid=f"ep-{meeting}")
        units.append(
            [
                dataclasses.replace(
                    base,
                    subjects=(dataclasses.replace(subject, subject_id=f"s{meeting}-{n}"),),
                )
                for n in range(per_meeting)
            ]
        )
    return units


def _arm_packets(units, arms, **kwargs):
    backend = ChatJudgeBackend(max_total_tokens=1_000_000, max_items=25)
    return pack_arms(
        units, backend, arms, purpose="judge:sibling", role="sibling", judge_model="m", **kwargs
    ).packets


ARMS = {"small": 0.72, "base": 1.0, "large": 1.4}


def test_each_size_arm_packs_to_its_own_item_limit_and_keeps_its_meetings():
    units = _arm_units(600, per_meeting=1)
    packets = _arm_packets(units, ARMS)
    largest = {}
    for packet in packets:
        largest[packet.rung] = max(largest.get(packet.rung, 0), len(packet.items))
    assert largest == {"small": 18, "base": 25, "large": 35}
    assert sum(len(packet.items) for packet in packets) == 600  # nothing lost
    # A meeting planned again on its own keeps the arm it had among the others.
    for unit in units[:10]:
        [alone, *_] = _arm_packets([unit], ARMS)
        among = {p.rung for p in packets if any(i is item for i in p.items for item in unit)}
        assert among == {alone.rung}


def test_arm_packets_keep_planned_order_and_the_arm_is_not_part_of_the_recipe():
    units = _arm_units(600, per_meeting=1)
    order = {id(item): n for n, item in enumerate(i for unit in units for i in unit)}
    packets = _arm_packets(units, ARMS)
    firsts = [min(order[id(item)] for item in packet.items) for packet in packets]
    assert firsts == sorted(firsts)
    packet = packets[0]
    assert dataclasses.replace(packet, rung="").recipe_hash == packet.recipe_hash
    ensure_contract()
    built = ChatJudgeBackend(max_total_tokens=1_000_000, max_items=35).build(packet)
    assert built.inputs["packet"]["rung"] == packet.rung


def test_size_arms_are_off_unless_enabled_and_valid(monkeypatch):
    from citypods.stages import _sibling_size_arms

    monkeypatch.delenv("CITYPODS_ADAPTIVE_PACKING", raising=False)
    block = {"enabled": True, "scales": ARMS}
    assert _sibling_size_arms({"sibling_size_arms": block}) == ARMS
    assert _sibling_size_arms({}) == {}
    assert _sibling_size_arms({"sibling_size_arms": {**block, "enabled": False}}) == {}
    assert _sibling_size_arms({"sibling_size_arms": {**block, "scales": {"a": -1}}}) == {}
    monkeypatch.setenv("CITYPODS_ADAPTIVE_PACKING", "0")
    assert _sibling_size_arms({"sibling_size_arms": block}) == {}
