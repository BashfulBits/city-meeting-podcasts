"""Verified route aliases are narrow and never attest to serving weights."""

from citypods.compute.returned_model_identity import (
    accepted_returned_models,
    returned_model_status,
)

ROUTE = "orcarouter_zai_glm_5_3_flash_free"
REQUESTED = "z-ai/glm-5.3-flash-free"
DIRECT = "orcarouter/z-ai/glm-5.3-flash-free"
ALIAS = "zai-org/glm-5.3-flash"
SHORT_ALIAS = "glm-5.3-flash"


def test_identity_accepts_only_the_reviewed_alias_on_its_physical_route():
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, REQUESTED) == "exact"
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, DIRECT) == "exact"
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, ALIAS) == "alias"
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, SHORT_ALIAS) == "alias"
    assert SHORT_ALIAS in accepted_returned_models(ROUTE, REQUESTED)
    assert ALIAS in accepted_returned_models(ROUTE, REQUESTED)
    assert returned_model_status("another-route", REQUESTED, DIRECT, ALIAS) == "unknown"
    assert returned_model_status(ROUTE, "z-ai/glm-5.3", DIRECT, ALIAS) == "unknown"
    assert returned_model_status("another-route", REQUESTED, DIRECT, SHORT_ALIAS) == "unknown"
    assert returned_model_status(ROUTE, "z-ai/glm-5.3", DIRECT, SHORT_ALIAS) == "unknown"


def test_unreviewed_response_names_and_missing_values_stay_unknown():
    for value in (None, "", "zai-org/glm-5.3", "zai-org/glm-5.4-flash"):
        assert returned_model_status(ROUTE, REQUESTED, DIRECT, value) == "unknown"


def test_approved_short_name_rejects_flashx_full_version_family_and_case_variants():
    for value in (
        "glm-5.3",
        "glm-5.3-flashx",
        "glm-5.3-flashx-legal",
        "glm-5.3-flash-free",
        "glm-5.4-flash",
        "glm-5.2-flash",
        "GLM-5.3-Flash",
        "z-ai/glm-5.3",
        "gemini-3.8-flash",
        "gpt-6.1-sol-free",
        None,
        "",
    ):
        status = returned_model_status(ROUTE, REQUESTED, DIRECT, value)
        assert status == ("exact" if value in (REQUESTED, DIRECT) else "unknown")


def test_beatapi_gpt_routes_have_no_alias_and_unknown_names_are_held():
    for route, up in (
        ("beatapi_gpt_6_1_sol_free", "gpt-6.1-sol-free"),
        ("beatapi_gpt_6_astra_free", "gpt-6-astra-free"),
    ):
        assert returned_model_status(route, up, up, "claude-sonnet") == "unknown"
        assert returned_model_status(route, up, up, "gpt-6.1-sol") == "unknown"
