"""Per-model token counts: the wrapper overhead, the fallbacks, and the shipped configuration."""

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
    monkeypatch.setattr(token_count, "_load", lambda _spec: len)


def test_each_countable_model_gets_its_text_count_plus_its_overhead(counting):
    counts = token_count.counts_by_model(
        ["tencent/hy3", "zai/glm-5.3-flash", "unknown/model", "tencent/hy3"], MESSAGES
    )
    assert counts == {"tencent/hy3": 5 + 227, "zai/glm-5.3-flash": 5 + 25}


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
    # Unavailable since 2026-12-09 and being removed from the lanes (#3081), so not counted.
    retired = {"openai/gpt-6.1-sol"}
    assert not (used - typed - retired - set(token_count._specs()))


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
    # base 80 comes off the ceiling once; the estimate path had divided it by a ratio instead.
    assert backend.max_total_tokens == int(64_000 * 0.98) - 80
    assert backend.max_total_tokens != by_estimate
    uncounted = KarpoBackend(None)
    uncounted.use_token_counts("typesafe/jev-1.13")
    assert uncounted.max_total_tokens == by_estimate and uncounted.counting_model is None
