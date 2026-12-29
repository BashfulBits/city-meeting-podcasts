"""R6 grounded meeting-moment extraction and admission helpers.

The model is allowed to propose text and a quality score, but it is never trusted for timing.
Every public quote is derived from an exact transcript match and carries a durable calibration
identity.  Video rendering is intentionally separate from this module so a media failure cannot
erase a text admission.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from citypods.compute.structured import (
    drop_unknown_item_keys,
    parse_structured_json,
    register_response_model,
    response_model,
)

# Opt-in fit-smallest packing (item 1): when ``CITYPODS_MOMENTS_FIT_SMALLEST=1``, the producer
# sizes each packet to the smallest main-route tested limit that fits it instead of the static
# 45k threshold. Backups stay fallback-only and are never packing targets. Default off so
# existing recipes and rollout behavior are unchanged until the maintainer enables it.
MOMENTS_FIT_SMALLEST_ENV = "CITYPODS_MOMENTS_FIT_SMALLEST"

MOMENTS_CONTRACT = "moment-extraction"
# 2 (2026-09-24): pull-quote criteria in the prompt (MOMENTS_SYSTEM_PROMPT); a new version starts a
# new human-score calibration cell (review/36) and re-runs extraction through the recipe hash.
MOMENTS_PROMPT_VERSION = "2"
MOMENTS_PIPELINE_VERSION = "3"
# Hard validation limit for one per-chapter summary point; the model-facing schema stays at 400.
SUMMARY_POINT_MAX_CHARS = 1200
# A backstop against a runaway reply, not a target: a meeting can have many recorded outcomes.
MOMENTS_DECISIONS_MAX = 500
# The summary length the model is shown (schema); validation allows up to 3,000 (GH#3272).
EPISODE_SUMMARY_ASK_CHARS = 1200
EPISODE_SUMMARY_MAX_CHARS = 3000
# Council feeds run on full-meeting transcripts, which can exceed the Gemini free tier's real
# per-request ceiling well before its 1M-token context window (confirmed live -- see
# `hard_input_ceiling` in config/provider_limits.yml). `deepseek/deepseek-v4-flash` (OrcaRouter,
# 1M context) provides overflow so an
# oversized council job has somewhere to go instead of a guaranteed 429. Order matters for
# tie-breaking when multiple routes are eligible.
#
# The historical primary model tuple is part of the recipe hash. Retired Kimi remains in the
# large-packet recipe identity but not dispatch policy, preserving existing results. 2026-09-24:
# gemini-3.8/3.7-flash
# added for capacity (independent 20/day pools, AA 40.9/39.1), and the retired
# `deepseek/deepseek-v4-pro` alias (which pointed at NVIDIA's v4.1) replaced by OrcaRouter's v4:
# NVIDIA's v4.1 returns empty content to any `response_format` (verified live 2026-09-24). GLM 5.3
# Flash (OrcaRouter, AA 41.8, 800/day, 1M context) added the same day for capacity.
# Sizing threshold based on empirical token length (chars / 4):
MOMENT_SIZE_THRESHOLD_TOKENS = 45_000

# 1. Short / Medium Packets (<= 45,000 input tokens)
# Shortest models that fit:
MOMENT_SHORT_PRIMARY_MODELS = ("gemini/gemini-3.5-flash-lite",)
# Backup models: remaining high-capacity routes
MOMENT_SHORT_BACKUP_MODELS = (
    "zai/glm-5.3-flash",
    "deepseek/deepseek-v4.1-flash",
    "gemini/gemini-3.8-flash",
    "gemini/gemini-3.7-flash",
    "gemini/gemini-3.6-flash",
    "gemini/gemini-3.5-flash",
)

# 2. Large Packets (> 45,000 input tokens)
# High-capacity models with low external contention:
MOMENT_LARGE_PRIMARY_MODELS = (
    "zai/glm-5.3-flash",
    "deepseek/deepseek-v4.1-flash",
)
# Historical recipe identity for large packets. deepseek/deepseek-v4-flash is retired and
# aliases to deepseek/deepseek-v4.1-flash; keep the old name in the recipe so stored results
# stay reusable.
MOMENT_LARGE_RECIPE_MODELS = (
    "zai/glm-5.3-flash",
    "deepseek/deepseek-v4-flash",
)
# Backup models: remaining high-context models
MOMENT_LARGE_BACKUP_MODELS = (
    "gemini/gemini-3.5-flash-lite",
    "gemini/gemini-3.8-flash",
    "gemini/gemini-3.7-flash",
    "gemini/gemini-3.6-flash",
    "gemini/gemini-3.5-flash",
)


def select_moment_models(
    input_tokens: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (allowed_models, backup_models) based on packet input token size.

    Default is the legacy static 45k threshold. With ``CITYPODS_MOMENTS_FIT_SMALLEST=1`` each
    packet instead uses the smallest main-route tested limit that fits it, so short meetings
    keep small packets and only large packets spend large-route capacity. Backups stay
    fallback-only in both modes and are never packing targets.
    """
    if _moments_fit_smallest_enabled():
        return select_moment_models_fit_smallest(input_tokens)
    if input_tokens <= MOMENT_SIZE_THRESHOLD_TOKENS:
        return MOMENT_SHORT_PRIMARY_MODELS, MOMENT_SHORT_BACKUP_MODELS
    return MOMENT_LARGE_PRIMARY_MODELS, MOMENT_LARGE_BACKUP_MODELS


def _moments_fit_smallest_enabled() -> bool:
    """Whether the opt-in fit-smallest main-route selection is enabled."""
    import os

    return os.environ.get(MOMENTS_FIT_SMALLEST_ENV, "").strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }


def moment_main_models() -> tuple[str, ...]:
    """The lane's main models: packing targets. Backups are never packing targets."""
    try:
        from citypods.compute.llm_lanes import lane_for

        return tuple(lane_for("r6-moments").models)
    except Exception:  # noqa: BLE001 -- tests and offline callers use the constants
        return MOMENT_LARGE_PRIMARY_MODELS


