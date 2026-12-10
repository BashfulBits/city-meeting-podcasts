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
    # The two decision-API models send typed questions, not messages, so nothing is counted.
    typed = {"gemini/gemini-decision-1", "perplexity/pplx-decider-v1.3"}
    lanes = load_site_config("config/site_config.yml")["llm_lanes"]
    used = {
        canonical_model(model)
        for lane in lanes.values()
        for model in (*(lane.get("models") or ()), *(lane.get("backup_models") or ()))
    }
    assert not (used - typed - set(token_count._specs()))
