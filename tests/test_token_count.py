"""Per-model token counts: the wrapper overhead, the fallbacks, and the shipped configuration."""

import threading
import time

import pytest

from citypods.compute import token_count
from citypods.compute.llm_policy import canonical_model
from citypods.config import load_site_config

MESSAGES = [{"role": "system", "content": "ab"}, {"role": "user", "content": "cde"}]


@pytest.fixture
def counting(monkeypatch):
    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "1")
    monkeypatch.setattr(token_count, "_ENCODERS", {})
    monkeypatch.setattr(token_count, "_COUNTS", {})
    monkeypatch.setattr(token_count, "_LEARNED_OFFSETS", {})
    monkeypatch.setattr(token_count, "_load", lambda _spec: len)


def test_each_countable_model_gets_its_text_count_plus_its_overhead(counting):
    counts = token_count.counts_by_model(
        ["tencent/hy3", "zai/glm-5.3-flash", "unknown/model", "tencent/hy3"], MESSAGES
    )
    assert counts == {"tencent/hy3": 5 + 227, "zai/glm-5.3-flash": 5 + 25}


def test_learned_offsets_add_once_to_local_counts_and_clear_on_zero(counting):
    model = "tencent/hy3"
    raw = token_count.count_input_tokens(model, MESSAGES)
    assert raw == 5 + 227
    token_count.set_learned_offsets({model: 37})
    assert token_count.learned_offset(model) == 37
    assert token_count.count_input_tokens(model, MESSAGES) == raw
    assert token_count.count_input_tokens(model, MESSAGES, include_offset=True) == raw + 37
    assert token_count.counts_by_model([model], MESSAGES, include_offset=True) == {model: raw + 37}
    request = {
        "state": {},
        "questions": {"q1": {"type": "noul", "instructions": "ten chars!"}},
    }
    typed = token_count.count_typed_tokens("karpo-9b-fp8", request)
    token_count.set_learned_offsets({"karpo-9b-fp8": 11})
    assert (
        token_count.count_typed_tokens("karpo-9b-fp8", request, include_offset=True) == typed + 11
    )
    token_count.set_learned_offsets({model: 0, "karpo-9b-fp8": 0})
    assert token_count.learned_offset(model) == 0
    assert token_count.count_typed_tokens("karpo-9b-fp8", request, include_offset=True) == typed


def test_a_tokenizer_that_cannot_load_or_is_off_leaves_the_model_out(counting, monkeypatch):
    def broken(_spec):
        raise OSError("offline")

    monkeypatch.setattr(token_count, "_load", broken)
    assert token_count.counts_by_model(["tencent/hy3"], MESSAGES) == {}
    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "0")
    assert token_count.count_input_tokens("tencent/hy3", MESSAGES) is None


def test_every_chat_model_a_lane_uses_has_a_tokenizer():
    typed = set(token_count._config()["typed"])
    lanes = load_site_config("config/site_config.yml")["llm_lanes"]
    used = {
        canonical_model(model)
        for lane in lanes.values()
        for model in (*(lane.get("models") or ()), *(lane.get("backup_models") or ()))
    }
    assert not (used - typed - set(token_count._specs()))


def test_reflection_tokenizer_uses_its_measured_overhead():
    assert token_count.overhead("reflection/beam-contributor") == 53
    assert token_count._specs()["reflection/beam-contributor"][0] == "reflection-beam"


def test_a_typed_request_counts_state_and_questions_by_the_models_rule(counting):
    request = {
        "state": "abcd",
        "questions": {"q1": {"type": "noul", "instructions": "ten chars!"}},
    }
    assert token_count.count_typed_tokens("karpo-9b-fp8", request) == 4 + 2 * 10 + 80 + 26
    assert token_count.count_typed_tokens("karpo-12b-fp8", request) == 4 + 2 * 10 + 56 + 57
    assert token_count.typed_counts_by_model(["tencent/hy3", "karpo-9b-fp8"], request) == {
        "karpo-9b-fp8": 130
    }