def moment_backup_models() -> tuple[str, ...]:
    """The lane's fallback-only models. Never used as packing targets."""
    try:
        from citypods.compute.llm_lanes import lane_for

        return tuple(lane_for("r6-moments").backup_models)
    except Exception:  # noqa: BLE001 -- tests and offline callers use the constants
        return MOMENT_LARGE_BACKUP_MODELS


def _moment_model_static_cap(model: str, output_budget: int) -> int | None:
    """Largest raw input estimate that statically fits ``model`` with ``output_budget``.

    Max over the model's routes of the tested-limit-aware static cap (context room, output
    limit, hard-input/Gemini per-minute ceilings over the measured input-token ratio). ``None``
    when no route can take the output budget. Mirrors ``_static_input_cap`` without importing
    the dispatch backend (no import cycle).
    """
    import math

    from citypods.compute.llm_policy import ROUTE_CANDIDATES, canonical_model

    best: int | None = None
    for route in ROUTE_CANDIDATES.get(canonical_model(model), ()):
        if output_budget > route.output_context_limit:
            continue
        room = route.input_context_limit - output_budget
        if room <= 0:
            continue
        ratio = float(getattr(route, "input_token_ratio", 1.0) or 1.0)
        if not math.isfinite(ratio) or ratio <= 0:
            ratio = 1.0
        caps = [math.floor(room / ratio)]
        if route.hard_input_ceiling:
            caps.append(math.floor(route.hard_input_ceiling / ratio))
        # Uncounted jobs cannot spend burst credit above tpm, and the full reservation must
        # still fit in the route's reviewed burst capacity.
        tpm = getattr(getattr(route, "quota", None), "tpm", None)
        if tpm:
            caps.append(math.floor(tpm / ratio))
            burst = getattr(route, "burst_tokens", None) or tpm
            room = burst - output_budget
            if room <= 0:
                continue
            caps.append(math.floor(room / ratio))
        cap = min(caps)
        best = cap if best is None else max(best, cap)
    return best


