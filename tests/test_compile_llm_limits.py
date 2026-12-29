from __future__ import annotations

import math
from pathlib import Path

import pytest
import yaml as pyyaml

from citypods.compute.base import InferenceJob
from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig
from citypods.compute.llm_policy import ROUTE_REGISTRY
from scripts import compile_llm_limits


@pytest.fixture(autouse=True)
def _fixture_routes_may_leave_the_timeout_unset(monkeypatch, request):
    """Small fixture catalogs predate the pin rule (review/58 §12.5); tests of it opt back in."""
    if "pin_rule" not in request.keywords:
        monkeypatch.setattr(compile_llm_limits, "ROUTE_RESPONSE_SECONDS_DEFAULT", 10**6)


REPO_ROOT = Path(__file__).resolve().parent.parent
PROVIDER_LIMITS_YAML = REPO_ROOT / "config" / "provider_limits.yml"

STRUCTURED_OUTPUT_METHODS = {
    "json_schema": {"response_format": "json_schema", "include_schema_in_prompt": False},
    "json_schema_relaxed": {
        "response_format": "json_schema",
        "include_schema_in_prompt": False,
        "strip_schema_keys": ["minLength"],
    },
    "json_object": {"response_format": "json_object", "include_schema_in_prompt": True},
    "prompt_only": {"response_format": "none", "include_schema_in_prompt": True},
}


def _raw_provider_limits() -> dict:
    return pyyaml.safe_load(PROVIDER_LIMITS_YAML.read_text(encoding="utf-8"))


def _raw_routes_by_id() -> dict[str, dict]:
    return {route["route_id"]: route for route in _raw_provider_limits()["routes"]}


def test_default_compile_never_touches_the_network(monkeypatch):
    """The deploy workflow calls compile_limits() with no discovery flag -- it must be pure
    YAML-to-JSON, no network call, or the deployed artifact stops being reproducible (review/41)."""

    def _boom(*_args, **_kwargs):
        raise AssertionError("compile_limits() must not fetch anything by default")

    monkeypatch.setattr(compile_llm_limits, "urlopen", _boom)
    compiled = compile_llm_limits.compile_limits()
    assert compiled["_metadata"]["routes_count"] > 0
    assert "gemini/gemini-3-flash-preview" in compiled["model_routes_map"]


def test_worker_routes_inherit_the_provider_daily_reset_timezone():
    """A null route timezone reads as UTC in the Worker, which moves Gemini's quota day."""
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)

    for route_id, route in worker["routes_by_id"].items():
        provider = worker["providers"][route["provider"]]
        assert route["reset_timezone"] == provider.get("reset_timezone", "UTC"), route_id
    gemini = worker["routes_by_id"]["gemini_3_1_flash_lite_primary"]
    assert gemini["reset_timezone"] == "America/Los_Angeles"


def test_worker_catalog_omits_duplicate_and_non_worker_route_data():
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)

    assert set(worker) == {
        "_metadata",
        "providers",
        "routes_by_id",
        "model_routes_map",
        "model_aliases",
        "model_routing",
    }
    assert len(worker["routes_by_id"]) == len(compiled["routes"])
    assert "routes" not in worker
    assert "structured_output_methods" not in worker
    # The route is gone (end of life 2026-11-16) but the selector is a declared alias.
    assert worker["model_aliases"]["nvidia/deepseek-v4.1-flash"] == "deepseek/deepseek-v4.1-flash"
    # BeatAPI dropped V4 Pro from its free tier (2026-12-22) and no other route serves it, so
    # the pool is gone rather than aliased to a different model.
    assert "deepseek/deepseek-v4-pro" not in worker["model_aliases"]
    assert "deepseek/deepseek-v4-pro" not in worker["model_routes_map"]
    # NVIDIA retired deepseek-ai/deepseek-v4.1-flash (HTTP 410, 2026-11-16); its route is gone.
    assert "nvidia_deepseek_v4_1_flash_free" not in worker["routes_by_id"]
    assert worker["model_aliases"]["deepseek/deepseek-v4-flash"] == "deepseek/deepseek-v4.1-flash"
    assert (
        worker["model_aliases"]["orcarouter/deepseek-v4.1-flash"] == "deepseek/deepseek-v4.1-flash"
    )
    assert worker["model_aliases"]["orcarouter/deepseek-v4-flash"] == "deepseek/deepseek-v4.1-flash"
    assert worker["model_aliases"]["beatapi/deepseek-v4-flash"] == "deepseek/deepseek-v4.1-flash"
    gemma = worker["routes_by_id"]["gemma_4_31b_primary"]
    assert isinstance(gemma, dict)
    assert set(gemma) == set(compile_llm_limits._WORKER_ROUTE_FIELDS)
    assert gemma["route_id"] == "gemma_4_31b_primary"
    samba_gemma = worker["routes_by_id"]["sambanova_gemma_4_31b_it_primary"]
    assert samba_gemma["rpd"] == 20
    assert "sambanova_gemma_4_31b_it_primary" in worker["model_routes_map"]["google/gemma-4-31b-it"]
    assert worker["providers"]["sambanova"]["rpm"] == 20
    assert worker["providers"]["sambanova"]["ai_gateway_max_attempts"] == 1
    # One upstream try per dispatch on BeatAPI's 1 call/min free accounts (2026-12-22).
    assert worker["providers"]["beatapi"]["ai_gateway_max_attempts"] == 1
    assert worker["providers"]["beatapi_secondary"]["ai_gateway_max_attempts"] == 1
    # Raised 2 -> 3 (2026-09-23) so Nemotron 3 Ultra always keeps an NVIDIA slot; 3 -> 4
    # (2026-10-17) with Gemma 4 31B's second slot.
    assert worker["providers"]["nvidia"]["concurrency"] == 4
    assert gemma["request_start_margin_seconds"] is None
    assert gemma["tpm_window_margin_seconds"] is None
    assert worker["routes_by_id"]["gemma_4_26b_primary"]["tpm_window_margin_seconds"] is None
    # model_routes_map holds route-ID strings that key directly into routes_by_id -- not the
    # integer positions an earlier revision used, which could silently misresolve to a different
    # route if compile-time route order ever shifted.
    for route_id, route in worker["routes_by_id"].items():
        assert set(route) == set(compile_llm_limits._WORKER_ROUTE_FIELDS), route_id
        assert route["route_id"] == route_id
    assert worker["model_routes_map"]
    for model, route_ids in worker["model_routes_map"].items():
        assert route_ids, model
        for route_id in route_ids:
            assert isinstance(route_id, str)
            assert route_id in worker["routes_by_id"], (model, route_id)
    assert "discovery" not in worker["providers"]["openrouter"]


