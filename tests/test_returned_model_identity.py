"""Verified route aliases are narrow and never attest to serving weights."""

from citypods.compute.returned_model_identity import (
    accepted_returned_models,
    returned_model_status,
)

ROUTE = "orcarouter_zai_glm_5_3_flash_free"
REQUESTED = "z-ai/glm-5.3-flash-free"
DIRECT = "orcarouter/z-ai/glm-5.3-flash-free"
ALIAS = "zai-org/glm-5.3-flash"


def test_identity_accepts_only_the_reviewed_alias_on_its_physical_route():
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, REQUESTED) == "exact"
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, DIRECT) == "exact"
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, ALIAS) == "alias"
    assert ALIAS in accepted_returned_models(ROUTE, REQUESTED)
    assert returned_model_status("another-route", REQUESTED, DIRECT, ALIAS) == "unknown"
    assert returned_model_status(ROUTE, "z-ai/glm-5.3", DIRECT, ALIAS) == "unknown"


def test_unreviewed_response_names_and_missing_values_stay_unknown():
    for value in (None, "", "glm-5.3-flash", "zai-org/glm-5.3", "zai-org/glm-5.4-flash"):
        assert returned_model_status(ROUTE, REQUESTED, DIRECT, value) == "unknown"


def test_proposed_short_name_is_candidate_only_and_never_admitted():
    from citypods.compute.returned_model_identity import is_proposed_alias

    assert is_proposed_alias(ROUTE, REQUESTED, "glm-5.3-flash")
    # Not admitted: the gate still holds it and it is not an accepted name.
    assert returned_model_status(ROUTE, REQUESTED, DIRECT, "glm-5.3-flash") == "unknown"
    assert "glm-5.3-flash" not in accepted_returned_models(ROUTE, REQUESTED)


def test_proposed_alias_rejects_flash_full_version_family_and_route_substitutions():
    from citypods.compute.returned_model_identity import is_proposed_alias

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
        assert not is_proposed_alias(ROUTE, REQUESTED, value)
    assert not is_proposed_alias("another-route", REQUESTED, "glm-5.3-flash")
    assert not is_proposed_alias(ROUTE, "z-ai/glm-5.3", "glm-5.3-flash")


def test_beatapi_gpt_routes_have_no_alias_and_unknown_names_are_held():
    from citypods.compute.returned_model_identity import is_proposed_alias

    for route, up in (
        ("beatapi_gpt_6_1_sol_free", "gpt-6.1-sol-free"),
        ("beatapi_gpt_6_astra_free", "gpt-6-astra-free"),
    ):
        assert not is_proposed_alias(route, up, "claude-sonnet")
        assert returned_model_status(route, up, up, "gpt-6.1-sol") == "unknown"
