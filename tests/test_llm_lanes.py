"""The LLM dispatch lane registry: config validation, and the pins that guard the catalog.

`config/site_config.yml`'s `llm_lanes` block is the single source of truth for both halves of the
dispatch contract -- which models a lane may use, and what it may spend at the v2 ingress Worker.
These tests cover the three things that can go wrong with that arrangement:

1. A malformed or self-contradictory lane entry is accepted.
2. A dispatching purpose exists in code with no lane entry (or vice versa), which is how the
   deployed reservation map came to reserve 10,000 daily write units under `topic-tags` and
   `moments` while the client sent `topic-tags:tagger`, `topic-tags:prelabeler`, `r6-moments`, and
   `r6-judge` -- capacity withheld from every real lane and usable by none.
3. A model string that feeds a recipe hash changes, silently re-queueing the whole catalog.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from citypods.compute.llm_lanes import (
    LIVE_PURPOSES,
    NON_DISPATCHING_PURPOSES,
    PRODUCER_PURPOSES,
    LaneConfig,
    UnclassifiedLaneError,
    UnregisteredLaneError,
    clear_cache,
    lane_for,
    load_families,
    load_lanes,
    parse_families,
    parse_lanes,
    validate_lane_classification,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SITE_CONFIG = REPO_ROOT / "config" / "site_config.yml"
COMPILED_RESERVATIONS = (
    REPO_ROOT / "workers" / "llm-dispatch-v2" / "src" / "ingress_reservations.json"
)

# Every LLMRequestPolicy.purpose in the codebase that can reach the ingress Worker. Kept as an
# explicit list rather than derived by grepping: the point is that adding a dispatching call site
# forces a deliberate edit here and in config, not that a regex silently keeps up.
DISPATCHING_PURPOSES = frozenset(
    {
        "chapter-agenda",
        "chapter-locator",
        # review/62 (GH#2859): queued by ProviderChapterTitlesStage (flag-gated, default off).
        "chapter-titles",
        "topic-tags:tagger",
        "r6-moments",
        # review/53: registered in PR2; anchor and sibling dispatched by the judge stage since PR4,
        # the adjudicator by PR5; only remedy:p3 is pending -- see PENDING_DISPATCH_PURPOSES below.
        "judge:anchor",
        "judge:sibling",
        "judge:adjudicator",
        "remedy:p3",
        # #2249: city onboarding and the remedy classifier, queued at priority 0.
        "interactive-classify",
    }
)
# Purposes whose producer is not enabled yet. A reservation is subtracted from every other lane's
# headroom, so a lane nothing dispatches to must reserve zero; review/53 PR4 and PR5 moved the
# judge lanes out and set their reservations in the same changes that started their dispatch.
PENDING_DISPATCH_PURPOSES = frozenset(
    {"remedy:p3"}
)  # P3 stays closed until all exact route admissions exist


def _lane(**overrides):
    entry = {
        "models": ["m1"],
        "max_dispatches_per_run": 10,
        "daily_write_units": 100,
        "telemetry": {
            "producer": "test",
            "unit": "episode",
            "completion": "consumed",
            "scope": "retained_catalog",
        },
    }
    entry.update(overrides)
    return {"a-purpose": entry}


class TestParsing:
    @pytest.mark.parametrize(
        "change",
        [
            None,
            {"extra": True},
            {"producer": " "},
            {"unit": " "},
            {"scope": "unknown"},
            {"completion": "queued"},
        ],
    )
    def test_rejects_invalid_telemetry_contracts(self, change):
        config = _lane()
        if change is None:
            config["a-purpose"].pop("telemetry")
        else:
            config["a-purpose"]["telemetry"].update(change)
        with pytest.raises(ValueError, match="telemetry"):
            parse_lanes(config)

    def test_normalizes_telemetry_identity_fields(self):
        config = _lane()
        config["a-purpose"]["telemetry"].update(producer=" test ", unit=" episode ")
        lane = parse_lanes(config)["a-purpose"]
        assert lane.telemetry_producer == "test"
        assert lane.telemetry_unit == "episode"

    def test_accepts_a_well_formed_lane(self):
        lanes = parse_lanes(_lane())
        assert lanes["a-purpose"] == LaneConfig(
            purpose="a-purpose",
            models=("m1",),
            max_dispatches_per_run=10,
            reserved_write_units=0,
            daily_write_units=100,
            dispatch_shape="pooled",
            telemetry_producer="test",
        )

    @pytest.mark.parametrize("block", [None, {}, [], "nope"])
    def test_rejects_a_missing_or_non_mapping_block(self, block):
        with pytest.raises(ValueError, match="llm_lanes"):
            parse_lanes(block)

    def test_rejects_empty_models(self):
        with pytest.raises(ValueError, match="non-empty list"):
            parse_lanes(_lane(models=[]))

    @pytest.mark.parametrize("model", [None, 3, "", "   ", ["nested"]])
    def test_rejects_a_model_that_is_not_a_non_empty_string(self, model):
        # `str(model)` would have produced the route names "None", "3" and "", none of which any
        # llm_routes.json entry can match. Such a lane compiles and admits jobs at ingress, and
        # every one is then indexed under the `__unroutable__` sentinel and never claimed -- quota
        # spent on work that can never run.
        with pytest.raises(ValueError, match="non-empty string"):
            parse_lanes(_lane(models=[model]))

    def test_strips_surrounding_whitespace_from_models(self):
        assert parse_lanes(_lane(models=[" m1 "]))["a-purpose"].models == ("m1",)

    def test_rejects_duplicate_models(self):
        # A duplicate would double-count the lane's per-job ingress write units against its budget.
        with pytest.raises(ValueError, match="duplicates"):
            parse_lanes(_lane(models=["m1", "m1"]))

    def test_rejects_a_reservation_larger_than_its_own_daily_cap(self):
        # Reserved units are subtracted from every OTHER lane's usable headroom, so a reservation
        # the lane itself can never spend is capacity destroyed rather than merely misallocated.
        with pytest.raises(ValueError, match="never spend"):
            parse_lanes(_lane(reserved_write_units=200, daily_write_units=100))

    def test_rejects_a_budget_too_small_for_one_job(self):
        with pytest.raises(ValueError, match="never admit a single job"):
            parse_lanes(_lane(daily_write_units=2))

    def test_rejects_an_unknown_dispatch_shape(self):
        with pytest.raises(ValueError, match="dispatch_shape"):
            parse_lanes(_lane(dispatch_shape="broadcast"))

    @pytest.mark.parametrize("field", ["max_dispatches_per_run", "daily_write_units"])
    def test_rejects_non_integer_budgets(self, field):
        with pytest.raises(ValueError, match=field):
            parse_lanes(_lane(**{field: "lots"}))

    def test_rejects_a_run_cap_above_what_the_daily_budget_funds(self):
        # Not a harmless ceiling: the producer submits to the run cap and the Worker rejects
        # everything past the daily budget, so the surplus is wasted ingress traffic that reads
        # as a lane failing to fill its quota. Four lanes shipped with this skew.
        with pytest.raises(ValueError, match="rejected at ingress"):
            parse_lanes(_lane(max_dispatches_per_run=100, daily_write_units=100))

    def test_rejects_registering_a_non_dispatching_purpose(self):
        with pytest.raises(ValueError, match="never reaches the ingress Worker"):
            parse_lanes({"topic-tags:rules": _lane()["a-purpose"]})


class TestBackupModels:
    """LaneConfig.backup_models/backup_after_attempts: a generic preferred+backup mechanism."""

    def test_accepts_backup_models_with_a_threshold(self):
        lane = parse_lanes(_lane(backup_models=["m2"], backup_after_attempts=5))["a-purpose"]
        assert lane.backup_models == ("m2",)
        assert lane.backup_after_attempts == 5

    def test_defaults_to_no_backup_models(self):
        lane = parse_lanes(_lane())["a-purpose"]
        assert lane.backup_models == ()
        assert lane.backup_after_attempts is None

    def test_rejects_backup_models_without_a_threshold(self):
        with pytest.raises(ValueError, match="backup_models must be a non-empty list"):
            parse_lanes(_lane(backup_models=["m2"]))

    def test_rejects_a_threshold_without_backup_models(self):
        with pytest.raises(ValueError, match="backup_models must be a non-empty list"):
            parse_lanes(_lane(backup_after_attempts=5))

    def test_allows_a_pooled_model_as_backup_for_its_retry_budget(self):
        # Repeating a pooled model adds no routes (the Worker de-duplicates them); a non-empty
        # backup_models is what raises the Worker's retry ceilings for the lane.
        lane = parse_lanes(_lane(backup_models=["m1"], backup_after_attempts=5))
        assert lane["a-purpose"].backup_models == ("m1",)

    def test_parses_a_per_model_reasoning_level(self):
        lanes = parse_lanes(_lane(reasoning={"m1": "off"}))
        assert lanes["a-purpose"].reasoning_levels == {"m1": "off"}

    @pytest.mark.parametrize(
        ("reasoning", "match"),
        [
            ({"other": "off"}, "not one of the lane"),
            ({"m1": "max"}, "must be one of"),
            ({"m1": False}, "quote"),
        ],
    )
    def test_rejects_an_invalid_reasoning_map(self, reasoning, match):
        with pytest.raises(ValueError, match=match):
            parse_lanes(_lane(reasoning=reasoning))

    def test_rejects_backup_models_on_a_per_model_lane(self):
        with pytest.raises(ValueError, match="per_model"):
            parse_lanes(
                _lane(
                    dispatch_shape="per_model",
                    backup_models=["m2"],
                    backup_after_attempts=5,
                )
            )

    def test_rejects_a_non_positive_threshold(self):
        with pytest.raises(ValueError, match="backup_after_attempts must be positive"):
            parse_lanes(_lane(backup_models=["m2"], backup_after_attempts=0))

    def test_rejects_duplicate_backup_models(self):
        with pytest.raises(ValueError, match="duplicates"):
            parse_lanes(_lane(backup_models=["m2", "m2"], backup_after_attempts=5))

    def test_backup_models_are_not_counted_in_ingress_write_units(self):
        lane = parse_lanes(
            _lane(models=["m1"], backup_models=["m2", "m3"], backup_after_attempts=5)
        )["a-purpose"]
        assert lane.ingress_write_units_per_job == 4  # 3 + len(models), backups excluded


class TestWriteUnitAccounting:
    def test_a_pooled_lane_charges_one_index_row_per_model(self):
        # Mirrors coordinator.js's _ingressWriteUnitsFor: job row + purpose ledger + scheduler
        # counter + one model-index row per allowed model.
        lane = parse_lanes(_lane(models=["m1", "m2", "m3"]))["a-purpose"]
        assert lane.ingress_write_units_per_job == 6

    def test_a_per_model_lane_charges_one_index_row_regardless_of_model_count(self):
        # A per_model lane fans out one single-route job per model, so any given job indexes
        # exactly one. Charging it as if each job indexed all of them would over-reserve the
        # lane's budget by ~75% at four contestants.
        block = _lane(models=["m1", "m2", "m3"], dispatch_shape="per_model")
        lane = parse_lanes(block)["a-purpose"]
        assert lane.ingress_write_units_per_job == 4

    def test_max_jobs_per_day_floors_rather_than_stranding_a_partial_job(self):
        lane = parse_lanes(_lane(models=["m1"], daily_write_units=99))["a-purpose"]
        assert lane.ingress_write_units_per_job == 4
        assert lane.max_jobs_per_day == 24  # 99 // 4, not 24.75


class TestLaneLookup:
    def test_unregistered_purpose_raises_with_an_actionable_message(self):
        with pytest.raises(UnregisteredLaneError) as excinfo:
            lane_for("topic-tags:summarizer")
        message = str(excinfo.value)
        assert "llm_lanes" in message
        assert "scripts/compile_llm_lanes.py" in message

    def test_a_sub_purpose_does_not_inherit_its_prefix(self):
        # "topic-tags" is the OLD reservation key. It must not resolve just because
        # "topic-tags:tagger" exists -- prefix inheritance is exactly the bug being fixed.
        with pytest.raises(UnregisteredLaneError):
            lane_for("topic-tags")

    @pytest.mark.parametrize("purpose", sorted(NON_DISPATCHING_PURPOSES))
    def test_non_dispatching_purposes_are_refused_explicitly(self, purpose):
        # `topic-tags:rules` makes no LLM call; it makes no LLM call. Asking
        # for a dispatch lane for it is a bug in the caller, and the error says which.
        with pytest.raises(UnregisteredLaneError, match="non-dispatching"):
            lane_for(purpose)

    def test_lane_resolution_takes_no_per_run_site_config(self):
        # The registry is repository-level policy, and deliberately has no per-run override.
        # `scripts/compile_llm_lanes.py` builds the Worker's reservation map from the committed
        # `config/site_config.yml` alone, so a run that resolved its models or budgets from some
        # other config would submit jobs the deployed Worker either rejects outright
        # (`purpose_not_registered`) or charges against budgets that config never described: the
        # override would appear to work in the producer and simply not exist at ingress. A
        # selected `--site-config` still governs site content, never a lane's models or budgets.
        with pytest.raises(TypeError):
            lane_for("topic-tags:tagger", {"llm_lanes": {}})  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            load_lanes({"llm_lanes": {}})  # type: ignore[call-arg]

    def test_lane_lookup_ignores_the_process_working_directory(self, tmp_path, monkeypatch):
        # Several lanes resolve their models at import time to build a recipe hash. A lookup that
        # silently found no config because a tool ran from a subdirectory would change those
        # hashes and re-queue the catalog.
        monkeypatch.chdir(tmp_path)
        # Without this the assertion can be satisfied from a cache entry populated by an earlier
        # test, which would pass whether or not the lookup is actually CWD-independent.
        clear_cache()
        assert lane_for("chapter-agenda").primary_model


class TestRepositoryConfig:
    def test_every_dispatching_purpose_has_a_lane(self):
        assert DISPATCHING_PURPOSES <= set(load_lanes())

    def test_every_lane_is_classified_for_the_producer_pacing_budget(self):
        # A lane in neither set would silently keep the old unbounded pacing -- the 52-minute hang
        # the producer budget exists to prevent. `load_lanes()` enforces this via
        # `validate_lane_classification`, so an unclassified lane fails here, not in production.
        assert set(load_lanes()) <= PRODUCER_PURPOSES | LIVE_PURPOSES

    def test_an_unclassified_registered_lane_is_refused(self):
        with pytest.raises(UnclassifiedLaneError, match="new-lane"):
            validate_lane_classification({"topic-tags:tagger", "new-lane"})

    def test_no_lane_exists_for_a_purpose_nothing_dispatches(self):
        # A stale lane is not harmless: its reservation is subtracted from every other lane's
        # headroom. This is the assertion that would have caught the original bug.
        assert set(load_lanes()) <= DISPATCHING_PURPOSES

    def test_lanes_without_an_enabled_producer_reserve_only_the_live_pool(self):
        # review/58 section 12.11: the owner reserves a small fixed pool (live_reservation_jobs)
        # for live probes such as remedy:p3 even while closed; it does not grow with the row cap.
        lanes = load_lanes()
        site = yaml.safe_load(SITE_CONFIG.read_text(encoding="utf-8"))
        live_pool = site["llm_lane_budget"]["live_reservation_jobs"]
        for purpose in PENDING_DISPATCH_PURPOSES:
            lane = lanes[purpose]
            assert lane.live, purpose
            assert lane.reserved_write_units <= live_pool * lane.ingress_write_units_per_job

    def test_reservations_fit_the_workers_global_ingress_budget(self):
        compiled = json.loads(COMPILED_RESERVATIONS.read_text())
        assert compiled["reserved_total"] <= compiled["global_write_budget"]

    def test_compiled_map_matches_the_yaml(self):
        # The deploy workflow runs `compile_llm_lanes.py --check`; this fails the same drift in the
        # ordinary test suite so it is caught before a deploy job rejects it.
        compiled = json.loads(COMPILED_RESERVATIONS.read_text())
        lanes = load_lanes()
        assert set(compiled["reservations"]) == set(lanes)
        for purpose, lane in lanes.items():
            entry = compiled["reservations"][purpose]
            assert entry["reserved_write_units"] == lane.reserved_write_units
            assert entry["daily_write_units"] == lane.daily_write_units
            assert entry["max_queued_jobs"] == lane.max_queued_jobs
            assert entry["models"] == list(lane.models)
            assert entry["backup_models"] == list(lane.backup_models)

    def test_every_lane_has_positive_max_queued_jobs(self):
        for lane in load_lanes().values():
            assert lane.max_queued_jobs is not None and lane.max_queued_jobs > 0, lane.purpose
            if lane.max_dispatches_per_run is not None:
                assert lane.max_dispatches_per_run <= lane.max_jobs_per_day, lane.purpose

    def test_moments_lane_has_no_per_run_slot_budget(self):
        # review/58 section 12.1: the Worker's admission (daily_write_units, max_queued_jobs,
        # reservations, row gates) is the only budget; no client-side per-pass counter.
        lane = load_lanes()["r6-moments"]
        assert lane.max_dispatches_per_run is None
        site = yaml.safe_load(SITE_CONFIG.read_text())
        assert not {k for k in site["moments"] if "dispatch" in k or "slot" in k}

    def test_chapter_titles_run_cannot_plan_more_than_its_reserved_day(self):
        # 2026-12-02: an unbounded run planned 6,280 title jobs (42 sources, 10,753 candidate
        # episodes) in 37 minutes, and 4,865 refusals became pending deferred records that no
        # later run could drain quickly. The cap is this lane's reserved jobs for a day, so one
        # run can never plan more than the day it exists to fill.
        lane = load_lanes()["chapter-titles"]
        reserved_jobs = lane.reserved_write_units // lane.ingress_write_units_per_job
        assert lane.max_dispatches_per_run == reserved_jobs
        assert lane.max_dispatches_per_run <= lane.max_queued_jobs

    def test_site_config_no_longer_carries_duplicate_model_lists(self):
        # These keys moved into `llm_lanes`. Leaving a copy behind is how the two lists drifted
        # apart in the first place, so their absence is part of the contract.
        site = yaml.safe_load(SITE_CONFIG.read_text())
        assert "llm_models" not in site["tagging"]
        assert "llm_model" not in site["tagging"]
        assert "judges" not in site["moments"]
        assert "prelabeler" not in site["tagging"]
        assert "evaluation" not in site["tagging"]


class TestRecipeAffectingModelPins:
    """These strings are inputs to recipe hashes; changing one re-queues the whole catalog.

    A change here is a deliberate backfill whose story the PR and CHANGELOG must state (AGENTS.md,
    "Pipeline-version bumps state their backfill story"). Failing here is the intended way to find
    that out -- before weeks of catalog rework is queued, not after.
    """

    @pytest.mark.parametrize(
        ("purpose", "expected"),
        [
            ("chapter-agenda", "nvidia/nemotron-3-ultra-550b-a55b:free"),
            ("chapter-locator", "deepseek/deepseek-v4-flash"),
            ("topic-tags:tagger", "gemini/gemini-3.5-flash-lite"),
        ],
    )
    def test_production_route_is_pinned(self, purpose, expected):
        assert lane_for(purpose).primary_model == expected

    def test_constants_resolve_to_their_lane(self):
        from citypods.chapter_locator import PRODUCTION_LOCATOR_MODEL
        from citypods.chapter_titles import (
            AGENDA_BACKUP_AFTER_ATTEMPTS,
            AGENDA_BACKUP_MODELS,
            AGENDA_PRODUCTION_MODEL,
            AGENDA_PRODUCTION_MODELS,
        )

        assert AGENDA_PRODUCTION_MODEL == lane_for("chapter-agenda").primary_model
        assert AGENDA_PRODUCTION_MODELS == lane_for("chapter-agenda").models
        assert AGENDA_PRODUCTION_MODEL == "nvidia/nemotron-3-ultra-550b-a55b:free"
        assert AGENDA_BACKUP_MODELS == lane_for("chapter-agenda").backup_models
        assert AGENDA_BACKUP_AFTER_ATTEMPTS == 12
        assert PRODUCTION_LOCATOR_MODEL == lane_for("chapter-locator").primary_model

    def test_locator_overflow_moved_from_v41_to_minimax(self):
        """review/58 WP8: V4.1 left the locator lane only; the adjudicator keeps it."""
        from citypods.chapter_jobs import LOCATOR_MODELS
        from citypods.chapter_locator import DEEPSEEK_V41_LOCATOR_MODEL, MINIMAX_LOCATOR_MODEL

        locator = lane_for("chapter-locator").models
        assert locator == (
            "deepseek/deepseek-v4-flash",
            "minimaxai/minimax-m3.1-flash",
            "moonshotai/kimi-k3.1-pro",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
        )
        assert LOCATOR_MODELS == locator
        assert MINIMAX_LOCATOR_MODEL in locator
        assert DEEPSEEK_V41_LOCATOR_MODEL not in locator
        assert DEEPSEEK_V41_LOCATOR_MODEL in load_lanes()["judge:adjudicator"].models
        assert load_families()[MINIMAX_LOCATOR_MODEL] == "minimax"


# --- Lane <-> route catalog consistency -----------------------------------------------------------
#
# A lane naming a model with no dispatchable route is silent at every other layer: the lane
# compiles, ingress admits the job (the lane check compares model strings, not routes), and the v2
# coordinator never ranks a model absent from `model_routes_map`, so the job sits `queued` forever.
# Removing a route (by hand or by the provider-catalog reconciler, review/48) must therefore keep
# every lane model resolvable. Driven by `load_lanes()`, so a new lane is covered with no edit here.

_WORKER_CATALOG = (
    Path(__file__).resolve().parents[1] / "workers/llm-dispatch-v2/src/dispatch_limits.json"
)


def _lane_models() -> list[tuple[str, str]]:
    """Lane models from the COMMITTED config, not the process cache.

    Other test modules patch the cached registry (mechanics lanes for the judge), so reading the
    cache here would check whatever they injected rather than what this repository compiles.
    """
    import yaml

    from citypods.compute.llm_lanes import (
        DEFAULT_SITE_CONFIG_PATH,
        parse_site_lanes,
        tuning_path_for,
    )

    raw = yaml.safe_load(DEFAULT_SITE_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    lanes = parse_site_lanes(raw, tuning_path=tuning_path_for(DEFAULT_SITE_CONFIG_PATH))
    return [
        (purpose, model)
        for purpose, lane in sorted(lanes.items())
        for model in (*lane.models, *lane.backup_models)
    ]


def _worker_routes_for(model: str, catalog: dict) -> list[str]:
    aliases = catalog.get("model_aliases") or {}
    seen: set[str] = set()
    while model in aliases and model not in seen:
        seen.add(model)
        model = aliases[model]
    return list((catalog.get("model_routes_map") or {}).get(model) or [])


# There is deliberately no stood-down allowlist here. A paused route (rpd: 0) is a quota of zero,
# not a temporary cooldown: `_claimDispatchLimits` never paces it, and `_reconcileUnroutableJobs`
# runs on the full structural catalog precisely so it does not fail a job that only needs to wait.
# A lane naming such a model therefore strands every job it ever enqueues, silently and forever --
# the same outcome as naming a model with no route at all -- so a lane model must have a live route
# and a lane whose model is stood down must retire it from config instead.


def _lane_model_problem(purpose: str, model: str, catalog: dict) -> str | None:
    """Why one lane model cannot be claimed, or None when it has at least one live route."""
    routes = _worker_routes_for(model, catalog)
    if not routes:
        return f"{purpose}: {model} has no route in the compiled v2 catalog"
    live = [r for r in routes if catalog["routes_by_id"][r].get("rpd") != 0]
    if not live:
        return f"{purpose}: every route for {model} is paused (rpd: 0): {routes}"
    return None


@pytest.mark.parametrize(("purpose", "model"), _lane_models())
def test_every_lane_model_has_a_live_worker_route(purpose, model):
    catalog = json.loads(_WORKER_CATALOG.read_text(encoding="utf-8"))
    assert _lane_model_problem(purpose, model, catalog) is None


def test_a_lane_model_with_every_route_paused_is_a_failure():
    # Guards the guard: without this the check above would pass for a model whose every route has
    # been stood down, which is exactly how jev-1.13 stayed green while stranding remedy:p3 jobs.
    catalog = {
        "model_aliases": {},
        "model_routes_map": {"some/model": ["only-route"]},
        "routes_by_id": {"only-route": {"rpd": 0}},
    }
    problem = _lane_model_problem("remedy:p3", "some/model", catalog)
    assert problem is not None and "paused" in problem


def test_a_lane_model_with_no_route_at_all_is_a_failure():
    catalog = {"model_aliases": {}, "model_routes_map": {}, "routes_by_id": {}}
    problem = _lane_model_problem("remedy:p3", "gone/model", catalog)
    assert problem is not None and "no route" in problem


def test_catalog_backup_candidates_defaults_on_and_excludes_per_model_lanes():
    lanes = load_lanes()
    assert all(
        lane.accepts_catalog_backups == (lane.dispatch_shape == "pooled") for lane in lanes.values()
    )
    base = {**_lane()["a-purpose"], "models": ["a/b"], "max_dispatches_per_run": 1}
    assert (
        parse_lanes({"x": {**base, "catalog_backup_candidates": False}})[
            "x"
        ].accepts_catalog_backups
        is False
    )
    with pytest.raises(ValueError, match="catalog_backup_candidates"):
        parse_lanes({"x": {**base, "catalog_backup_candidates": "yes"}})


def _entry(**overrides):
    return _lane(**overrides)["a-purpose"]


class TestJudgePools:
    def test_eligible_models_and_slots_are_validated(self):
        lanes = parse_lanes(
            {
                "judge:sibling": _entry(
                    models=["g1", "g2", "n1"],
                    eligible_models=["q1"],
                    slots={"google": ["g1", "g2"], "non_google": ["n1", "q1"]},
                    dispatch_shape="per_model",
                )
            }
        )
        lane = lanes["judge:sibling"]
        assert lane.eligible_models == ("q1",)
        assert lane.slot_models == {"google": ("g1", "g2"), "non_google": ("n1", "q1")}
        # Eligible models are not dispatched: they cost nothing at ingress.
        assert lane.ingress_write_units_per_job == 4

    def test_eligible_models_never_repeat_active_ones(self):
        with pytest.raises(ValueError, match="must not repeat active"):
            parse_lanes({"x": _entry(models=["m1"], eligible_models=["m1"])})

    def test_every_model_needs_exactly_one_slot_and_each_slot_an_active_model(self):
        with pytest.raises(ValueError, match="models without a slot"):
            parse_lanes({"x": _entry(models=["m1", "m2"], slots={"a": ["m1"]})})
        with pytest.raises(ValueError, match="is in slots"):
            parse_lanes({"x": _entry(models=["m1"], slots={"a": ["m1"], "b": ["m1"]})})
        with pytest.raises(ValueError, match="has no active model"):
            parse_lanes(
                {"x": _entry(models=["m1"], eligible_models=["q"], slots={"a": ["m1"], "b": ["q"]})}
            )
        with pytest.raises(ValueError, match="neither an active nor an eligible"):
            parse_lanes({"x": _entry(models=["m1"], slots={"a": ["m1", "ghost"]})})

    def test_families_must_cover_every_lane_model(self):
        lanes = parse_lanes({"x": _entry(models=["m1"], eligible_models=["q1"])})
        assert parse_families({"m1": "a", "q1": "b"}, lanes) == {"m1": "a", "q1": "b"}
        with pytest.raises(ValueError, match=r"no family for lane model\(s\): \['q1'\]"):
            parse_families({"m1": "a"}, lanes)

    def test_repository_judge_lanes(self):
        from citypods.judging.families import adjudicator_for, sibling_for

        lanes = load_lanes()
        # review/58 WP9: Gemini Decision 1 replaced JEV (retired from BeatAPI's free tier).
        # review/58 12.9: Perplexity Decider is the second anchor (enabled 2026-11-14).
        assert lanes["judge:anchor"].models == (
            "gemini/gemini-decision-1",
            "perplexity/pplx-decider-v1.3",
        )
        sibling = lanes["judge:sibling"]
        # The anchor is Google, so a non-Google sibling slot must exist for its subjects.
        assert load_families()["gemini/gemini-decision-1"] == "google"
        # review/58 12.6: Gemma left (a Google sibling can never judge beside a Google anchor);
        # Nemotron is the primary sibling; GLM, Qwen and DeepSeek judge what Nemotron produced.
        assert sibling.models == (
            "openrouter/nvidia/nemotron-3.5-super-vl:free",
            "zai/glm-5.3-flash",
            "qwen/qwen3.8-27b",
            "deepseek/deepseek-v4.1-flash",
        )
        assert sibling.slot_models == {
            "primary": ("openrouter/nvidia/nemotron-3.5-super-vl:free",),
            "secondary": (
                "zai/glm-5.3-flash",
                "qwen/qwen3.8-27b",
                "deepseek/deepseek-v4.1-flash",
            ),
        }
        assert set(lanes["judge:adjudicator"].models) == {
            "zai/glm-5.3-flash",
            "deepseek/deepseek-v4.1-flash",
        }
        for purpose in ("judge:anchor", "judge:sibling", "judge:adjudicator"):
            # A judge's identity is part of every judgment: pinned, never a backup fallback.
            assert lanes[purpose].dispatch_shape == "per_model"
            assert lanes[purpose].backup_models == ()
        families = load_families()
        sibling_families = {families[m] for m in sibling.models}
        assert sibling_families == {"nvidia", "zai", "qwen", "deepseek"}  # none Google
        adjudicators = {families[m] for m in lanes["judge:adjudicator"].models}
        assert len(adjudicators) == 2
        # GLM and DeepSeek are siblings and adjudicators, so check independence per entry: every
        # producer family still has an adjudicator apart from itself and from its sibling.
        anchor_family = frozenset({"google"})
        for producer in (
            "gemini/gemini-3.6-flash",
            "zai/glm-5.3-flash",
            "deepseek/deepseek-v4.1-flash",
            "openrouter/nvidia/nemotron-3.5-super-vl:free",
        ):
            second = sibling_for(producer, sibling, families, exclude_families=anchor_family)
            assert adjudicator_for(
                producer,
                second,
                lanes["judge:adjudicator"],
                families,
                exclude_families=anchor_family,
            )


def test_load_families_parses_the_site_config_once_per_path(monkeypatch):
    import yaml

    clear_cache()
    parsed = []
    real = yaml.safe_load

    def counting(stream, *args, **kwargs):
        parsed.append(1)
        return real(stream, *args, **kwargs)

    monkeypatch.setattr(yaml, "safe_load", counting)
    first = load_families()
    after_first = len(parsed)
    for _ in range(50):
        again = load_families()
    assert len(parsed) == after_first  # 50 more calls, no more parsing
    assert again == first
    again["acme/x"] = "mutated"  # callers get their own copy
    assert "acme/x" not in load_families()
    clear_cache()
    load_families()
    assert len(parsed) > after_first


# --- review/58 WP3a: routes stood down because they cannot succeed --------------------------------

_STOOD_DOWN_ROUTES = ("beatapi_jev_1_13_free",)


def _live_routes(catalog: dict, model: str) -> list[str]:
    return [
        r for r in _worker_routes_for(model, catalog) if catalog["routes_by_id"][r].get("rpd") != 0
    ]


def test_stood_down_routes_are_paused_and_not_selectable():
    catalog = json.loads(_WORKER_CATALOG.read_text(encoding="utf-8"))
    for route_id in _STOOD_DOWN_ROUTES:
        assert catalog["routes_by_id"][route_id]["rpd"] == 0, route_id
    # Nothing is made to yield to a route that is off.
    for route in catalog["routes_by_id"].values():
        assert "beatapi_jev_1_13_free" not in (route.get("yields_to") or [])


def test_judge_adjudicator_and_titles_reach_beatapi_glm_with_low_reasoning():
    catalog = json.loads(_WORKER_CATALOG.read_text(encoding="utf-8"))
    for lane_name in ("judge:adjudicator", "chapter-titles"):
        lane = load_lanes()[lane_name]
        assert dict(lane.reasoning).get("zai/glm-5.3-flash") == "low"
        for model in lane.models:
            live = _live_routes(catalog, model)
            assert live, f"{lane_name}: no live route for {model}"
    # The NVIDIA leg is reachable only because its route declares model_key; BeatAPI GLM routes
    # were un-paused alongside `reasoning_controls.low` so Worker dispatches stay below ~125 s.
    assert _live_routes(catalog, "zai/glm-5.3-flash") == [
        "orcarouter_zai_glm_5_3_flash_free",
        "beatapi_secondary_glm_5_3_flash_free",
        "beatapi_glm_5_3_flash_free",
        "nvidia_z_ai_glm_5_3_flash",
    ]
    for route_id in ("beatapi_secondary_glm_5_3_flash_free", "beatapi_glm_5_3_flash_free"):
        assert catalog["routes_by_id"][route_id]["reasoning_controls"]["low"] == {
            "reasoning_effort": "low"
        }


def test_every_compiled_route_is_reachable_from_a_logical_model():
    """A route that is in routes_by_id but on no model's route list can never be claimed.

    2026-11-30: `nvidia_z_ai_glm_5_3_flash` declared the provider spelling as its model and no
    `model_key`, so it compiled under `z-ai/glm-5.3-flash` while every lane names
    `zai/glm-5.3-flash`. The route was present, free and healthy, and unreachable for weeks.
    """
    catalog = json.loads(_WORKER_CATALOG.read_text(encoding="utf-8"))
    mapped = {
        route_id for route_ids in catalog["model_routes_map"].values() for route_id in route_ids
    }
    assert sorted(set(catalog["routes_by_id"]) - mapped) == []