def test_model_keys_pool_equivalent_provider_routes_and_preserve_aliases():
    compiled = compile_llm_limits.compile_limits()

    # One pool name per DeepSeek version (2026-09-24), shared across providers serving the same
    # model (BeatAPI joined each pool 2026-10-07): v4 (0731 revision) is OrcaRouter + BeatAPI,
    # v4.1 is NVIDIA + BeatAPI. A lane or tournament contestant
    # always knows which version answers. Lanes that want several list the names.
    deepseek_key = "deepseek/deepseek-v4.1-flash"
    # V4 Flash is retired and aliases to V4.1; OrcaRouter's free leg now serves V4.1 Flash 1214.
    assert "deepseek/deepseek-v4-flash" not in compiled["model_routes_map"]
    assert compiled["model_routes_map"][deepseek_key] == [
        "orcarouter_deepseek_v4_flash_free",
        "beatapi_deepseek_v4_1_flash_free",
        "beatapi_secondary_deepseek_v4_1_flash_free",
    ]
    assert "deepseek/deepseek-v4-pro" not in compiled["model_routes_map"]
    assert "deepseek/deepseek-v4-pro" not in compiled["model_aliases"]
    assert compiled["model_aliases"]["deepseek/deepseek-v4-flash"] == deepseek_key
    assert compiled["model_aliases"]["orcarouter/deepseek-v4.1-flash"] == deepseek_key
    assert compiled["model_aliases"]["orcarouter/deepseek-v4-flash"] == deepseek_key
    assert compiled["model_aliases"]["beatapi/deepseek-v4-flash"] == deepseek_key

    nemotron_key = "nvidia/nemotron-3-ultra-550b-a55b:free"
    # OpenRouter + Kilo (broker legs) + NVIDIA build direct (added 2026-08-29).
    assert len(compiled["model_routes_map"][nemotron_key]) == 3
    assert (
        compiled["model_aliases"]["openrouter/nvidia/nemotron-3-ultra-550b-a55b:free"]
        == nemotron_key
    )
    assert compiled["model_aliases"]["nvidia/nemotron-3-ultra-550b-a55b"] == nemotron_key

    nemotron_35_super_key = "openrouter/nvidia/nemotron-3.5-super-vl:free"
    # OpenRouter's canonical name for the 3.5 Super VL family, reachable via both direct NVIDIA
    # and OpenRouter broker legs, plus Kilo's broker leg (added 2026-10-31). Legacy 3 Super
    # selectors coalesce as aliases to this pool.
    assert len(compiled["model_routes_map"][nemotron_35_super_key]) == 3
    assert (
        compiled["model_aliases"]["openrouter/nvidia/nemotron-3-super-120b-a12b:free"]
        == nemotron_35_super_key
    )
    assert compiled["model_aliases"]["nvidia/nemotron-3-super-120b-a12b"] == nemotron_35_super_key
    assert (
        compiled["model_aliases"]["nvidia/nemotron-3.5-super-vl-120b-a12b"] == nemotron_35_super_key
    )
    assert compiled["model_aliases"]["nvidia/nemotron-3.5-super-vl:free"] == nemotron_35_super_key
    assert compiled["model_aliases"]["nvidia/nemotron-3.5-super-vl"] == nemotron_35_super_key
    assert (
        compiled["model_aliases"]["openrouter/nvidia/nemotron-3.5-super-vl"]
        == nemotron_35_super_key
    )


def test_gemini_helium_and_hydrogen_routes_cover_both_keys_with_owner_limits():
    compiled = compile_llm_limits.compile_limits()
    routes = compiled["routes_by_id"]
    raw_routes = _raw_routes_by_id()
    for route_id in (
        "gemini_gemini_helium_primary",
        "gemini_gemini_helium_secondary",
        "gemini_gemini_4_hydrogen",
        "gemini_gemini_4_hydrogen_secondary",
    ):
        route = routes[route_id]
        assert route["rpm"] == 5
        assert route["rpd"] == 20
        assert route["tpm"] == 225000  # 250k bounded by token_estimate_buffer 0.90
        assert route["free"] is True
        assert route["input_context_limit"] == 1048576
        assert route["output_context_limit"] == 65536
        assert route["hard_input_ceiling"] == raw_routes[route_id]["hard_input_ceiling"]
    assert routes["gemini_gemini_helium_primary"]["structured_output_method"] == (
        "json_schema_relaxed"
    )
    assert routes["gemini_gemini_helium_primary"]["structured_output_verified_on"] == "2026-12-21"
    assert routes["gemini_gemini_4_hydrogen"]["structured_output_method"] == "json_schema"
    assert routes["gemini_gemini_helium_primary"]["account_id"] == "project_primary"
    assert routes["gemini_gemini_helium_secondary"]["account_id"] == "project_secondary"
    assert routes["gemini_gemini_4_hydrogen"]["account_id"] == "project_primary"
    assert routes["gemini_gemini_4_hydrogen_secondary"]["account_id"] == "project_secondary"
    assert compiled["model_routes_map"]["gemini/gemini-helium"] == [
        "gemini_gemini_helium_primary",
        "gemini_gemini_helium_secondary",
    ]
    assert compiled["model_routes_map"]["gemini/gemini-4-hydrogen"] == [
        "gemini_gemini_4_hydrogen",
        "gemini_gemini_4_hydrogen_secondary",
    ]


def test_compiled_routes_materialize_route_specific_input_and_output_limits():
    compiled = compile_llm_limits.compile_limits()
    gemini = compiled["routes_by_id"]["gemini_3_1_flash_lite_primary"]
    gemma = compiled["routes_by_id"]["gemma_4_31b_primary"]
    openrouter_gemma = compiled["routes_by_id"]["openrouter_google_gemma_4_26b_a4b_it_free"]
    assert (gemini["input_context_limit"], gemini["output_context_limit"]) == (1048576, 65536)
    assert (gemma["input_context_limit"], gemma["output_context_limit"]) == (262144, 32768)
    assert (openrouter_gemma["input_context_limit"], openrouter_gemma["output_context_limit"]) == (
        131072,
        32768,
    )
    assert all(
        isinstance(route["input_context_limit"], int)
        and isinstance(route["output_context_limit"], int)
        and route["input_context_limit"] > 0
        and route["output_context_limit"] > 0
        for route in compiled["routes"]
    )


