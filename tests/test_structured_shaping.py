"""Structured output is shaped per route from the route's method (review/48 R10)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel, ConfigDict

from citypods.compute.base import InferenceJob
from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig
from citypods.compute.llm_policy import LLMRequestPolicy
from citypods.compute.structured import register_response_model
from citypods.compute.structured_shaping import shape_for_route
from tests.test_compute_llm_dispatch_v2 import MockStorage, _accept_all

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "structured_output_shaping.json").read_text()
)


class _ShapedOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: str


register_response_model("structured-shaping-test", _ShapedOutput)


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_python_shaping_matches_the_contract_shared_with_the_worker(case):
    request = case["request"]
    messages, response_format = shape_for_route(
        request["messages"],
        name=request["structured_output"]["name"],
        schema=request["structured_output"]["schema"],
        route=case["route"],
    )
    assert messages == case["expected"]["messages"]
    assert response_format == case["expected"]["response_format"]


def test_the_contract_covers_every_method():
    methods = {case["route"]["structured_output_method"] for case in FIXTURE["cases"]}
    assert methods == {"json_schema", "json_schema_relaxed", "json_object", "prompt_only"}


def test_a_queued_job_carries_only_its_schema_never_a_pre_shaped_request():
    # A pooled job can be served by any route in its pool; only the Worker knows which, so the
    # producer must not pick a response_format (or edit the prompt) for the first model's route.
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3.1-flash-lite",
            dispatch_v2_url="https://dispatch-v2.example.com",
            dispatch_v2_auth_token="secret",
        ),
        http_session=session,
        storage=storage,
    )
    messages = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "hi"}]
    backend.enqueue_batch(
        [
            InferenceJob(
                task="tag",
                inputs={
                    "messages": messages,
                    "structured_output": "structured-shaping-test",
                    "max_tokens": 512,
                    "llm_policy": LLMRequestPolicy(
                        allowed_models=(
                            "gemini/gemini-3.1-flash-lite",
                            "deepseek/deepseek-v4.1-flash",
                        ),
                        queue_only=True,
                    ),
                },
                recipe_hash="recipe-schema-only",
            )
        ]
    )
    payload = json.loads(next(v for k, v in storage.files.items() if k.startswith("payloads/")))
    assert "response_format" not in payload
    assert payload["messages"] == messages
    assert payload["structured_output"] == {
        "name": "_ShapedOutput",
        "schema": _ShapedOutput.model_json_schema(),
    }
    assert payload["max_tokens"] == 512


def test_a_direct_call_on_a_prompt_only_route_sends_no_response_format(monkeypatch):
    from citypods.compute import llm as llm_module

    pool = llm_module.ROUTE_CANDIDATES["deepseek/deepseek-v4-pro"]
    pinned = tuple(r for r in pool if r.route_id == "beatapi_deepseek_v4_pro_free")
    assert pinned and pinned[0].structured_output_method == "prompt_only"
    monkeypatch.setitem(llm_module.ROUTE_CANDIDATES, "deepseek/deepseek-v4-pro", pinned)
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        message = MagicMock(content='{"answer": "ok"}')
        return MagicMock(
            choices=[MagicMock(message=message)],
            model_dump=lambda: {
                "choices": [{"message": {"role": "assistant", "content": '{"answer": "ok"}'}}]
            },
        )

    backend = LiteLLMBackend(
        LLMBackendConfig(model="deepseek/deepseek-v4-pro"), completion=completion
    )
    backend.run_inference(
        InferenceJob(
            task="tag",
            inputs={
                "messages": [{"role": "user", "content": "hi"}],
                "structured_output": "structured-shaping-test",
                "max_tokens": 64,
            },
            recipe_hash="recipe-direct-prompt-only",
        )
    )
    assert len(calls) == 1
    assert "response_format" not in calls[0]
    assert calls[0]["messages"][0]["role"] == "system"
    assert "matching this JSON Schema" in calls[0]["messages"][0]["content"]


def _direct_call(monkeypatch, level, model, route_id):
    from citypods.compute import llm as llm_module

    monkeypatch.setattr(llm_module, "_lane_reasoning_level", lambda job, route: level)
    # A policy-free direct call uses the pool's first route; pin it so the test names its route.
    pool = llm_module.ROUTE_CANDIDATES[model]
    pinned = tuple(r for r in pool if r.route_id == route_id)
    assert pinned, route_id
    monkeypatch.setitem(llm_module.ROUTE_CANDIDATES, model, pinned)
    calls = []

    def completion(**kwargs):
        calls.append(kwargs)
        message = MagicMock(content='{"answer": "ok"}')
        return MagicMock(
            choices=[MagicMock(message=message)],
            model_dump=lambda: {
                "choices": [{"message": {"role": "assistant", "content": '{"answer": "ok"}'}}]
            },
        )

    backend = LiteLLMBackend(LLMBackendConfig(model=model), completion=completion)
    backend.run_inference(
        InferenceJob(
            task="tag",
            inputs={
                "messages": [{"role": "user", "content": "hi"}],
                "structured_output": "structured-shaping-test",
                "max_tokens": 64,
                "max_tokens_mode": "route_max",
            },
            recipe_hash=f"recipe-reasoning-{level}",
        )
    )
    return calls[0]


ULTRA = "nvidia/nemotron-3-ultra-550b-a55b:free"


def test_a_lanes_reasoning_level_reaches_the_direct_request_only_when_set(monkeypatch):
    # NVIDIA's Nemotron 3 Ultra leg switches thinking off through its chat template.
    off = _direct_call(monkeypatch, "off", ULTRA, "nvidia_nemotron_3_ultra_550b_a55b_free")
    assert off["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    default = _direct_call(monkeypatch, None, ULTRA, "nvidia_nemotron_3_ultra_550b_a55b_free")
    assert "extra_body" not in default  # the model keeps its default thinking


def test_a_route_max_job_sends_the_routes_output_limit_capped(monkeypatch):
    from citypods.compute.llm_policy import MAX_ROUTE_OUTPUT_TOKENS

    call = _direct_call(monkeypatch, None, "zai/glm-5.3-flash", "orcarouter_zai_glm_5_3_flash_free")
    # OrcaRouter GLM allows 131,072 output tokens; the send is capped, never below the request.
    assert call["max_tokens"] == MAX_ROUTE_OUTPUT_TOKENS


def test_route_output_tokens_is_bounded_by_the_cap_the_route_and_the_input_room():
    from types import SimpleNamespace

    from citypods.compute.llm_policy import MAX_ROUTE_OUTPUT_TOKENS, route_output_tokens

    big = SimpleNamespace(output_context_limit=384_000, input_context_limit=1_000_000)
    assert route_output_tokens(big, 16_384, 20_000) == MAX_ROUTE_OUTPUT_TOKENS
    small = SimpleNamespace(output_context_limit=32_768, input_context_limit=262_144)
    assert route_output_tokens(small, 8_192, 20_000) == 32_768
    tight = SimpleNamespace(output_context_limit=65_536, input_context_limit=262_144)
    assert route_output_tokens(tight, 8_192, 240_000) == 22_144  # the input leaves 22,144
    # The input room bounds even a reservation above it, so input + output fits the window.
    assert route_output_tokens(tight, 30_000, 240_000) == 22_144
    dense = SimpleNamespace(
        output_context_limit=65_536, input_context_limit=262_144, input_token_ratio=1.05
    )
    assert route_output_tokens(dense, 8_192, 240_000) == 10_144  # measured in the route's units
    assert route_output_tokens(tight, 8_192, 300_000) == 8_192  # no room: the provider rejects


def test_a_queued_route_max_job_carries_the_flag_and_its_reservation(monkeypatch):
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3.1-flash-lite",
            dispatch_v2_url="https://dispatch-v2.example.com",
            dispatch_v2_auth_token="secret",
        ),
        http_session=session,
        storage=storage,
    )
    backend.enqueue_batch(
        [
            InferenceJob(
                task="tag",
                inputs={
                    "messages": [{"role": "user", "content": "hi"}],
                    "structured_output": "structured-shaping-test",
                    "max_tokens": 8192,
                    "max_tokens_mode": "route_max",
                    "llm_policy": LLMRequestPolicy(
                        allowed_models=("gemini/gemini-3.1-flash-lite",), queue_only=True
                    ),
                },
                recipe_hash="recipe-route-max",
            )
        ]
    )
    payload = json.loads(next(v for k, v in storage.files.items() if k.startswith("payloads/")))
    assert payload["max_tokens"] == 8192  # the reservation
    assert payload["max_tokens_mode"] == "route_max"  # the Worker sends the route's limit