def select_moment_models_fit_smallest(
    input_tokens: int,
    output_budget: int | None = None,
    main_models: tuple[str, ...] | None = None,
    backup_models: tuple[str, ...] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Fit-smallest selection over main routes only.

    Mains are ordered by their tested static caps (smallest first); the allowed pool is every
    fitting main, smallest first, so the Worker can use all available fitting routes while the
    packet targets the smallest fit. When nothing fits, all mains are returned (largest last)
    and the Worker refusal flows into the hierarchical-split path. Backups are returned
    unchanged as fallback-only and are never packing targets.
    """
    if output_budget is None:
        output_budget = MOMENTS_OUTPUT_TOKEN_BUDGET
    mains = tuple(main_models) if main_models is not None else moment_main_models()
    backups = tuple(backup_models) if backup_models is not None else moment_backup_models()
    ranked: list[tuple[int, str]] = []
    for model in mains:
        cap = _moment_model_static_cap(model, output_budget)
        if cap is not None:
            ranked.append((cap, model))
    ranked.sort(key=lambda item: (item[0], item[1]))
    fitting = tuple(model for cap, model in ranked if input_tokens <= cap)
    if fitting:
        return fitting, backups
    if ranked:
        return tuple(model for _, model in ranked), backups
    return mains, backups


def split_moments_request(
    chapter_rows: list[dict[str, Any]],
) -> list[list[dict[str, Any]]] | None:
    """Hierarchically split one oversize moments packet into two smaller halves.

    Several chapters split at the chapter boundary nearest the middle of their title text
    (titles scale with the agenda evidence the packet carries). A single chapter cannot be
    split further here and returns ``None``: the transcript-half split lives with the full
    message builder, not this chapter-row helper.
    """
    if len(chapter_rows) < 2:
        return None
    sizes = [len(str(row.get("title") or "")) + 1 for row in chapter_rows]
    total = sum(sizes)
    running, cut, best = 0, 1, None
    for index, size in enumerate(sizes[:-1], start=1):
        running += size
        distance = abs(running * 2 - total)
        if best is None or distance < best:
            best, cut = distance, index
    return [chapter_rows[:cut], chapter_rows[cut:]]


def counted_moment_inputs(
    messages: list[dict[str, Any]],
    models: tuple[str, ...] | list[str],
    *,
    structured_output: Mapping[str, Any] | None = None,
    tools: Any = None,
) -> dict[str, int]:
    """Tokenizer-first input sizes per model, falling back to chars/4 downstream.

    Uses each model tokenizer when configured (``token_count.counts_by_model``); models that
    cannot be counted are left out and the caller falls back to the raw estimate times the
    route ratio. ``structured_output``/``tools`` count the complete dispatch payload.
    Never raises: counting is advisory and the Worker still applies its own
    calibrated ratio.
    """
    try:
        from citypods.compute.token_count import counts_by_model

        return counts_by_model(
            list(models), messages, structured_output, tools, include_offset=True
        )
    except Exception:  # noqa: BLE001 -- counting must never block a producer
        return {}


def moment_contract_payload() -> dict[str, Any]:
    """The ``structured_output`` payload sent with a moments extraction request."""
    contract = ensure_moment_contract()
    return {"name": contract.__name__, "schema": contract.model_json_schema()}


def _moment_model_counted_cap(model: str, output_budget: int) -> int | None:
    """Largest tokenizer-counted input that fits ``model`` with ``output_budget``.

    Same ceilings as :func:`_moment_model_static_cap` but in provider tokens, with no
    estimate ratio: a counted model input compares directly against route ceilings (the
    tokenizer-first rule ``structural_recovery_context`` applies at admission). ``None``
    when no route can take the output budget.
    """
    from citypods.compute.llm_policy import ROUTE_CANDIDATES, canonical_model

    best: int | None = None
    for route in ROUTE_CANDIDATES.get(canonical_model(model), ()):
        if output_budget > route.output_context_limit:
            continue
        room = route.input_context_limit - output_budget
        if room <= 0:
            continue
        caps = [room]
        if route.hard_input_ceiling:
            caps.append(route.hard_input_ceiling)
        tpm = getattr(getattr(route, "quota", None), "tpm", None)
        if tpm:
            burst = getattr(route, "burst_tokens", None) or tpm
            burst_room = burst - output_budget
            if burst_room <= 0:
                continue
            caps.append(burst_room)
        cap = min(caps)
        best = cap if best is None else max(best, cap)
    return best


def moment_packet_counted_fits(
    messages: list[dict[str, Any]],
    models: tuple[str, ...] | list[str],
    output_budget: int | None = None,
) -> bool:
    """Whether an estimate-oversize packet actually fits a main route by tokenizer count.

    The fit-smallest oversize hold compares the chars/4 estimate against ratio-derived
    static caps; dense transcripts overstate by ~20%, which would hold packets the
    tokenizer-first backend admits (verified live against the lane's own tokenizers).
    A counted fit on any main model -- messages plus the extraction contract, mirroring
    the dispatch payload -- reprieves the packet to normal admission; the Worker still
    refuses what truly does not fit. ``False`` when nothing is countable, leaving the
    hold in place.
    """
    if output_budget is None:
        output_budget = MOMENTS_OUTPUT_TOKEN_BUDGET
    counted = counted_moment_inputs(
        messages,
        tuple(models),
        structured_output=moment_contract_payload(),
    )
    for name, value in counted.items():
        cap = _moment_model_counted_cap(name, output_budget)
        if cap is not None and value <= cap:
            return True
    return False


@dataclass(frozen=True)
class MomentPackingTier:
    """One usable live Worker route ceiling for moments, on the Worker's admission basis.

    ``limit`` is in ``chars/4`` estimate units when ``counted`` is false (the Worker's raw
    admission basis), or in the model's tokenizer tokens when ``counted`` is true. Routes
    whose output limit cannot take the moments output budget are already filtered out.
    """

    model: str
    route_id: str
    limit: int
    counted: bool = False
    raw_cap: int | None = None
    output_limit: int | None = None
    daily_requests: float = 0.0


@dataclass(frozen=True)
class MomentPackingPreflight:
    """Live Worker preflight for moments: usable route tiers and the active basis."""

    tiers: tuple[MomentPackingTier, ...] = ()
    counted_admission: bool = False


def _route_catalog_limits(route_id: str) -> tuple[int | None, int | None]:
    """Catalog ``(input_context_limit, output_context_limit)`` for a route id, if known."""
    try:
        from citypods.compute.llm_policy import ROUTE_CANDIDATES
    except Exception:  # noqa: BLE001 -- catalog metadata is only a fallback
        return None, None
    for routes in ROUTE_CANDIDATES.values():
        for route in routes:
            if str(getattr(route, "route_id", "") or "") == route_id:
                return (
                    int(getattr(route, "input_context_limit", 0) or 0) or None,
                    int(getattr(route, "output_context_limit", 0) or 0) or None,
                )
    return None, None


def moments_pack_preflight(
    backend: Any,
    models: tuple[str, ...] | list[str],
    *,
    output_budget: int | None = None,
) -> MomentPackingPreflight:
    """Read live Worker route ceilings on the Worker's actual admission basis.

    Only routes of the lane's main models are used. A route is kept only when its output
    limit can take ``output_budget``. On the raw (uncounted) basis the ceiling is the Worker's
    ``input_estimate_limit`` (raw chars/4, including the prompt cap and packing ratio), further
    limited by ``raw_estimate_cap`` and the context room left after the output budget. On the
    counted basis the ceiling is ``token_limit`` (bounded by ``token_cap`` if stated) with the
    same context room check. Empty when the Worker cannot be read; the caller then keeps its
    static fallback.
    """
    if output_budget is None:
        output_budget = MOMENTS_OUTPUT_TOKEN_BUDGET
    mains = tuple(dict.fromkeys(models))
    if not hasattr(backend, "dispatch_v2_pack_ceiling"):
        return MomentPackingPreflight()
    try:
        from citypods.compute.llm import dispatch_v2_pack_preflight
    except Exception:  # noqa: BLE001 -- preflight is advisory
        return MomentPackingPreflight()
    try:
        rows, counted_admission = dispatch_v2_pack_preflight(
            mains,
            MOMENTS_CONTRACT,
            backend=backend,
            output_budget=output_budget,
        )
    except Exception:  # noqa: BLE001 -- preflight is advisory
        return MomentPackingPreflight()
    if not rows:
        return MomentPackingPreflight()
    from citypods.compute.token_count import is_countable

    tiers: list[MomentPackingTier] = []
    seen: set[str] = set()
    for row in rows:
        model = str(row.get("model") or "")
        route_id = str(row.get("route_id") or "")
        if model not in mains or not route_id or route_id in seen:
            continue
        catalog_input, catalog_output = _route_catalog_limits(route_id)
        output_limit_raw = row.get("output_context_limit")
        output_limit = (
            int(output_limit_raw)
            if isinstance(output_limit_raw, (int, float))
            and not isinstance(output_limit_raw, bool)
            and output_limit_raw > 0
            else catalog_output
        )
        if output_limit is not None and output_budget > output_limit:
            continue
        input_limit_raw = row.get("input_context_limit")
        input_context = (
            int(input_limit_raw)
            if isinstance(input_limit_raw, (int, float))
            and not isinstance(input_limit_raw, bool)
            and input_limit_raw > 0
            else catalog_input
        )
        if input_context is not None and output_budget >= input_context:
            continue
        daily = row.get("daily_requests")
        daily_requests = float(daily) if isinstance(daily, (int, float)) else 0.0
        token_limit_raw = row.get("token_limit")
        token_limit = (
            int(token_limit_raw)
            if isinstance(token_limit_raw, (int, float))
            and not isinstance(token_limit_raw, bool)
            and token_limit_raw > 1
            else None
        )
        if token_limit is not None and counted_admission and is_countable(model):
            token_cap = row.get("token_cap")
            if (
                isinstance(token_cap, (int, float))
                and not isinstance(token_cap, bool)
                and token_cap > 0
            ):
                token_limit = min(token_limit, int(token_cap))
            if input_context is not None:
                token_limit = min(token_limit, input_context - output_budget)
            if token_limit <= 1:
                continue
            seen.add(route_id)
            tiers.append(
                MomentPackingTier(
                    model=model,
                    route_id=route_id,
                    limit=token_limit,
                    counted=True,
                    raw_cap=None,
                    output_limit=output_limit,
                    daily_requests=daily_requests,
                )
            )
            continue
        estimate_limit = row.get("input_estimate_limit")
        if (
            isinstance(estimate_limit, bool)
            or not isinstance(estimate_limit, (int, float))
            or estimate_limit <= 1
        ):
            continue
        limit = int(estimate_limit)
        raw_cap_raw = row.get("raw_estimate_cap")
        raw_cap = (
            int(raw_cap_raw)
            if isinstance(raw_cap_raw, (int, float))
            and not isinstance(raw_cap_raw, bool)
            and raw_cap_raw > 0
            else None
        )
        if raw_cap is not None:
            limit = min(limit, raw_cap)
        ratio_raw = row.get("pack_ratio")
        ratio = (
            float(ratio_raw)
            if isinstance(ratio_raw, (int, float))
            and not isinstance(ratio_raw, bool)
            and ratio_raw > 0
            else 1.0
        )
        if input_context is not None:
            room = math.floor((input_context - output_budget) / ratio)
            limit = min(limit, room)
        if limit <= 1:
            continue
        seen.add(route_id)
        tiers.append(
            MomentPackingTier(
                model=model,
                route_id=route_id,
                limit=limit,
                counted=False,
                raw_cap=raw_cap,
                output_limit=output_limit,
                daily_requests=daily_requests,
            )
        )
    return MomentPackingPreflight(tiers=tuple(tiers), counted_admission=counted_admission)


def moment_packet_fits_any_tier(
    messages: list[dict[str, Any]],
    input_tokens: int,
    tiers: Sequence[MomentPackingTier],
    *,
    counted_admission: bool = False,
) -> bool:
    """Whether an unsplit packet fits any usable primary route on the Worker's basis."""
    if not tiers:
        return False
    counted_models = tuple(dict.fromkeys(tier.model for tier in tiers if tier.counted))
    counted = (
        counted_moment_inputs(messages, counted_models, structured_output=moment_contract_payload())
        if counted_models
        else {}
    )
    for tier in tiers:
        if tier.counted:
            value = counted.get(tier.model)
            if value is not None and value <= tier.limit:
                return True
            continue
        if tier.raw_cap is not None and input_tokens > tier.raw_cap:
            continue
        if input_tokens <= tier.limit:
            return True
    return False


def moments_pack_tiers(backend: Any, models: tuple[str, ...] | list[str]) -> tuple[Any, ...]:
    """Live usable Worker route tiers for moments (see :func:`moments_pack_preflight`)."""
    return moments_pack_preflight(backend, models).tiers


def moment_recipe_models(input_tokens: int) -> tuple[str, ...]:
    """Recipe identity for a moments packet: input-derived, never catalog-derived.

    The static size-threshold selection doubles as the recipe even when fit-smallest
    dispatch is enabled, keeping the historical large-packet identity when a retired
    route is removed. Fitted mains are cap-derived, so baking them into the recipe
    would let a catalog cap decrease strand a completed result behind the oversize
    hold under a new hash. Dispatch policy still comes from ``select_moment_models``.
    """
    if input_tokens <= MOMENT_SIZE_THRESHOLD_TOKENS:
        return MOMENT_SHORT_PRIMARY_MODELS
    return (*MOMENT_LARGE_RECIPE_MODELS, "moonshotai/kimi-k3")


# Backward-compatible aliases
COUNCIL_MOMENT_MODELS = MOMENT_LARGE_RECIPE_MODELS
DEFAULT_MOMENT_MODELS = MOMENT_SHORT_PRIMARY_MODELS
# Derived from the project's goals (VISION: legible, shareable civic process; quote-driven, never
# editorialized; "national highlights" of strong public comment, officials doing the work well, and
# transparently quoted opposition). Pull quotes become captioned 9:16 share clips, so each must
# stand alone.
PULL_QUOTE_CRITERIA = (
    "Pull quotes are short exact transcript excerpts that help a resident who missed the meeting "
    "understand what was at stake and how people argued it. They are published as captioned, "
    "shareable clips, so each must work on its own. A strong pull quote: (1) stands alone -- a "
    "listener with no other context understands the point, without 'this item', 'as I said', or "
    "'the gentleman before me'; (2) says something substantive about a public decision: a "
    "position, reason, consequence, cost, number, or commitment. Any civic topic qualifies; give "
    "particular attention to land use, housing, zoning, parking, streets and transportation, "
    "budgets, taxes, debt, and infrastructure maintenance; (3) is clear and memorable -- "
    "plain-spoken, vivid, or heartfelt lines are welcome when the feeling conveys real stakes, not "
    "when it is only heat; (4) reflects the range of voices -- public commenters, elected "
    "officials, and staff; when people disagreed on an item, include each side's strongest "
    "statement, including opposition to housing or development, quoted without framing; (5) is "
    "one to three sentences of contiguous speech. Do not choose: procedure (motions, seconds, roll "
    "calls, 'all in favor', item numbers -- outcomes belong in decisions); greetings, thanks, "
    "pleasantries, jokes without substance, crosstalk, or garbled transcription; lines chosen to "
    "mock, embarrass, or provoke, or that are only insults; a member of the public's personal "
    "details (home address, phone, health, family); anything whose meaning depends on your "
    "explanation. Prefer a few strong quotes over many weak ones, and return none when the meeting "
    "has none. Set quality_score by how well a quote meets these criteria. In why, write one "
    "neutral sentence on what the quote shows, and never name a member of the public (say "
    "'a resident', 'a commenter', 'a business owner')."
)
MOMENTS_SYSTEM_PROMPT = (
    "You extract civic meeting moments. Quote only exact contiguous wording from the transcript. "
    "Do not invent votes, decisions, names, times, or outcomes. Summary points: one neutral "
    "description per supplied chapter, routine chapters included. Decisions: recorded outcomes, "
    "each with the exact quote that states it. " + PULL_QUOTE_CRITERIA
)

MOMENTS_MIN_SECONDS = 8.0
MOMENTS_MAX_SECONDS = 90.0
# The SCHEDULING RESERVATION for one moments extraction, not a cap on the answer: the job is sent
# with ``max_tokens_mode: "route_max"``, so the route's own output limit (bounded by
# MAX_ROUTE_OUTPUT_TOKENS) reaches the provider. A fixed cap only truncates -- at 4,096 GLM 5.3
# Flash spent every token reasoning and returned EMPTY content (finish_reason "length", AI Gateway
# 2026-09-25) -- so the cap is the route's.
#
# The reservation, though, is what TPM admission is charged for, and it can never exceed this
# number (``outputReserveFor`` takes min(this, the route's calibrated output forecast)). At 16,384
# it was below real use: 12 of 19 calls on OrcaRouter's GLM 5.3 Flash wrote more than their
# reservation (p90 35,313) and 8 of 16 on its DeepSeek V4 Flash (p90 25,016), so every one of
# those calls under-counted the token bucket by up to 2x (llm-budget-monitor #1870, 2026-10-22).
# 36,864 covers the higher p90 with room for the p95 x 1.25 forecast. Routes whose own output
# limit is smaller (the two 16,384-output BeatAPI DeepSeek routes) are statically ineligible for a
# moments job rather than silently truncating one; every model in the lane keeps a capable route.
# Not in the recipe hash (nothing re-extracts), and route_max means the provider still receives
# the route's limit, not this number.
MOMENTS_OUTPUT_TOKEN_BUDGET = 36_864
MOMENTS_PADDING_SECONDS = 1.5
MOMENTS_FRAMING_PROFILE = "social-vertical-opencv-mouth-motion-v1"


# A score above 1 means the model picked its own scale; the prompt names none.
_QUALITY_SCALES = (5.0, 10.0, 100.0)


def _score(row: Any) -> float | None:
    """A quote row's score as the contract would read it, numeric strings included."""
    value = row.get("quality_score") if isinstance(row, Mapping) else None
    if type(value) not in (int, float, str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


# A longer "quote" is a passage, not a quote: it cannot be clipped or shown.
MOMENT_QUOTE_MAX_CHARS = 500


def _repair_moment_reply(data: Any) -> Any:
    """Repair three slips that otherwise discard a whole moments reply.

    Gemini Flash Lite scored pull quotes on a scale of its own and left ``chapter_id`` empty
    (37 of 60 failed moments markers, 2026-12-27). Scores are divided by one scale for the whole
    reply, so their order is kept. A summary point with no chapter describes nothing and is dropped;
    the chapter-coverage check still rejects a reply that misses a supplied chapter. A pull quote or
    decision whose quote is over ``MOMENT_QUOTE_MAX_CHARS`` is dropped alone.
    """
    if not isinstance(data, Mapping):
        return data
    repaired = dict(data)
    points = repaired.get("summary_points")
    if isinstance(points, list):
        repaired["summary_points"] = [
            row
            for row in points
            if not (isinstance(row, Mapping) and row.get("chapter_id") in ("", None))
        ]
    quotes = repaired.get("pull_quotes")
    if isinstance(quotes, list):
        top = max((score for row in quotes if (score := _score(row)) is not None), default=0)
        scale = next((s for s in _QUALITY_SCALES if 1 < top <= s), None)
        if scale is not None:
            repaired["pull_quotes"] = [
                {**row, "quality_score": score / scale}
                if (score := _score(row)) is not None
                else row
                for row in quotes
            ]
    # After scaling, so a dropped quote still says which scale the model used.
    for field in ("pull_quotes", "decisions"):
        rows = repaired.get(field)
        if isinstance(rows, list):
            repaired[field] = [
                row
                for row in rows
                if not (
                    isinstance(row, Mapping)
                    and isinstance(row.get("quote"), str)
                    and len(row["quote"]) > MOMENT_QUOTE_MAX_CHARS
                )
            ]
    return repaired


def ensure_moment_contract():
    """Register the R6 structured response contract lazily and idempotently."""
    cached = getattr(ensure_moment_contract, "model", None)
    if cached is not None:
        return cached

    try:
        model = response_model(MOMENTS_CONTRACT)
        ensure_moment_contract.model = model
        return model
    except ValueError:
        pass

    from typing import Literal

    from pydantic import BaseModel, ConfigDict, Field, model_validator

    class SummaryPoint(BaseModel):
        model_config = ConfigDict(extra="forbid")
        chapter_id: str = Field(min_length=1, max_length=160)
        # GH#3272: the hard limit is 1,200; the schema the model is shown (and every request
        # payload, digest and token count) still says 400, so a point over 400 is tolerated, not
        # requested. A reply over 1,200 fails validation and the call is retried.
        text: str = Field(
            min_length=1, max_length=SUMMARY_POINT_MAX_CHARS, json_schema_extra={"maxLength": 400}
        )
        confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    class PullQuote(BaseModel):
        model_config = ConfigDict(extra="forbid")
        quote: str = Field(min_length=3, max_length=MOMENT_QUOTE_MAX_CHARS)
        chapter_id: str | None = Field(default=None, max_length=160)
        quality_score: float = Field(default=0.0, ge=0.0, le=1.0)
        confidence: float = Field(default=0.0, ge=0.0, le=1.0)
        why: str = Field(default="", max_length=400)

    class Decision(BaseModel):
        model_config = ConfigDict(extra="forbid")
        # A decision is kept when its quote is in the transcript, chapter or not. The schema the
        # model is shown still asks for one.
        chapter_id: str = Field(max_length=160, json_schema_extra={"minLength": 1})
        decision_type: Literal["approved", "denied", "deferred", "tabled", "no_decision", "unclear"]
        quote: str = Field(min_length=3, max_length=MOMENT_QUOTE_MAX_CHARS)
        confidence: float = Field(default=0.0, ge=0.0, le=1.0)
        explanation: str = Field(default="", max_length=400)

    class Response(BaseModel):
        model_config = ConfigDict(extra="forbid")
        # The extraction prompt never mentions this field, so the schema carries the instruction
        # (a description is shown wherever the schema is) instead of a prompt-version change.
        episode_summary: str = Field(
            default="",
            max_length=EPISODE_SUMMARY_MAX_CHARS,
            description=(
                "One neutral paragraph on what the meeting did and decided. State only what was "
                "said; do not name members of the public."
            ),
            json_schema_extra={"maxLength": EPISODE_SUMMARY_ASK_CHARS},
        )
        summary_points: list[SummaryPoint] = Field(default_factory=list)
        pull_quotes: list[PullQuote] = Field(default_factory=list, max_length=10)
        decisions: list[Decision] = Field(default_factory=list, max_length=MOMENTS_DECISIONS_MAX)

        @model_validator(mode="before")
        @classmethod
        def repair(cls, data: Any) -> Any:
            data = drop_unknown_item_keys(
                data,
                {
                    "summary_points": SummaryPoint,
                    "pull_quotes": PullQuote,
                    "decisions": Decision,
                },
            )
            return _repair_moment_reply(data)

    model = register_response_model(MOMENTS_CONTRACT, Response)
    ensure_moment_contract.model = model
    return model


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def transcript_region(
    quote: str, segments: Iterable[Mapping[str, Any]]
) -> tuple[float, float] | None:
    """Find the exact timed transcript region containing ``quote``."""
    target = _norm(quote)
    if not target:
        return None
    pieces: list[str] = []
    owners: list[int] = []
    rows = list(segments)
    for index, row in enumerate(rows):
        text = _norm(str(row.get("text") or ""))
        if not text:
            continue
        if pieces:
            pieces.append(" ")
            owners.append(index)
        pieces.append(text)
        owners.extend([index] * len(text))
    joined = "".join(pieces)
    start_index = joined.find(target)
    if start_index < 0 or not owners:
        return None
    end_index = min(start_index + len(target) - 1, len(owners) - 1)
    start_row = rows[owners[start_index]]
    end_row = rows[owners[end_index]]
    start = start_row.get("start")
    end = end_row.get("end", end_row.get("start"))
    if not isinstance(start, int | float) or not isinstance(end, int | float):
        return None
    if float(end) <= float(start):
        return None
    return float(start), float(end)


_WORD_TOKEN_RE = re.compile(r"[^\w]+")


def _token(value: str) -> str:
    return _WORD_TOKEN_RE.sub("", str(value or "").casefold())


def parse_words_sidecar(data: bytes | None) -> list[dict[str, Any]]:
    """Served-time words from an ASR/provider-align ``.words.json`` sidecar (empty when absent)."""
    if not data:
        return []
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    words: list[dict[str, Any]] = []
    # A malformed container is skipped, never raised: the stage parses this before its per-episode
    # error handling, so one bad sidecar must not stop later episodes.
    segments = payload.get("segments", []) if isinstance(payload, dict) else []
    for segment in segments if isinstance(segments, list) else []:
        segment_words = segment.get("words", []) if isinstance(segment, dict) else []
        for word in segment_words if isinstance(segment_words, list) else []:
            if not isinstance(word, dict):
                continue
            text = str(word.get("w") or "").strip()
            start, end = word.get("s"), word.get("e")
            if text and isinstance(start, int | float) and isinstance(end, int | float):
                words.append({"text": text, "start": float(start), "end": float(end)})
    return words


def word_region(
    quote: str, words: list[Mapping[str, Any]], *, near: tuple[float, float] | None = None
) -> tuple[float, float] | None:
    """Exact spoken span of ``quote`` from word timing: first word's start, last word's end.

    Words are compared as punctuation-free tokens. With ``near`` (the cue-level match), only an
    occurrence inside it counts -- even a single match elsewhere is rejected, so a sidecar that
    disagrees with the cues falls back to the cue span instead of relocating the quote. An
    unresolvable repeat also returns None rather than guessing.
    """
    target = [token for token in (_token(part) for part in str(quote).split()) if token]
    tokens = [_token(word.get("text")) for word in words]
    if not target or len(target) > len(tokens):
        return None
    hits = [
        index
        for index in range(len(tokens) - len(target) + 1)
        if tokens[index : index + len(target)] == target
    ]
    if near is not None:
        hits = [i for i in hits if near[0] - 1.0 <= float(words[i]["start"]) <= near[1] + 1.0]
    if len(hits) != 1:
        return None
    first, last = words[hits[0]], words[hits[0] + len(target) - 1]
    start, end = float(first["start"]), float(last["end"])
    return (start, end) if end > start else None


def quote_timing(
    quote: str,
    segments: list[Mapping[str, Any]],
    words: list[Mapping[str, Any]] | None = None,
) -> tuple[float, float, str] | None:
    """``(start, end, source)`` of a quote: word-exact when the words sidecar resolves it."""
    cue = transcript_region(quote, segments)
    if cue is None:
        return None
    exact = word_region(quote, list(words or []), near=cue) if words else None
    if exact is not None:
        return exact[0], exact[1], "words"
    return cue[0], cue[1], "cues"


def clip_window(
    quote_start: float, quote_end: float, *, bounds: tuple[float, float]
) -> tuple[float, float] | None:
    """Padded share-clip window around the spoken quote, widened to the minimum clip length.

    Returns None only when the quote itself (plus padding) exceeds the maximum clip length.
    """
    low, high = bounds
    start = max(low, quote_start - MOMENTS_PADDING_SECONDS)
    end = min(high, quote_end + MOMENTS_PADDING_SECONDS)
    shortfall = MOMENTS_MIN_SECONDS - (end - start)
    if shortfall > 0:
        start = max(low, start - shortfall / 2)
        end = min(high, start + MOMENTS_MIN_SECONDS)
        start = max(low, end - MOMENTS_MIN_SECONDS)
    if end - start < MOMENTS_MIN_SECONDS or end - start > MOMENTS_MAX_SECONDS:
        return None
    return start, end


def recipe_hash(
    *,
    transcript_key: str | None,
    transcript_words_key: str | None,
    chapters: list[dict[str, Any]],
    agenda_text_key: str | None,
    route_models: tuple[str, ...],
    meeting_family: str,
    evaluation_policy: str,
) -> str:
    payload = {
        "pipeline": MOMENTS_PIPELINE_VERSION,
        "prompt": MOMENTS_PROMPT_VERSION,
        "transcript": transcript_key,
        "words": transcript_words_key,
        "chapters": chapters,
        "agenda": agenda_text_key,
        "models": route_models,
        "meeting_family": meeting_family,
        "evaluation_policy": evaluation_policy,
        "padding_seconds": MOMENTS_PADDING_SECONDS,
        "minimum_seconds": MOMENTS_MIN_SECONDS,
        "maximum_seconds": MOMENTS_MAX_SECONDS,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()[:24]


def candidate_matrix_key(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Return the stable R6 quality-calibration dimensions."""
    return {
        "feature": str(candidate.get("feature") or "pull-quote"),
        "provider_model": str(candidate.get("provider_model") or ""),
        "prompt_version": str(candidate.get("prompt_version") or MOMENTS_PROMPT_VERSION),
        "meeting_family": str(candidate.get("meeting_family") or "default"),
        "duration_bucket": str(candidate.get("duration_bucket") or "unknown"),
        "framing_profile": str(candidate.get("framing_profile") or "default"),
        "judge_model": str(candidate.get("judge_model") or ""),
        "judge_prompt_version": str(candidate.get("judge_prompt_version") or ""),
        "judge_schema_version": str(candidate.get("judge_schema_version") or ""),
    }


def candidate_id(candidate: Mapping[str, Any]) -> str:
    identity = {
        **candidate_matrix_key(candidate),
        "episode_uid": candidate.get("episode_uid"),
        "chapter_id": candidate.get("chapter_id"),
        "quote": candidate.get("quote"),
        "recipe_hash": candidate.get("recipe_hash"),
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()[:20]
    return f"r6-{digest}"


def duration_bucket(seconds: float | int | None) -> str:
    value = float(seconds or 0)
    if value < 20:
        return "8-19"
    if value < 45:
        return "20-44"
    return "45-90"


def normalize_quote_candidate(
    candidate: Mapping[str, Any],
    *,
    episode_uid: str,
    provider_model: str,
    recipe: str,
    meeting_family: str,
    transcript_segments: list[dict[str, Any]],
    transcript_words: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    quote = str(candidate.get("quote") or "").strip()
    timing = quote_timing(quote, transcript_segments, transcript_words)
    if timing is None:
        return None
    quote_start, quote_end, timing_source = timing
    transcript_start = min(
        float(row["start"]) if row.get("start") is not None else quote_start
        for row in transcript_segments
    )
    transcript_end = max(
        float(row["end"]) if row.get("end") is not None else quote_end
        for row in transcript_segments
    )
    window = clip_window(quote_start, quote_end, bounds=(transcript_start, transcript_end))
    if window is None:
        return None
    start, end = window
    value = {
        "candidate_id": "",
        "feature": "pull-quote",
        "source_kind": "llm",
        "assessment_kind": "quality-admission",
        "episode_uid": episode_uid,
        "chapter_id": candidate.get("chapter_id"),
        "quote": quote,
        "why": str(candidate.get("why") or "")[:400],
        "quality_score": float(candidate.get("quality_score") or 0.0),
        "confidence": float(candidate.get("confidence") or 0.0),
        # Served time. start/end is the share-clip window; quote_start/quote_end is the exact
        # spoken quote (word-accurate when timing_source is "words"), kept so clips can be
        # re-framed later without searching the transcript again.
        "start": start,
        "end": end,
        "quote_start": quote_start,
        "quote_end": quote_end,
        "timing_source": timing_source,
        "provider_model": provider_model,
        "prompt_version": MOMENTS_PROMPT_VERSION,
        "meeting_family": meeting_family,
        "duration_bucket": duration_bucket(end - start),
        "framing_profile": MOMENTS_FRAMING_PROFILE,
        "recipe_hash": recipe,
        "manual_status": None,
        "admission": "shadow",
        "display": False,
    }
    value["candidate_id"] = candidate_id(value)
    return value


def normalize_decision_candidate(
    candidate: Mapping[str, Any],
    *,
    provider_model: str,
    transcript_segments: list[dict[str, Any]],
    transcript_words: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Keep an AI interpretation only when its supporting quote is transcript-grounded."""
    quote = str(candidate.get("quote") or "").strip()
    timing = quote_timing(quote, transcript_segments, transcript_words)
    if timing is None:
        return None
    return {
        "chapter_id": str(candidate.get("chapter_id") or ""),
        "decision_type": str(candidate.get("decision_type") or "unclear"),
        "quote": quote,
        "start": timing[0],
        "end": timing[1],
        "timing_source": timing[2],
        "confidence": float(candidate.get("confidence") or 0.0),
        "explanation": str(candidate.get("explanation") or "")[:400],
        "source_kind": "llm",
        "provider_model": provider_model,
        "prompt_version": MOMENTS_PROMPT_VERSION,
        "label": "AI interpretation; not official minutes or vote evidence.",
    }


def carry_manual_controls(
    old: Sequence[Mapping[str, Any]] | None, new: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Copy a maintainer's manual controls from replaced pull quotes onto their regenerated twins.

    A re-extraction (any recipe or pipeline-version change) replaces ``moment_pullquote_candidates``
    wholesale, and the new candidates carry fresh ids, so a stored ``manual_status`` (the only way
    a quote is admitted, see ``apply_admission``) would silently vanish. A regenerated quote that
    says exactly what a controlled one said keeps its controls; nothing else is carried and the
    quote text is never changed. Returns the new list (the same dicts).
    """
    controls: dict[str, dict[str, Any]] = {}
    for row in old or ():
        if not isinstance(row, Mapping):
            continue
        manual = {k: v for k, v in row.items() if k.startswith("manual_") and v not in (None, "")}
        if manual:
            controls[_norm(str(row.get("quote") or ""))] = manual
    if not controls:
        return list(new)
    for row in new:
        manual = controls.get(_norm(str(row.get("quote") or "")))
        if manual:
            row.update(manual)
    return list(new)


def apply_admission(candidate: Mapping[str, Any], *, technical_gate: bool) -> dict[str, Any]:
    """Apply a maintainer's explicit ``manual_status`` (plus start/end/title overrides) to a quote.

    Without a manual decision a candidate stays a hidden shadow. The calibrated score policy and
    the R6 judge panel that could auto-admit are retired (review/53 PR10); a future admission
    path is the judge stack's graduation (PR8/PR9). ``technical_gate`` comes from the media layer:
    this never makes a video-safe decision from text alone and never changes a quote.
    """
    result = dict(candidate)
    manual = str(candidate.get("manual_status") or "").title()
    if manual == "Reject":
        result.update({"admission": "rejected", "display": False, "admission_reason": "manual"})
    elif manual == "Borderline":
        result.update({"admission": "shadow", "display": False, "admission_reason": "manual"})
    elif manual == "Good":
        result.update(
            {
                "admission": "admitted" if technical_gate else "admitted_text_only",
                # A manual Good remains a public, text-backed quote when its video gate fails.
                "display": True,
                "admission_reason": "manual-good",
            }
        )
    else:
        result.update({"admission": "shadow", "display": False, "admission_reason": "manual-only"})
    return result


def quote_safety_gate(candidate: Mapping[str, Any], segments: list[dict[str, Any]]) -> bool:
    """Recheck grounded timing after a maintainer supplies a range override."""
    quote = str(candidate.get("quote") or "")
    grounded = transcript_region(quote, segments)
    start = candidate.get("start")
    end = candidate.get("end")
    if grounded is None or not isinstance(start, int | float) or not isinstance(end, int | float):
        return False
    duration = float(end) - float(start)
    return (
        MOMENTS_MIN_SECONDS <= duration <= MOMENTS_MAX_SECONDS
        and float(start) <= grounded[0]
        and float(end) >= grounded[1]
    )


def parse_transcript_segments(content: bytes, fmt: str = "vtt") -> list[dict[str, Any]]:
    """Parse the small timed-transcript subset needed for grounding and captions."""
    pattern = re.compile(
        r"(?P<start>\d{2}:\d{2}:\d{2}[.,]\d{3})\s*-->\s*"
        r"(?P<end>\d{2}:\d{2}:\d{2}[.,]\d{3})[^\r\n]*\r?\n"
        r"(?P<text>.*?)(?=\r?\n[ \t]*\r?\n|\Z)",
        re.S,
    )

    def seconds(value: str) -> float:
        hours, minutes, remainder = value.replace(",", ".").split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(remainder)

    if fmt not in {"vtt", "srt"}:
        return []
    rows: list[dict[str, Any]] = []
    for match in pattern.finditer(content.decode("utf-8-sig", errors="replace")):
        text = re.sub(r"<[^>]+>", "", match.group("text"))
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            rows.append(
                {
                    "start": seconds(match.group("start")),
                    "end": seconds(match.group("end")),
                    "text": text,
                }
            )
    return rows


def response_payload(output: Mapping[str, Any]) -> dict[str, Any]:
    """Extract and validate a provider-neutral structured response."""
    choices = output.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("moment response did not contain choices")
    message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        raise ValueError("moment response did not contain JSON content")
    parsed = parse_structured_json(content, context="moment response")
    model = ensure_moment_contract()
    return model.model_validate(parsed).model_dump()


__all__ = [
    "COUNCIL_MOMENT_MODELS",
    "DEFAULT_MOMENT_MODELS",
    "MOMENT_LARGE_BACKUP_MODELS",
    "MOMENT_LARGE_PRIMARY_MODELS",
    "MOMENT_LARGE_RECIPE_MODELS",
    "MOMENT_SHORT_BACKUP_MODELS",
    "MOMENT_SHORT_PRIMARY_MODELS",
    "MOMENT_SIZE_THRESHOLD_TOKENS",
    "MOMENTS_CONTRACT",
    "MOMENTS_MAX_SECONDS",
    "MOMENTS_MIN_SECONDS",
    "MOMENTS_PADDING_SECONDS",
    "MOMENTS_FRAMING_PROFILE",
    "MOMENTS_PIPELINE_VERSION",
    "MOMENTS_PROMPT_VERSION",
    "candidate_id",
    "carry_manual_controls",
    "candidate_matrix_key",
    "duration_bucket",
    "ensure_moment_contract",
    "normalize_quote_candidate",
    "normalize_decision_candidate",
    "parse_transcript_segments",
    "quote_safety_gate",
    "response_payload",
    "recipe_hash",
    "select_moment_models",
    "select_moment_models_fit_smallest",
    "MomentPackingPreflight",
    "MomentPackingTier",
    "moment_contract_payload",
    "moment_packet_fits_any_tier",
    "moments_pack_preflight",
    "moment_main_models",
    "moment_backup_models",
    "split_moments_request",
    "counted_moment_inputs",
    "moment_packet_counted_fits",
    "moments_pack_tiers",
    "transcript_region",
]