def test_route_limits_cannot_fall_back_to_provider_defaults():
    raw = {
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": {"example": {"input_context_limit": 999999}},
        "routes": [{"route_id": "example", "model": "example/model", "provider": "example"}],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(compile_llm_limits, "INPUT_YAML", compile_llm_limits.INPUT_YAML)
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        with pytest.raises(ValueError, match="provider defaults are not supported"):
            compile_llm_limits.compile_limits()


@pytest.mark.parametrize(
    ("route_extra", "match"),
    [
        ({"hard_input_ceiling": 500, "hard_input_ceiling_tolerance": 0.6}, "expected 0 to 0.5"),
        ({"hard_input_ceiling": 500, "hard_input_ceiling_tolerance": True}, "expected 0 to 0.5"),
        ({"hard_input_ceiling_tolerance": 0.1}, "without a hard_input_ceiling"),
    ],
)
def test_hard_input_ceiling_tolerance_is_bounded_and_needs_a_ceiling(route_extra, match):
    raw = {
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": {"example": {}},
        "routes": [_route("example", "example/model", **route_extra)],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        with pytest.raises(ValueError, match=match):
            compile_llm_limits.compile_limits()


def test_gemma_ai_studio_routes_use_reviewed_ceiling_and_burst_without_tolerance():
    routes = compile_llm_limits.compile_limits()["routes_by_id"]
    raw_routes = _raw_routes_by_id()
    for route_id in (
        "gemma_4_31b_primary",
        "gemma_4_31b_secondary",
        "gemma_4_26b_primary",
        "gemma_4_26b_secondary",
    ):
        route = routes[route_id]
        raw = raw_routes[route_id]
        assert not route.get("hard_input_ceiling_tolerance")
        assert route["tpm"] == 14400
        assert route["hard_input_ceiling"] == raw["hard_input_ceiling"]
        expected_burst = raw.get("burst_tokens")
        assert route["burst_tokens"] == (
            int(expected_burst) if expected_burst is not None else route["tpm"]
        )
        assert route["quota_accounting"] == "rolling"


def test_reviewed_burst_and_quota_accounting_compile_into_both_catalogs():
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)
    raw_routes = _raw_routes_by_id()
    for routes in (compiled["routes_by_id"], worker["routes_by_id"]):
        for route_id, route in routes.items():
            raw = raw_routes[route_id]
            assert route["quota_accounting"] == (raw.get("quota_accounting") or "refill")
            tpm = route.get("tpm")
            if isinstance(tpm, (int, float)) and not isinstance(tpm, bool) and tpm > 0:
                expected_burst = raw.get("burst_tokens")
                assert route["burst_tokens"] == (
                    int(expected_burst) if expected_burst is not None else math.ceil(tpm)
                )
                assert route["burst_tokens"] >= tpm
            else:
                assert route["burst_tokens"] is None


def test_compiled_routes_resolve_a_structured_output_method_per_route():
    # review/48 R10: a route's own verified method wins; otherwise its provider's method.
    compiled = compile_llm_limits.compile_limits()
    routes = compiled["routes_by_id"]
    gemma = routes["gemma_4_31b_primary"]
    orca = routes["orcarouter_deepseek_v4_flash_free"]
    nemotron = routes["nvidia_nemotron_3_ultra_550b_a55b_free"]

    assert (gemma["structured_output_method"], gemma["structured_output_method_source"]) == (
        "json_schema_relaxed",
        "provider",
    )
    assert "minLength" in gemma["structured_output_schema_strip_keys"]
    assert (orca["structured_output_method"], orca["structured_output_method_source"]) == (
        "json_object",
        "route",
    )
    assert orca["structured_output_verified_on"] == "2026-12-21"
    assert orca["structured_output_response_format"] == "json_object"
    assert orca["structured_output_include_schema_in_prompt"] is True
    assert (nemotron["structured_output_method"], nemotron["structured_output_method_source"]) == (
        "json_schema",
        "provider",
    )
    worker_route = compile_llm_limits._worker_catalog(compiled)["routes_by_id"][
        "orcarouter_deepseek_v4_flash_free"
    ]
    assert worker_route["structured_output_response_format"] == "json_object"
    assert worker_route["structured_output_include_schema_in_prompt"] is True


def test_reflection_beam_contributor_is_a_free_kilo_json_object_route():
    compiled = compile_llm_limits.compile_limits()
    route = compiled["routes_by_id"]["kilo_reflection_beam_contributor"]
    assert route["provider"] == "kilo"
    assert route["model"] == "reflection/beam-contributor"
    assert route["upstream_model"] == "reflection/beam-contributor"
    assert route["free"] is True
    assert route["input_context_limit"] == 1_048_576
    assert route["output_context_limit"] == 20_000
    assert route["response_timeout_seconds"] == 720
    assert route["structured_output_method"] == "json_object"
    assert route["structured_output_method_source"] == "route"
    assert route["structured_output_verified_on"] == "2026-12-26"
    assert route["structured_output_response_format"] == "json_object"
    assert route["structured_output_include_schema_in_prompt"] is True
    worker = compile_llm_limits._worker_catalog(compiled)
    worker_route = worker["routes_by_id"]["kilo_reflection_beam_contributor"]
    assert worker_route["free"] is True
    assert worker_route["output_context_limit"] == 20_000
    assert worker_route["structured_output_method"] == "json_object"
    assert worker["model_routes_map"]["reflection/beam-contributor"] == [
        "kilo_reflection_beam_contributor"
    ]


def _methods_raw(routes, providers=None):
    return {
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": providers
        or {
            "example": {
                "api_base": "https://example.com",
                "structured_output_method": "json_schema",
            }
        },
        "routes": routes,
    }


def _route(route_id, model, **extra):
    return {
        "route_id": route_id,
        "model": model,
        "provider": "example",
        "input_context_limit": 1000,
        "output_context_limit": 1000,
        **extra,
    }


def test_an_unverified_route_inherits_the_method_verified_for_its_model_before_its_provider():
    routes = [
        _route(
            "a",
            "m/one",
            upstream_model="one-a",
            structured_output_method="prompt_only",
            structured_output_verified_on="2026-09-24",
        ),
        _route("b", "m/one", upstream_model="one-b"),
        _route("c", "m/two", upstream_model="two"),
    ]
    resolved = compile_llm_limits._resolve_structured_output_methods(
        [dict(r) for r in routes], _methods_raw(routes)["providers"]
    )
    assert resolved["a"] == ("prompt_only", "route", "2026-09-24")
    assert resolved["b"] == ("prompt_only", "model", None)
    assert resolved["c"] == ("json_schema", "provider", None)


def test_a_provider_without_a_method_falls_back_to_prompt_only():
    resolved = compile_llm_limits._resolve_structured_output_methods(
        [_route("a", "m/one")], {"example": {}}
    )
    assert resolved["a"] == ("prompt_only", "default", None)


@pytest.mark.parametrize(
    ("route_extra", "providers", "match"),
    [
        ({"structured_output_method": "tool_call"}, None, "unknown structured_output_method"),
        ({"structured_output_verified_on": "2026-09-24"}, None, "verified_on without a method"),
        ({"structured_output_profile": "json_object"}, None, "retired key"),
        ({}, {"example": {"structured_output_method": "xml"}}, "unknown structured_output_method"),
    ],
)
def test_structured_output_method_config_errors_fail_the_compile(route_extra, providers, match):
    with pytest.raises(ValueError, match=match):
        compile_llm_limits._resolve_structured_output_methods(
            [_route("a", "m/one", **route_extra)],
            providers or {"example": {"structured_output_method": "json_schema"}},
        )


def test_the_method_table_must_be_exactly_the_closed_set():
    partial = dict(STRUCTURED_OUTPUT_METHODS)
    partial.pop("prompt_only")
    with pytest.raises(ValueError, match="must define exactly"):
        compile_llm_limits._normalize_structured_output_methods(partial)
    no_prompt = {**STRUCTURED_OUTPUT_METHODS, "prompt_only": {"response_format": "none"}}
    with pytest.raises(ValueError, match="must include the schema in the prompt"):
        compile_llm_limits._normalize_structured_output_methods(no_prompt)


def test_google_routes_use_live_model_identifiers():
    compiled = compile_llm_limits.compile_limits()
    google_models = {
        route["upstream_model"] for route in compiled["routes"] if route["provider"] == "gemini"
    }

    assert "gemma-4-26b-a4b-it" in google_models
    assert "gemma-4-26b-it" not in google_models
    assert "gemini-2.5-flash" not in google_models
    assert "gemini-2.5-flash-lite" not in google_models


def test_full_day_pricing_surcharge_is_rejected():
    with pytest.raises(ValueError, match="full-day pricing surcharge"):
        compile_llm_limits._validate_pricing_windows(
            {
                "route_id": "always-peak",
                "pricing": {
                    "windows": [{"tz": "UTC", "start": "00:00", "end": "00:00", "multiplier": 2}]
                },
            }
        )


def test_model_routing_compiles_from_the_committed_yaml_and_resolves_aliases():
    compiled = compile_llm_limits.compile_limits()
    assert compiled["model_routing"] == {
        "gemini/gemini-3.7-flash": [
            "gemini/gemini-3.6-flash",
            "gemini/gemini-3.8-flash",
            "gemini/gemini-3.5-flash",
        ],
    }
    worker = compile_llm_limits._worker_catalog(compiled)
    python_catalog = compile_llm_limits._python_routes(compiled)
    assert worker["model_routing"] == compiled["model_routing"]
    assert python_catalog["model_routing"] == compiled["model_routing"]


def test_validated_model_routing_resolves_legacy_aliases_and_dedups():
    routing = compile_llm_limits._validated_model_routing(
        {"legacy/source": ["legacy/target", "canonical/target"]},
        model_aliases={"legacy/source": "canonical/source", "legacy/target": "canonical/target"},
        canonical_models={"canonical/source", "canonical/target"},
    )
    assert routing == {"canonical/source": ["canonical/target"]}


def _declared(**entry):
    return {
        "old/model": {"to": "new/model", "reason": "better", "decided_on": "2026-10-31", **entry}
    }


def test_declared_alias_keeps_a_retired_id_resolving_to_a_newer_model():
    declared = compile_llm_limits._validated_declared_aliases(
        _declared(), route_aliases={"legacy/new": "new/model"}, canonical_models={"new/model"}
    )
    assert declared == {"old/model": "new/model"}
    # The target may itself be a route-derived alias; it resolves one hop to the canonical pool.
    declared = compile_llm_limits._validated_declared_aliases(
        _declared(to="legacy/new"),
        route_aliases={"legacy/new": "new/model"},
        canonical_models={"new/model"},
    )
    assert declared == {"old/model": "new/model"}
    assert (
        compile_llm_limits._validated_declared_aliases(
            None, route_aliases={}, canonical_models=set()
        )
        == {}
    )


@pytest.mark.parametrize(
    ("raw", "route_aliases", "canonical", "message"),
    [
        (_declared(), {}, set(), "has no routes"),
        (_declared(), {}, {"new/model", "old/model"}, "still has routes"),
        (_declared(), {"old/model": "other/model"}, {"new/model"}, "already an alias"),
        (_declared(reason=" "), {}, {"new/model"}, "needs a reason"),
        (_declared(decided_on=None), {}, {"new/model"}, "needs decided_on"),
        (_declared(extra=1), {}, {"new/model"}, "unknown keys"),
        ({"old/model": "new/model"}, {}, {"new/model"}, "must be a mapping"),
        (["old/model"], {}, {"new/model"}, "must be a mapping of old IDs"),
    ],
)
def test_declared_alias_rejects_unsafe_entries(raw, route_aliases, canonical, message):
    with pytest.raises(ValueError, match=message):
        compile_llm_limits._validated_declared_aliases(
            raw, route_aliases=route_aliases, canonical_models=canonical
        )


def test_declared_alias_flows_into_the_worker_and_python_catalogs(monkeypatch, tmp_path):
    raw = _raw_provider_limits()
    raw["model_aliases"] = {
        "retired/model": {
            "to": "gemini/gemini-3.8-flash",
            "reason": "test",
            "decided_on": "2026-10-31",
        }
    }
    source = tmp_path / "provider_limits.yml"
    source.write_text(pyyaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(compile_llm_limits, "INPUT_YAML", source)
    monkeypatch.setattr(compile_llm_limits, "REPO_ROOT", tmp_path)
    compiled = compile_llm_limits.compile_limits()
    assert compiled["model_aliases"]["retired/model"] == "gemini/gemini-3.8-flash"
    worker = compile_llm_limits._worker_catalog(compiled)
    assert worker["model_aliases"]["retired/model"] == "gemini/gemini-3.8-flash"
    assert "retired/model" not in worker["model_routes_map"]
    # A declared alias also resolves inside model_routing, like a route-derived one.
    raw["model_routing"] = {"retired/model": ["gemini/gemini-3.6-flash"]}
    source.write_text(pyyaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    assert compile_llm_limits.compile_limits()["model_routing"]["gemini/gemini-3.8-flash"] == [
        "gemini/gemini-3.6-flash"
    ]


def test_validated_model_routing_rejects_an_unknown_model():
    with pytest.raises(ValueError, match="unknown model"):
        compile_llm_limits._validated_model_routing(
            {"canonical/source": ["missing/target"]},
            model_aliases={},
            canonical_models={"canonical/source"},
        )
    with pytest.raises(ValueError, match="unknown model"):
        compile_llm_limits._validated_model_routing(
            {"missing/source": ["canonical/target"]},
            model_aliases={},
            canonical_models={"canonical/target"},
        )


def test_validated_model_routing_rejects_self_routing():
    with pytest.raises(ValueError, match="route a model to itself"):
        compile_llm_limits._validated_model_routing(
            {"canonical/model": ["canonical/model"]},
            model_aliases={},
            canonical_models={"canonical/model"},
        )


def test_validated_model_routing_rejects_a_non_mapping_top_level_value():
    for invalid in ([], "canonical/model", 1, True):
        with pytest.raises(ValueError, match="mapping of source models"):
            compile_llm_limits._validated_model_routing(
                invalid, model_aliases={}, canonical_models=set()
            )
    assert (
        compile_llm_limits._validated_model_routing(None, model_aliases={}, canonical_models=set())
        == {}
    )


def test_validated_model_routing_rejects_a_non_list_or_empty_target():
    with pytest.raises(ValueError, match="non-empty list"):
        compile_llm_limits._validated_model_routing(
            {"canonical/model": "canonical/other"},
            model_aliases={},
            canonical_models={"canonical/model", "canonical/other"},
        )
    with pytest.raises(ValueError, match="non-empty list"):
        compile_llm_limits._validated_model_routing(
            {"canonical/model": []},
            model_aliases={},
            canonical_models={"canonical/model"},
        )


def test_model_key_aliases_must_not_conflict_with_a_canonical_key():
    routes = [
        {
            "route_id": "alias",
            "model": "shared/model",
            "model_key": "other/model",
        },
        {
            "route_id": "canonical",
            "model": "shared/model",
        },
    ]
    with pytest.raises(ValueError, match="also a canonical model"):
        compile_llm_limits._validated_routes(routes)


def test_physical_aliases_with_conflicting_limits_are_rejected():
    routes = [
        {
            "route_id": "first",
            "model": "provider/model",
            "provider": "provider",
            "account_id": "primary",
            "upstream_model": "vendor/model",
            "rpm": 10,
        },
        {
            "route_id": "second",
            "model": "provider/model-alias",
            "model_key": "provider/model",
            "provider": "provider",
            "account_id": "primary",
            "upstream_model": "vendor/model",
            "rpm": 20,
        },
    ]
    with pytest.raises(ValueError, match="conflicting limits"):
        compile_llm_limits._validated_routes(routes)


def test_python_catalog_rejects_an_unknown_route_account():
    compiled = {
        "_metadata": {},
        "providers": {"example": {"accounts": [{"id": "real", "api_key_env": "REAL_KEY"}]}},
        "routes": [
            {
                "route_id": "example_route",
                "model": "example/model",
                "provider": "example",
                "upstream_model": "model",
                "account_id": "missing",
            }
        ],
    }
    with pytest.raises(ValueError, match="unknown account_id 'missing'"):
        compile_llm_limits._python_routes(compiled)


def test_openai_compatible_provider_selectors_use_litellms_openai_adapter():
    for provider in ("airforce", "beatapi", "beatapi_secondary", "kilo", "opencode", "orcarouter"):
        assert compile_llm_limits._direct_model(provider, "vendor/model") == "openai/vendor/model"


def test_openrouter_transform_dedups_within_the_same_discovery_pass():
    """Two discovered model IDs that normalize to the same route_id must not both be appended --
    the CodeRabbit-flagged bug: `existing_route_ids` was never updated inside the loop."""
    discovered = [
        {"id": "a/b:free", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "a/b_free", "pricing": {"prompt": "0", "completion": "0"}},
    ]
    new_routes = compile_llm_limits._openrouter_routes(discovered, existing_route_ids=set())
    assert len(new_routes) == 1
    assert new_routes[0]["route_id"] == "openrouter_a_b_free"


def test_openrouter_transform_skips_already_existing_route_ids():
    discovered = [{"id": "a/b", "pricing": {"prompt": "0.001", "completion": "0.002"}}]
    new_routes = compile_llm_limits._openrouter_routes(
        discovered, existing_route_ids={"openrouter_a_b"}
    )
    assert new_routes == []


def test_validated_routes_reports_the_offending_index_not_a_bare_keyerror():
    routes = [
        {"route_id": "ok_route", "model": "gemini/gemini-3-flash-preview"},
        {"model": "missing-route-id"},
    ]
    with pytest.raises(ValueError, match=r"route #1 is missing"):
        compile_llm_limits._validated_routes(routes)


def test_validated_routes_rejects_a_duplicate_hand_authored_route_id():
    routes = [
        {"route_id": "dup", "model": "gemini/gemini-3-flash-preview"},
        {"route_id": "dup", "model": "dummy/model-b"},
    ]
    with pytest.raises(ValueError, match=r"route #1 redeclares route_id 'dup'"):
        compile_llm_limits._validated_routes(routes)


def test_fetch_openrouter_models_rejects_a_non_https_discovery_endpoint():
    with pytest.raises(ValueError, match="https://"):
        compile_llm_limits.fetch_openrouter_models(
            {"discovery": {"endpoint": "http://openrouter.ai/api/v1/models"}}
        )


def test_run_discovery_rejects_a_provider_with_no_discovery_endpoint():
    raw = {"providers": {"mistral": {"api_base": "https://api.mistral.ai"}}, "routes": []}
    with pytest.raises(ValueError, match="mistral"):
        compile_llm_limits.run_discovery(raw, ["mistral"])


def test_run_discovery_bare_flag_covers_only_providers_with_a_discovery_block(monkeypatch):
    calls = []

    def fake_fetch(provider_cfg):
        calls.append(provider_cfg)
        return []

    monkeypatch.setitem(compile_llm_limits.DISCOVERY_FETCHERS, "openrouter", fake_fetch)
    raw = {
        "providers": {
            "mistral": {"api_base": "https://api.mistral.ai"},
            "openrouter": {"discovery": {"endpoint": "https://openrouter.ai/api/v1/models"}},
        },
        "routes": [],
    }
    changed = compile_llm_limits.run_discovery(raw, [])
    assert changed is False  # fake_fetch returns no models
    assert len(calls) == 1  # only the provider with a discovery block was touched


def test_token_estimate_buffer_scales_route_and_provider_token_budgets():
    compiled = compile_llm_limits.compile_limits()
    assert compiled["_metadata"]["token_estimate_buffer"] == 0.9
    assert compiled["_metadata"]["split_cap_multiplier"] == 1.0

    # Route TPM scaling with 0.90 buffer and 1.0 split-cap:
    # 250,000 * 0.9 = 225,000; 16,000 * 0.9 = 14,400
    gemini = compiled["routes_by_id"]["gemini_3_5_flash_lite_primary"]
    gemma = compiled["routes_by_id"]["gemma_4_31b_primary"]
    assert gemini["tpm"] == 225_000
    assert gemma["tpm"] == 14_400

    # RPM / RPD unscaled with split-cap (1.0)
    assert gemini["rpm"] == 15
    assert gemini["rpd"] == 500
    assert gemini["input_context_limit"] == 1048576
    assert gemini["output_context_limit"] == 65536

    # `monthly_tpm` gated nothing (no consumer reads it, and the compiled provider block drops it);
    # its only user, the native Mistral provider, was removed 2026-09-30. Consumption is stopped by
    # the `insufficient-budget` -> payment_required cooldown ladder instead.
    assert all("monthly_tpm" not in provider for provider in compiled["providers"].values())


def test_validate_token_buffer_accepts_valid_formats():
    assert compile_llm_limits._validate_token_buffer(None) == 1.0
    assert compile_llm_limits._validate_token_buffer(0.9) == 0.9
    assert compile_llm_limits._validate_token_buffer(1.0) == 1.0
    assert compile_llm_limits._validate_token_buffer("0.85") == 0.85
    assert compile_llm_limits._validate_token_buffer("90%") == 0.9
    assert compile_llm_limits._validate_token_buffer("100%") == 1.0


def test_validate_token_buffer_rejects_invalid_values():
    for invalid in (
        True,
        False,
        0,
        0.0,
        -0.1,
        "-10%",
        1.5,
        "150%",
        "invalid",
        "foo%",
        float("nan"),
        float("inf"),
        float("-inf"),
        [],
        {},
    ):
        with pytest.raises(ValueError, match="token_estimate_buffer"):
            compile_llm_limits._validate_token_buffer(invalid)


def test_token_estimate_buffer_omitted_defaults_to_one():
    raw = {
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": {
            "example": {
                "api_base": "https://example.com",
                "monthly_tpm": 1000,
            }
        },
        "routes": [
            {
                "route_id": "example_route",
                "model": "example/model",
                "provider": "example",
                "upstream_model": "model",
                "input_context_limit": 1000,
                "output_context_limit": 500,
                "tpm": 5000,
            }
        ],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        compiled = compile_llm_limits.compile_limits()
        assert compiled["_metadata"]["token_estimate_buffer"] == 1.0
        assert compiled["routes_by_id"]["example_route"]["tpm"] == 5000
        assert compiled["providers"]["example"]["monthly_tpm"] == 1000


def test_token_usage_buffer_fallback_key():
    raw = {
        "token_usage_buffer": 0.80,
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": {
            "example": {
                "api_base": "https://example.com",
                "monthly_tpm": 1000,
            }
        },
        "routes": [
            {
                "route_id": "example_route",
                "model": "example/model",
                "provider": "example",
                "upstream_model": "model",
                "input_context_limit": 1000,
                "output_context_limit": 500,
                "tpm": 5000,
            }
        ],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        compiled = compile_llm_limits.compile_limits()
        assert compiled["_metadata"]["token_estimate_buffer"] == 0.8
        assert compiled["routes_by_id"]["example_route"]["tpm"] == 4000
        assert compiled["providers"]["example"]["monthly_tpm"] == 800


def test_split_cap_multiplier_validation():
    assert compile_llm_limits._validate_split_cap(None) == 1.0
    assert compile_llm_limits._validate_split_cap(0.50) == 0.50
    assert compile_llm_limits._validate_split_cap("50%") == 0.50
    assert compile_llm_limits._validate_split_cap("0.75") == 0.75

    with pytest.raises(ValueError, match="split_cap_multiplier must be a number"):
        compile_llm_limits._validate_split_cap(True)
    with pytest.raises(ValueError, match="split_cap_multiplier must be a positive finite number"):
        compile_llm_limits._validate_split_cap(0)
    with pytest.raises(ValueError, match="split_cap_multiplier must be <= 1.0"):
        compile_llm_limits._validate_split_cap(1.5)


def test_split_cap_multiplier_halves_rpm_rpd_tpm():
    raw = {
        "split_cap_multiplier": 0.50,
        "token_estimate_buffer": 1.0,
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": {
            "example": {
                "api_base": "https://example.com",
                "rpm": 60,
                "monthly_tpm": 10000,
                "tpm": 20000,
            }
        },
        "routes": [
            {
                "route_id": "example_route",
                "model": "example/model",
                "provider": "example",
                "upstream_model": "model",
                "input_context_limit": 1000,
                "output_context_limit": 500,
                "rpm": 100,
                "rpd": 1000,
                "tpm": 40000,
            },
            {
                "route_id": "paused_route",
                "model": "example/paused",
                "provider": "example",
                "upstream_model": "paused",
                "input_context_limit": 1000,
                "output_context_limit": 500,
                "rpm": 10,
                "rpd": 0,
                "tpm": 0,
            },
        ],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        compiled = compile_llm_limits.compile_limits()
        assert compiled["_metadata"]["split_cap_multiplier"] == 0.50
        assert compiled["providers"]["example"]["rpm"] == 30
        assert compiled["providers"]["example"]["monthly_tpm"] == 5000
        assert compiled["providers"]["example"]["tpm"] == 10000

        route = compiled["routes_by_id"]["example_route"]
        assert route["rpm"] == 50
        assert route["rpd"] == 500
        assert route["tpm"] == 20000

        paused = compiled["routes_by_id"]["paused_route"]
        assert paused["rpm"] == 5
        assert paused["rpd"] == 0  # 0 stays 0, not unpaused to 1
        assert paused["tpm"] == 0


def test_rejects_non_positive_provider_tpm():
    raw = {
        "providers": {
            "bad_tpm_prov": {
                "tpm": 0,
            },
        },
        "routes": [],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        with pytest.raises(ValueError, match="invalid non-positive tpm"):
            compile_llm_limits.compile_limits()


def test_observed_characterization_fields_validation_and_compilation():
    raw = {
        "providers": {
            "test_prov": {
                "api_base": "https://api.test.com",
                "structured_output_method": "json_schema",
                "accounts": [{"id": "primary", "api_key_env": "TEST_KEY"}],
            }
        },
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "routes": [
            {
                "route_id": "test_route_1",
                "model": "test/model",
                "provider": "test_prov",
                "input_context_limit": 100000,
                "output_context_limit": 4096,
                "observed_on": "2026-09-09",
                "observed_burst": 15,
                "observed_input_ceiling": 50000,
                "observed_recovery_seconds": 30.5,
                "retry_after_trustworthy": False,
                "upstream_429_default": "upstream_capacity",
            }
        ],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        compiled = compile_llm_limits.compile_limits()
        r = compiled["routes_by_id"]["test_route_1"]
        assert r["observed_on"] == "2026-09-09"
        assert r["observed_burst"] == 15
        assert r["observed_input_ceiling"] == 50000
        # An observation is evidence, never enforcement: observed_input_ceiling must NOT be
        # promoted to hard_input_ceiling. Auto-promoting the two let a single bad probe run block
        # five routes on 2026-09-09 (review/45 §20.8 requires a human-reviewed promotion).
        assert r.get("hard_input_ceiling") is None
        assert r["observed_recovery_seconds"] == 30.5
        assert r["retry_after_trustworthy"] is False
        assert r["upstream_429_default"] == "upstream_capacity"


def test_observed_characterization_fields_invalid_rejects():
    raw = {
        "providers": {"test_prov": {"api_base": "https://api.test.com"}},
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "routes": [
            {
                "route_id": "test_route_bad",
                "model": "test/model",
                "provider": "test_prov",
                "input_context_limit": 100000,
                "output_context_limit": 4096,
                "observed_input_ceiling": 200000,  # exceeds input_context_limit
            }
        ],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        with pytest.raises(ValueError, match="observed_input_ceiling"):
            compile_llm_limits.compile_limits()


def test_observed_rpm_lowers_the_effective_limit_but_never_raises_it():
    """`observed_rpm` is consumed in one direction only.

    Lowering is safety-positive (it prevents 429s; worst case the route runs slower than it
    could). Raising would bet a route can absorb more than its authored limit on the strength of
    one probe run, whose worst case is sustained overdrive into throttling. And no measurement may
    drive a limit to 0 -- that is this repository's "paused" convention, and it would silently
    remove the route from dispatch, which is exactly how a bad probe run blocked five routes on
    2026-09-09.
    """

    def _rpm(observed, declared):
        raw = {
            "providers": {
                "test_prov": {
                    "api_base": "https://api.test.com",
                    "structured_output_method": "json_schema",
                    "accounts": [{"id": "primary", "api_key_env": "TEST_KEY"}],
                }
            },
            "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
            "routes": [
                {
                    "route_id": "r1",
                    "model": "test/model",
                    "provider": "test_prov",
                    "input_context_limit": 100000,
                    "output_context_limit": 4096,
                    "rpm": declared,
                    "observed_rpm": observed,
                }
            ],
        }
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(
                compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
            )
            return compile_llm_limits.compile_limits()["routes_by_id"]["r1"]["rpm"]

    assert _rpm(5, 30) == 5, "a measured limit below the declared one must clamp it down"
    assert _rpm(90, 30) == 30, "a measured limit above the declared one must NOT raise it"
    # A positive fractional observation must stay exactly as measured, not be floored up to 1.0
    # (CodeRabbit, 2026-09-13): validation already rejects `observed_rpm <= 0` outright, so there
    # is no path through which a real observation could reach here as 0 -- a floor of 1.0 instead
    # silently raised a genuine sub-1.0 measurement, the opposite of what a one-way clamp permits.
    assert _rpm(0.2, 30) == 0.2, "positive measurements must remain fractional, never floored up"


def test_nvidia_provider_wide_rpm_is_not_below_the_sum_of_its_own_routes():
    """Regression guard for the nvidia block's stale comment/value (fixed alongside the Nemotron
    migration): its provider-wide `rpm` is explicitly documented as a safety net only, with
    per-route pacing meant to be the real binding constraint -- unlike e.g. Mistral, whose
    provider-wide `rpm` genuinely IS an account-wide limit shared by every model by design, so
    this check is NVIDIA-specific rather than a rule for every provider."""
    raw = _raw_provider_limits()
    nvidia_routes = [route for route in raw["routes"] if route["provider"] == "nvidia"]
    assert nvidia_routes, "expected at least one nvidia route in config/provider_limits.yml"
    route_rpm_sum = sum(route.get("rpm", 0) or 0 for route in nvidia_routes)
    provider_rpm = raw["providers"]["nvidia"]["rpm"]
    assert provider_rpm >= route_rpm_sum, (
        f"providers['nvidia'].rpm ({provider_rpm}) is below the sum of its own routes' rpm "
        f"({route_rpm_sum}); per-route pacing can never be the binding constraint like this"
    )


def _also_serves_route(**overrides):
    route = {
        "route_id": "nv_v41",
        "model": "nvidia/v41",
        "model_key": "ds/v4.1",
        "provider": "nvidia",
        "account_id": "primary",
        "upstream_model": "deepseek-ai/deepseek-v4.1-flash",
        "input_context_limit": 1000,
        "output_context_limit": 100,
        "also_serves": ["ds/v4-flash", "ds/v4-pro"],
    }
    route.update(overrides)
    return route


def test_also_serves_lists_one_route_in_several_pools_without_aliasing_them():
    orca = {
        "route_id": "orca",
        "model": "ds/v4-flash",
        "provider": "orcarouter",
        "account_id": "primary",
        "upstream_model": "deepseek-v4-flash",
        "input_context_limit": 1000,
        "output_context_limit": 100,
    }
    _routes, by_id, model_map, aliases = compile_llm_limits._validated_routes(
        [orca, _also_serves_route()]
    )
    assert model_map["ds/v4.1"] == ["nv_v41"]
    assert model_map["ds/v4-flash"] == ["orca", "nv_v41"]
    assert model_map["ds/v4-pro"] == ["nv_v41"]
    assert by_id["nv_v41"]["model"] == "ds/v4.1"
    assert "ds/v4-pro" not in aliases and "ds/v4-flash" not in aliases


@pytest.mark.parametrize(
    "also_serves",
    [
        "ds/v4-pro",  # not a list
        ["ds/v4-pro", "ds/v4-pro"],  # duplicate
        ["ds/v4.1"],  # its own primary pool
        [""],  # blank
    ],
)
def test_also_serves_rejects_malformed_lists(also_serves):
    with pytest.raises(ValueError, match="also_serves"):
        compile_llm_limits._validated_routes([_also_serves_route(also_serves=also_serves)])


def test_also_serves_rejects_an_alias_instead_of_a_canonical_pool():
    aliased = {
        "route_id": "orca",
        "model": "orcarouter/ds-v4-flash",
        "model_key": "ds/v4-flash",
        "provider": "orcarouter",
        "account_id": "primary",
        "upstream_model": "deepseek-v4-flash",
        "input_context_limit": 1000,
        "output_context_limit": 100,
    }
    with pytest.raises(ValueError, match="alias"):
        compile_llm_limits._validated_routes(
            [aliased, _also_serves_route(also_serves=["orcarouter/ds-v4-flash"])]
        )


@pytest.mark.parametrize(
    ("params", "match"),
    [
        ({"model": "other"}, "unsupported keys"),
        ({}, "non-empty mapping"),
        ("enable_thinking=false", "non-empty mapping"),
    ],
)
def test_request_params_are_limited_to_provider_controls(params, match):
    with pytest.raises(ValueError, match=match):
        compile_llm_limits._validate_request_params({"route_id": "r", "request_params": params})


def test_reasoning_controls_are_compiled_for_the_worker_and_not_applied_by_default():
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)["routes_by_id"]
    ultra = worker["nvidia_nemotron_3_ultra_550b_a55b_free"]
    assert ultra["request_params"] is None  # thinking is never switched off route-wide
    assert ultra["reasoning_controls"]["off"] == {
        "chat_template_kwargs": {"enable_thinking": False}
    }


@pytest.mark.parametrize(
    ("controls", "match"),
    [
        ({"medium": {"reasoning_effort": "medium"}}, "unknown level"),
        ({False: {"reasoning_effort": "low"}}, "quote"),
        ({"off": {"model": "x"}}, "unsupported keys"),
        ({"off": None}, "non-empty mapping"),
        ({"off": {}}, "non-empty mapping"),
    ],
)
def test_reasoning_controls_are_validated(controls, match):
    with pytest.raises(ValueError, match=match):
        compile_llm_limits._validate_reasoning_controls(
            {"route_id": "r", "reasoning_controls": controls}
        )


def test_qwen_daily_tokens_are_compiled_with_safety_buffer():
    # Compares with the configured values, not fixed numbers: the automatic rate tightening edits
    # them, and a pinned `rpd` failed it on 2026-12-28.
    raw = pyyaml.safe_load(PROVIDER_LIMITS_YAML.read_text(encoding="utf-8"))
    source = next(r for r in raw["routes"] if r["route_id"] == "groq_qwen_3_8_27b_primary")
    compiled = compile_llm_limits.compile_limits()
    route = compiled["routes_by_id"][source["route_id"]]
    buffered_tpd = int(source["tpd"] * 0.9)
    assert route["tpd"] == buffered_tpd
    assert route["rpm"] == source["rpm"]
    assert route["rpd"] == source["rpd"]
    worker = compile_llm_limits._worker_catalog(compiled)
    assert worker["routes_by_id"][route["route_id"]]["tpd"] == buffered_tpd


def test_route_tier_is_validated_and_beatapi_chat_routes_are_backups():
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)
    beatapi = [r for r in worker["routes_by_id"].values() if r["provider"] == "beatapi"]
    secondary = [r for r in worker["routes_by_id"].values() if r["provider"] == "beatapi_secondary"]
    chat = [r for r in beatapi if r["api_shape"] != "systemone"]
    assert chat and all(r["tier"] == "backup" for r in chat)
    # The secondary account's free entitlement shrank 2026-10-31 (V4 Flash, V4 Pro and GPT-6
    # Astra now answer 403 "not available on free credit"). Its route list changes through
    # provider-catalog `/apply` PRs, so this checks the invariants rather than a fixed set (a
    # pinned set failed the 2026-11-20 `/apply`): every secondary model also exists on primary.
    assert secondary
    primary_models = {r["upstream_model"] for r in chat}
    assert {r["upstream_model"] for r in secondary} <= primary_models
    assert all(r["tier"] == "backup" and not r["yields_to"] for r in secondary)
    # JEV is the account's primary (review/53 PR2). The chat backups yielded to it until the
    # review/58 WP3a stand-down; a route that is off (rpd: 0) must not hold any route back.
    jev = worker["routes_by_id"]["beatapi_jev_1_13_free"]
    assert jev["tier"] is None and jev["api_shape"] == "systemone"
    assert jev["rpd"] == 0
    assert all(not r["yields_to"] for r in chat)
    # Every other route is primary by omission.
    assert all(
        r["tier"] is None
        for r in worker["routes_by_id"].values()
        if r["provider"] not in {"beatapi", "beatapi_secondary"}
    )


def test_route_tier_rejects_unknown_values():
    raw = {
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": {"example": {}},
        "routes": [_route("example", "example/model", tier="fallback")],
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        with pytest.raises(ValueError, match="unknown tier"):
            compile_llm_limits.compile_limits()


def _compile_raw(routes):
    raw = {
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        "providers": {"example": {}},
        "routes": routes,
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        return compile_llm_limits.compile_limits()


@pytest.mark.parametrize(
    ("route_extra", "match"),
    [
        ({"api_shape": "fax"}, "unknown api_shape"),
        ({"request_path": "systemone"}, "request_path must be a string starting with '/'"),
        ({"yields_to": "jev"}, "yields_to must be a list of route ids"),
        ({"yields_to": ["a"]}, "cannot yield to itself"),
        ({"yields_to": ["missing"]}, "yields_to unknown route"),
    ],
)
def test_api_shape_request_path_and_yields_to_are_validated(route_extra, match):
    with pytest.raises(ValueError, match=match):
        _compile_raw([_route("a", "example/a", **route_extra)])


def test_a_systemone_route_is_worker_only_and_carries_its_shape():
    compiled = _compile_raw(
        [
            _route("jev", "example/jev", api_shape="systemone", request_path="/systemone"),
            _route("chat", "example/chat", yields_to=["jev"]),
        ]
    )
    worker = compile_llm_limits._worker_catalog(compiled)["routes_by_id"]
    assert worker["jev"]["api_shape"] == "systemone"
    assert worker["jev"]["request_path"] == "/systemone"
    assert worker["chat"]["yields_to"] == ["jev"]
    python_routes = {
        route["route_id"]: route for route in compile_llm_limits._python_routes(compiled)["routes"]
    }
    # A direct LiteLLM call would send a chat completion, so only the Worker may reach it.
    assert python_routes["jev"]["transports"] == []
    assert python_routes["chat"]["transports"] == ["direct"]


def test_explicit_high_max_controls_preserve_default_request_parameters():
    for level in ("high", "max"):
        compile_llm_limits._validate_reasoning_controls(
            {"route_id": "evaluation", "reasoning_controls": {level: {"reasoning_effort": level}}}
        )
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)["routes_by_id"]
    for route_id in (
        "gemini_3_8_flash_primary",
        "gemini_3_8_flash_secondary",
    ):
        route = worker[route_id]
        assert route["reasoning_controls"] == {
            "off": {"reasoning_effort": "none"},
            "low": {"reasoning_effort": "low"},
            "high": {"reasoning_effort": "high"},
        }
        assert route["request_params"] is None


@pytest.mark.parametrize("retire_kimi", [False, True])
def test_max_controls_match_python_worker_without_changing_defaults(monkeypatch, retire_kimi):
    raw = _raw_provider_limits()
    if retire_kimi:
        raw["routes"] = [r for r in raw["routes"] if r["route_id"] != "nvidia_kimi_k3_free"]
    # Exercise compilation independently of any particular live route, which may be retired.
    route = dict(raw["routes"][0])
    route.update(
        route_id="test_max_controls",
        upstream_model="test-max-controls",
        reasoning_controls={"max": {"reasoning_effort": "max"}},
    )
    route.pop("request_params", None)
    route.pop("yields_to", None)
    raw["routes"].append(route)
    monkeypatch.setattr(compile_llm_limits.yaml, "safe_load", lambda *_: raw)
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)["routes_by_id"]
    python = {
        route["route_id"]: route for route in compile_llm_limits._python_routes(compiled)["routes"]
    }
    for routes in (worker, python):
        for route_id in ("test_max_controls", "nvidia_kimi_k3_free"):
            if route_id in routes:
                assert routes[route_id]["reasoning_controls"] == {
                    "max": {"reasoning_effort": "max"}
                }
                assert routes[route_id].get("request_params") is None


def test_gateway_route_attempt_override_precedes_provider_default(monkeypatch):
    raw = compile_llm_limits.yaml.safe_load(compile_llm_limits.INPUT_YAML.read_text())
    raw["providers"]["gemini"]["ai_gateway_max_attempts"] = 3
    monkeypatch.setattr(compile_llm_limits.yaml, "safe_load", lambda *_: raw)
    compiled = compile_llm_limits.compile_limits()
    worker = compile_llm_limits._worker_catalog(compiled)
    python_routes = {
        route["route_id"]: route for route in compile_llm_limits._python_routes(compiled)["routes"]
    }
    for catalog in [worker["routes_by_id"], python_routes]:
        assert catalog["gemma_4_31b_primary"]["ai_gateway_max_attempts"] == 1
        assert catalog["gemma_4_31b_secondary"]["ai_gateway_max_attempts"] == 1
        assert catalog["gemma_4_26b_primary"]["ai_gateway_max_attempts"] == 3


@pytest.mark.parametrize("value", [0, 6, True, "1", 1.5])
def test_gateway_route_attempt_override_rejects_invalid_values(monkeypatch, value):
    raw = compile_llm_limits.yaml.safe_load(compile_llm_limits.INPUT_YAML.read_text())
    route = next(r for r in raw["routes"] if r["route_id"] == "gemma_4_31b_primary")
    route["ai_gateway_max_attempts"] = value
    monkeypatch.setattr(compile_llm_limits.yaml, "safe_load", lambda *_: raw)
    with pytest.raises(ValueError, match="ai_gateway_max_attempts must be an integer"):
        compile_llm_limits.compile_limits()


def _compile_pooled(raw):
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(
            compile_llm_limits, "yaml", type("Yaml", (), {"safe_load": lambda *_: raw})
        )
        return compile_llm_limits.compile_limits()


def _pooled_raw(provider_rpd, route_rpd=100, **top):
    return {
        "structured_output_methods": STRUCTURED_OUTPUT_METHODS,
        **top,
        "providers": {
            "pool": {
                "api_base": "https://pool.example.com",
                "structured_output_method": "json_schema",
                "rpd": provider_rpd,
                "accounts": [{"id": "primary", "api_key_env": "POOL_KEY"}],
            }
        },
        "routes": [
            {
                "route_id": f"pool_{name}",
                "model": f"pool/{name}",
                "provider": "pool",
                "upstream_model": name,
                "input_context_limit": 1000,
                "output_context_limit": 500,
                "rpd": route_rpd,
            }
            for name in ("a", "b")
        ],
    }


def test_provider_rpd_reaches_the_worker_catalog_and_every_python_route():
    compiled = _compile_pooled(_pooled_raw(800))
    assert compiled["providers"]["pool"]["rpd"] == 800
    python_routes = compile_llm_limits._python_routes(compiled)["routes"]
    assert {r["provider_rpd"] for r in python_routes} == {800}


def test_a_provider_without_rpd_compiles_no_pool():
    raw = _pooled_raw(800)
    del raw["providers"]["pool"]["rpd"]
    compiled = _compile_pooled(raw)
    assert "rpd" not in compiled["providers"]["pool"]
    python_routes = compile_llm_limits._python_routes(compiled)["routes"]
    assert all("provider_rpd" not in r for r in python_routes)


@pytest.mark.parametrize("bad", [0, -1, 1.5, "800", True])
def test_rejects_invalid_provider_wide_rpd(bad):
    with pytest.raises(ValueError, match="invalid provider-wide rpd"):
        _compile_pooled(_pooled_raw(bad))


def test_rejects_a_route_rpd_above_its_providers_shared_pool():
    with pytest.raises(ValueError, match="above its provider's shared daily pool"):
        _compile_pooled(_pooled_raw(800, route_rpd=801))
    _compile_pooled(_pooled_raw(800, route_rpd=800))  # equal is fine: one route may take it all


def test_split_cap_multiplier_scales_the_provider_pool_with_its_routes():
    compiled = _compile_pooled(_pooled_raw(800, route_rpd=400, split_cap_multiplier=0.5))
    assert compiled["providers"]["pool"]["rpd"] == 400
    assert {r["rpd"] for r in compiled["routes_by_id"].values()} == {200}
    python_routes = compile_llm_limits._python_routes(compiled)["routes"]
    assert {r["provider_rpd"] for r in python_routes} == {400}


def test_orcarouter_declares_its_one_shared_800_per_day_pool():
    """Verified 2026-11-09: DeepSeek, HY3 and GLM answered the same 429 with the same Retry-After
    while HY3 had no recorded usage, so OrcaRouter's free tier is one account-level pool."""
    raw = _raw_provider_limits()
    assert raw["providers"]["orcarouter"]["rpd"] == 800
    for route in raw["routes"]:
        if route.get("provider") == "orcarouter":
            assert route["rpd"] <= 800


# review/58 B2: optional per-route response timeout.
# review/58 §12.5 (R2-F): every production route pins its timeout; only the slow reasoning
# routes use the 780 s ceiling, every other route not listed here pins the ordinary 720 s.
SLOW_REASONING_ROUTES = [
    "orcarouter_zai_glm_5_3_flash_free",
    "nvidia_nemotron_3_ultra_550b_a55b_free",
    "kilo_nvidia_nemotron_3_ultra_550b_a55b_free",
    "openrouter_nvidia_nemotron_3_ultra_550b_a55b_free",
]
RESPONSE_TIMEOUT_ROUTES = {
    240: ["gemma_4_31b_primary", "gemma_4_31b_secondary"],
    300: [
        "gemini_3_5_flash_lite_primary",
        "gemini_3_5_flash_lite_secondary",
        "gemini_3_1_flash_lite_primary",
        "gemini_3_1_flash_lite_secondary",
    ],
    420: ["orcarouter_deepseek_v4_flash_free"],
    # review/75: the streamed BeatAPI routes.
    780: [
        *SLOW_REASONING_ROUTES,
        "beatapi_deepseek_v4_1_flash_free",
        "beatapi_secondary_deepseek_v4_1_flash_free",
        "beatapi_glm_5_3_flash_free",
        "beatapi_secondary_glm_5_3_flash_free",
    ],
}


@pytest.mark.parametrize("bad", [0, -1, 1.5, "240", True, [240]])
def test_response_timeout_seconds_rejects_invalid_values(bad):
    with pytest.raises(ValueError, match="invalid response_timeout_seconds"):
        _compile_raw([_route("a", "example/a", response_timeout_seconds=bad)])


def test_response_timeout_seconds_cannot_exceed_the_global_ceiling():
    ceiling = compile_llm_limits._global_max_response_seconds()
    with pytest.raises(ValueError, match="above the global MAX_RESPONSE_SECONDS"):
        _compile_raw([_route("a", "example/a", response_timeout_seconds=ceiling + 1)])
    compiled = _compile_raw([_route("a", "example/a", response_timeout_seconds=ceiling)])
    assert compiled["routes_by_id"]["a"]["response_timeout_seconds"] == ceiling


def test_response_timeout_seconds_unset_passes_through_as_null():
    compiled = _compile_raw(
        [_route("a", "example/a"), _route("b", "example/b", response_timeout_seconds=None)]
    )
    worker = compile_llm_limits._worker_catalog(compiled)["routes_by_id"]
    assert worker["a"]["response_timeout_seconds"] is None
    assert worker["b"]["response_timeout_seconds"] is None


def test_response_timeout_seconds_reaches_worker_and_python_catalogs():
    compiled = _compile_raw([_route("a", "example/a", response_timeout_seconds=240)])
    worker_route = compile_llm_limits._worker_catalog(compiled)["routes_by_id"]["a"]
    assert worker_route["response_timeout_seconds"] == 240
    python_routes = compile_llm_limits._python_routes(compiled)["routes"]
    assert python_routes[0]["response_timeout_seconds"] == 240


def test_production_response_timeouts_are_exactly_the_review_58_set():
    worker = compile_llm_limits._worker_catalog(compile_llm_limits.compile_limits())
    listed = {rid: value for value, rids in RESPONSE_TIMEOUT_ROUTES.items() for rid in rids}
    actual = {
        rid: route["response_timeout_seconds"]
        for rid, route in worker["routes_by_id"].items()
        if route.get("dispatch_mode") != "cloud_run_batch"
    }
    expected = {rid: listed.get(rid, 720) for rid in actual}
    assert actual == expected
    ceiling = compile_llm_limits._global_max_response_seconds()
    assert ceiling == 780
    assert all(value <= ceiling for value in actual.values())
    assert set(listed) <= set(actual)


@pytest.mark.pin_rule
def test_above_720_every_route_must_pin_its_response_timeout():
    ceiling = compile_llm_limits._global_max_response_seconds()
    assert ceiling > compile_llm_limits.ROUTE_RESPONSE_SECONDS_DEFAULT
    with pytest.raises(ValueError, match="must pin response_timeout_seconds"):
        _compile_raw([_route("a", "example/a")])
    compiled = _compile_raw([_route("a", "example/a", response_timeout_seconds=720)])
    assert compiled["routes_by_id"]["a"]["response_timeout_seconds"] == 720


@pytest.mark.pin_rule
def test_at_720_an_unset_timeout_still_means_the_global_value(monkeypatch):
    monkeypatch.setattr(compile_llm_limits, "_global_max_response_seconds", lambda: 720)
    compiled = _compile_raw([_route("a", "example/a")])
    assert compiled["routes_by_id"]["a"].get("response_timeout_seconds") is None


def test_slow_route_reasoning_controls_match_what_the_worker_sends():
    """review/58 §12.5 and #2689: the Python side expresses the same controls the Worker sends."""
    from citypods.compute.llm_policy import ROUTE_REGISTRY, route_reasoning_controls

    ultra = ROUTE_REGISTRY["nvidia_nemotron_3_ultra_550b_a55b_free"]
    assert route_reasoning_controls(ultra, "off") == {
        "chat_template_kwargs": {"enable_thinking": False}
    }
    assert route_reasoning_controls(ultra, None) == {}
    for route_id in (
        "kilo_nvidia_nemotron_3_ultra_550b_a55b_free",
        "openrouter_nvidia_nemotron_3_ultra_550b_a55b_free",
    ):
        route = ROUTE_REGISTRY[route_id]
        assert route_reasoning_controls(route, "off") == {"reasoning_effort": "none"}, route_id
        assert route_reasoning_controls(route, None) == {}, route_id
    glm = ROUTE_REGISTRY["orcarouter_zai_glm_5_3_flash_free"]
    assert route_reasoning_controls(glm, "low") == {"reasoning_effort": "low"}
    assert route_reasoning_controls(glm, None) == {}
    assert route_reasoning_controls(glm, "off") == {}  # thinking cannot be disabled on GLM


def test_every_openai_compatible_direct_model_is_one_litellm_can_call():
    """A prefix LiteLLM has no adapter for fails a direct call before it reaches the provider."""
    litellm = pytest.importorskip("litellm")
    compiled = compile_llm_limits.compile_limits()
    for route in compile_llm_limits._python_routes(compiled)["routes"]:
        if route["direct_model"]:
            litellm.get_llm_provider(route["direct_model"])


@pytest.mark.parametrize(
    ("route_id", "key_env"),
    [
        ("beatapi_glm_5_3_flash_free", "BEATAPI_API_KEY"),
        ("beatapi_secondary_glm_5_3_flash_free", "BEATAPI_API_KEY_SECONDARY"),
    ],
)
def test_direct_beatapi_call_sends_its_own_key_to_beatapi(monkeypatch, route_id, key_env):
    """The `openai/` selector would default to OpenAI's endpoint without an explicit api_base."""
    monkeypatch.setenv(key_env, "account-key")
    monkeypatch.delenv("AI_GATEWAY_ENABLED", raising=False)
    route = ROUTE_REGISTRY[route_id]
    backend = LiteLLMBackend(LLMBackendConfig(model=route.model))
    job = InferenceJob(task="tag", inputs={"content": "x"}, recipe_hash="r")

    options = backend._provider_options(job, route.direct_model, route=route, direct=True)

    assert options["model"].startswith("openai/")
    assert options["api_base"] == "https://api.beatapi.io/v1"
    assert options["api_key"] == "account-key"