def test_a_judge_packet_is_sized_by_the_models_own_count(counting):
    from citypods.judging.backends import KarpoBackend

    backend = KarpoBackend(None)
    by_estimate = backend.max_total_tokens
    backend.use_token_counts("karpo-9b-fp8")
    # The output reservation and base 80 come off once; the estimate path divided by a ratio.
    assert backend.max_total_tokens == int((64_000 - 1) * 0.98) - 80
    assert backend.max_total_tokens != by_estimate
    capped = KarpoBackend(None)
    capped.use_token_counts("karpo-9b-fp8", token_limit=50_000)
    assert capped.max_total_tokens == int(50_000 * 0.98) - 80
    uncounted = KarpoBackend(None)
    uncounted.use_token_counts("typesafe/jev-1.13")
    assert uncounted.max_total_tokens == by_estimate and uncounted.counting_model is None


def test_choice_and_score_questions_count_criteria_and_instructions(counting):
    import json

    choice_q = {
        "type": "choice",
        "instructions": "Pick one.",
        "criteria": {"a": "first", "b": "second"},
    }
    score_q = {
        "type": "score",
        "instructions": "Rate it.",
        "criteria": {"1": "low", "5": "high"},
    }
    request = {"state": {}, "questions": {"q_choice": choice_q, "q_score": score_q}}
    empty_state = (
        "Answer each question using only the evidence given in that question's instructions."
    )
    q_json_len = len(json.dumps(request["questions"], ensure_ascii=False))
    # gemini/gemini-decision-1: questions: json, passes=1, base=36 (+7 score), choice=20, score=27
    assert (
        token_count.count_typed_tokens("gemini/gemini-decision-1", request)
        == len(empty_state) + q_json_len + 36 + 7 + 20 + 27
    )
    # perplexity/pplx-decider-v1.3: questions: json, passes=1, base=60, per_question=2
    assert (
        token_count.count_typed_tokens("perplexity/pplx-decider-v1.3", request)
        == q_json_len + 60 + 2 * 2
    )
    # karpo-9b-fp8: text (instructions + criteria JSON), passes=2, base=80, per_question=26
    expected_text_tokens = sum(
        len(s)
        for s in (
            choice_q["instructions"],
            json.dumps(choice_q["criteria"]),
            score_q["instructions"],
            json.dumps(score_q["criteria"]),
        )
    )
    assert (
        token_count.count_typed_tokens("karpo-9b-fp8", request)
        == 2 * expected_text_tokens + 80 + 2 * 26
    )

    from citypods.judging.backends import Item, KarpoBackend
    from citypods.judging.tasks import Evidence, QuestionSpec, Subject

    backend = KarpoBackend(None)
    backend.use_token_counts("karpo-9b-fp8")
    subj1 = Subject(
        task="t",
        subject_id="s1",
        episode_uid="ep1",
        group="g",
        producer_model="m",
        payload={"text": "candidate"},
    )
    subj2 = Subject(
        task="t",
        subject_id="s2",
        episode_uid="ep1",
        group="g",
        producer_model="m",
        payload={"text": "candidate 2"},
    )
    choose_item = Item(
        question=QuestionSpec(
            id="q_choice",
            kind="choose",
            instruction="Pick one.",
        ),
        tier="t",
        evidence=Evidence(tier="t", text="evidence", digest="d"),
        subjects=(subj1, subj2),
        options=(("A", "s1"), ("B", "s2")),
    )
    grade_item = Item(
        question=QuestionSpec(
            id="q_score",
            kind="grade",
            instruction="Rate it.",
            levels=("1", "5"),
        ),
        tier="t",
        evidence=Evidence(tier="t", text="evidence", digest="d"),
        subjects=(subj1,),
    )
    assert backend.item_tokens(choose_item) > 0
    assert backend.item_tokens(grade_item) > 0


def test_a_stalled_tokenizer_download_is_abandoned_and_the_lane_carries_on(counting, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(token_count, "_load", lambda _spec: release.wait(30))
    monkeypatch.setattr(token_count, "_LOAD_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    try:
        assert token_count.counts_by_model(["tencent/hy3"], MESSAGES) == {}
        assert time.monotonic() - started < 3
    finally:
        release.set()
