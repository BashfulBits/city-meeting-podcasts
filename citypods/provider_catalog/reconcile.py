"""Plan one reconciliation run: catalog drift, configured-route health, and proven candidates.

Provider-agnostic by construction (review/48 R2): per-provider behavior comes only from the
plugin registry, lanes only from `load_lanes()`, and standing decisions only from the decisions
file. Nothing here writes config; Slice 1's only side effect is the rolling issue (see issue.py).
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Any, Protocol

import requests

from citypods.compute.api_shape import route_speaks_chat
from citypods.compute.llm_dispatch_pause import DispatchPauseError
from citypods.compute.llm_lanes import LaneConfig
from citypods.llm_rate_probe import (
    ProbeBudgetExceeded,
    RateProbeRunner,
    RouteBudgetExceeded,
    load_route_catalog,
    run_phase_0,
    run_phase_1,
)
from citypods.provider_catalog.classify import Classification, classify
from citypods.provider_catalog.decisions import Decisions
from citypods.provider_catalog.discovery import (
    MAX_ARTIFACT_BYTES,
    MAX_ARTIFACT_SESSIONS,
    MAX_AUTO_MEASURE_ATTEMPTS,
    MAX_RUN_SESSIONS,
    TokenLedger,
)
from citypods.provider_catalog.evidence import (
    CatalogEvidence,
    LimitObservation,
    RouteEvidence,
    candidate_digest,
    catalog_digest,
    digest,
    logical_identity,
    model_catalog_digest,
    positive_bound,
)
from citypods.provider_catalog.model_facts import gather_facts
from citypods.provider_catalog.probe import (
    CANARY_TIMEOUT_SECONDS,
    STRUCTURED_METHODS,
    account_key,
    canary,
    fetch_catalog,
    structured_canary,
)
from citypods.provider_catalog.quality import QualityIndex
from citypods.provider_catalog.readiness import CATALOG_MISSING_NOTE
from citypods.provider_catalog.registry import all_rules
from citypods.provider_catalog.rules import ProviderRules, Response
from citypods.provider_catalog.siblings import share_sibling_limits

# At most this many NEW candidate canaries per provider per run. Configured-route health checks
# are not capped: they are one per configured upstream model.
CANARY_BUDGET_PER_PROVIDER = 3
# A candidate whose canary failed is not retried for this long; a proven one stays listed this long.
CANARY_MEMORY_DAYS = 28
# Routes with a daily quota this small are health-checked on this cadence, not every run, and only
# when the Worker reports quota left (review/48 R3).
SCARCE_RPD = 50
SCARCE_CHECK_DAYS = 28
# Most newly listed models a daily incremental run will canary, across all providers.
DAILY_NEW_MODEL_LIMIT = 6
# New-route discovery runs on the weekly full scan after the existing route gates pass.
DISCOVERY_ACTIVATION_ENABLED = True
DISCOVERY_SCHEDULED_ENABLED = True
ANOMALY_VERDICTS = frozenset({"retired", "not_served", "not_entitled", "account_blocked"})
RETIREMENT_VERDICTS = frozenset({"retired", "not_served"})
# Verdicts worth remembering for CANARY_MEMORY_DAYS. Inconclusive and spent-quota results say
# nothing durable about the model, so those candidates are retried next run (after fresh ones).
DEFINITIVE_VERDICTS = ANOMALY_VERDICTS | {"proven"}
# Spaced retries for an `/apply` re-check that hits a busy provider (429, timeout).
APPLY_RECHECK_WAITS_SECONDS = (20, 60)
# An `/apply` re-check that stayed rate-limited: the route answered, but not with a completion.
RATE_LIMITED_VERDICT = "rate_limited"
# A planned size search whose reachability check hit a busy provider (429, 503, timeout) retries
# after these spaced waits instead of losing the day's session to one overloaded response.
PLANNED_CANARY_WAITS_SECONDS = (30, 90, 180)


def _rate_limited(result: Classification) -> bool:
    """A spent quota or an HTTP 429; never a timeout, 5xx, 401/402/403 or 404."""
    return result.verdict == "quota_exhausted" or (
        result.verdict == "inconclusive" and result.status == 429
    )


_VARIANT_SUFFIX = re.compile(r"-(it|instruct|chat|preview|latest|reasoning)$")


def _identity(model: str, free_suffix: str = "") -> str:
    """A model ID reduced to its bare name (no free/variant decorations), for alias checks."""
    name = model.removesuffix(free_suffix) if free_suffix else model
    name = re.sub(r"[^a-z0-9]+", "-", name.split("/")[-1].lower()).strip("-")
    while (stripped := _VARIANT_SUFFIX.sub("", name)) != name:
        name = stripped
    return name


_CONTEXT_KEYS = ("context_length", "context_window", "max_context_length", "inputTokenLimit")


class PauseOutcomeLike(Protocol):
    contended: bool

    def renew(self) -> None: ...


class DispatchControl(Protocol):
    """The v2 Worker's pause/quota surface (citypods.compute.llm_dispatch_pause), or a no-op."""

    def paused(self, provider: str) -> AbstractContextManager[PauseOutcomeLike]: ...

    def route_quota(self, provider: str) -> Mapping[str, Mapping[str, Any]]: ...

    def reserve(self, route_id: str) -> None: ...


@dataclass
class _Unpaused:
    contended: bool = True  # nothing was paused, so production may have competed

    def renew(self) -> None:
        return None


class NoDispatchControl:
    """Used when the Worker is not configured: probes still run, marked as contended."""

    @contextmanager
    def paused(self, provider: str) -> Iterator[PauseOutcomeLike]:
        yield _Unpaused()

    def route_quota(self, provider: str) -> Mapping[str, Mapping[str, Any]]:
        return {}

    def reserve(self, route_id: str) -> None:
        return None


@dataclass
class Candidate:
    provider: str
    model: str
    score: float | None
    below_floor: bool | None
    context_limit: int | None
    links: tuple[tuple[str, str], ...]
    lanes: tuple[str, ...]  # recommended: scores at least the lane's weakest scored model
    proven_on: str
    # Every other eligible lane, with how far below that lane's weakest scored model this one is
    # (capacity backups are often weaker by design); shown, not offered as a checkbox.
    other_lanes: tuple[tuple[str, float], ...] = ()
    structured_output_method: str | None = None
    structured_output_verified_on: str | None = None

    evidence: dict[str, Any] | None = None
    evidence_digest: str | None = None
    # Request-cap search is advisory and belongs only to newly discovered candidates.
    discovery: dict[str, Any] | None = None
    # Display-only model-card facts (summary, size, release, expiry); see model_facts.py.
    facts: dict[str, str] | None = None
    # Closest AA models (creator, slug, name, score) for an unscored candidate; each is offered
    # as a checkbox that accepts it as this model's AA entry on the next run.
    aa_matches: list[dict[str, Any]] | None = None
    # Why the daily run has not measured this candidate yet (shown in the issue), if it knows.
    measure_note: str | None = None
    # Limits taken together with the accounts that reach this model on the same endpoint
    # (siblings.share_sibling_limits).
    shared_limits: dict[str, Any] | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"


@dataclass
class Anomaly:
    provider: str
    route_id: str
    model: str
    verdict: str
    reason: str
    absent_from_catalog: bool
    new: bool = True
    # Each lane whose models this route serves, with the lane's other models (or this model's
    # other routes) that still have a live route -- what keeps the lane working without it.
    lane_usage: tuple[tuple[str, tuple[str, ...]], ...] = ()
    observed_on: str | None = None
    config_digest: str | None = None
    contended: bool = True
    retirement_confirmation: dict[str, Any] | None = None
    # For structured_output_invalid: the method that did verify, offered as a one-click switch.
    alternative_method: str | None = None

    @property
    def key(self) -> str:
        return f"{self.route_id}:{self.verdict}"


@dataclass
class Report:
    candidates: list[Candidate] = field(default_factory=list)
    anomalies: list[Anomaly] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    floor: float | None = None
    rate_observations: list[LimitObservation] = field(default_factory=list)
    rate_changes: list = field(default_factory=list)
    rate_attempted_routes: set[str] = field(default_factory=set)
    context_observations: list = field(default_factory=list)
    context_states: list = field(default_factory=list)
    context_changes: list = field(default_factory=list)
    # True when this run rebuilt the cap offers from evidence history, as /apply does.
    context_authoritative: bool = False
    context_attempted_routes: set[str] = field(default_factory=set)
    discovery_sessions: list[dict[str, Any]] = field(default_factory=list)
    # Review/54 §8.14: one row per configured route/axis the weekly run considered re-measuring.
    remeasure_sessions: list[dict[str, Any]] = field(default_factory=list)
    # Why every model is unscored (the quality fetch failed); shown at the top of the issue.
    quality_error: str | None = None
    floor_source: str = ""
    index_version: str | None = None
    # Changes to the bar the maintainer should see (a new index version, a withdrawn score).
    quality_notes: list[str] = field(default_factory=list)
    # The best AA index among the models our lanes run: with `floor`, the range a candidate is
    # compared against in the rolling issue.
    ceiling: float | None = None

    @property
    def actionable(self) -> bool:
        from citypods.provider_catalog.issue import anomaly_requires_human, decision_choices

        return bool(
            decision_choices(self) or any(anomaly_requires_human(a) for a in self.anomalies)
        )


def _route_model_keys(route: Mapping[str, Any]) -> set[str]:
    keys = {str(route.get("model") or ""), str(route.get("model_key") or "")}
    keys.update(str(m) for m in route.get("also_serves") or [])
    return keys - {""}


def resolved_method(route: Mapping[str, Any], routes, providers) -> str:
    """Resolve the method actually compiled for this physical route, including pooled models.

    The compiler contract test compares this against compile_llm_limits' resolver. Source YAML
    uses model_key for a pool; compiled routes put that identity in model.
    """
    if route.get("structured_output_method"):
        return str(route["structured_output_method"])
    model = route.get("model_key") or route.get("model")
    methods = {
        other["structured_output_method"]
        for other in routes
        if (other.get("model_key") or other.get("model")) == model
        and other.get("structured_output_method")
        and other.get("structured_output_verified_on")
    }
    if len(methods) == 1:
        return next(iter(methods))
    return (providers.get(route.get("provider")) or {}).get(
        "structured_output_method", "prompt_only"
    )


def lane_model_scores(
    lanes: Mapping[str, LaneConfig], routes: list[Mapping[str, Any]], quality: QualityIndex
) -> dict[str, float]:
    """Each eligible lane model's current AA score, resolved through configured routes."""
    rules = all_rules()
    out: dict[str, float] = {}
    for lane in lanes.values():
        if not lane.accepts_catalog_backups:
            continue
        for lane_model in (*lane.models, *lane.backup_models):
            for route in routes:
                if lane_model not in _route_model_keys(route):
                    continue
                provider_rules = rules.get(str(route.get("provider")))
                score = quality.score(
                    str(route.get("upstream_model") or ""),
                    creator=provider_rules.creator if provider_rules else None,
                    free_suffix=provider_rules.free_suffix if provider_rules else "",
                    key=f"{route.get('provider')}/{route.get('upstream_model')}",
                )
                if score is not None and score > out.get(lane_model, float("-inf")):
                    out[lane_model] = score
    return out


def lane_incumbent_scores(
    lanes: Mapping[str, LaneConfig], scores: Mapping[str, float]
) -> dict[str, list[float]]:
    """Scores of each eligible lane's current models."""
    return {
        purpose: [scores[m] for m in (*lane.models, *lane.backup_models) if m in scores]
        for purpose, lane in lanes.items()
        if lane.accepts_catalog_backups
    }


def lane_scores_with_memory(
    lanes: Mapping[str, LaneConfig],
    routes: list[Mapping[str, Any]],
    quality: QualityIndex,
    previous: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, Any], list[str]]:
    """Lane model scores for the bar, the memory to store, and what the maintainer should know.

    AA withdraws single scores without changing its scale, which would move the bar to the next
    weakest model. Within one index version a lane model therefore keeps its last score. A new
    version is a new scale, so nothing remembered from the old one is used.
    """
    current = lane_model_scores(lanes, routes, quality)
    if quality.error or not quality.version:
        return current, dict(previous), []
    configured = {
        model
        for lane in lanes.values()
        if lane.accepts_catalog_backups
        for model in (*lane.models, *lane.backup_models)
    }
    old = previous.get("version")
    stored = previous.get("lane_scores") or {}
    lost = sorted(m for m in stored if m in configured and m not in current)
    notes = []
    kept: dict[str, float] = {}
    if old == quality.version:
        kept = {m: stored[m] for m in lost}
        if kept:
            notes.append(
                f"AA withdrew the score for {', '.join(kept)}; the last one still counts "
                "toward the bar."
            )
    elif old:
        notes.append(
            f"AA's index changed from version {old} to {quality.version}, so the bar and every "
            "candidate score were recomputed."
        )
        if lost:
            notes.append(
                f"Not scored in the new version, so no longer in the bar: {', '.join(lost)}."
            )
    scores = {**kept, **current}
    return scores, {"version": quality.version, "lane_scores": scores}, notes


def without_other_version_scores(
    previous_state: Mapping[str, Any], version: str | None
) -> Mapping[str, Any]:
    """`previous_state` with candidate scores cleared if they came from another index version.

    Carried candidates are compared with this run's bar before they are re-scored, so a score on
    the old scale must not reach that comparison.
    """
    old = (previous_state.get("quality") or {}).get("version")
    last_full = previous_state.get("last_full") or {}
    if not version or not old or old == version or not last_full.get("candidates"):
        return previous_state
    rows = []
    for row in last_full["candidates"]:
        # Lane advice was derived from the old score, and `/apply` checks the digest over it.
        row = {**row, "score": None, "below_floor": None, "lanes": [], "other_lanes": []}
        if row.get("evidence"):
            row["evidence_digest"] = candidate_digest(RouteEvidence.from_dict(row["evidence"]), ())
        if (row.get("discovery") or {}).get("reason") == "below_automatic_quality_floor":
            row["discovery"] = None
        rows.append(row)
    return {**previous_state, "last_full": {**last_full, "candidates": rows}}


def production_floor(
    incumbents: Mapping[str, list[float]],
) -> tuple[float | None, str]:
    """The quality bar a candidate is held to: the weakest AA-scored model our lanes run.

    Pinning the bar to named models failed each time AA stopped publishing an index for one of
    them. The models our lanes actually run are ours to keep current, and the bar moves with every
    index revision because it is recomputed from AA's current scores each run. With no scored
    incumbent there is no bar, and the issue header says so.
    """
    scores = [score for lane_scores in incumbents.values() for score in lane_scores]
    if scores:
        return min(scores), "weakest AA-scored model our lanes run"
    return None, "no lane model is scored"


def _score_at_or_below(score: float | None, floor: float | None) -> bool:
    """An AA-scored model at or under the bar. Unscored models (AA has not indexed them yet) are
    measured anyway: skipping them would leave every new model unmeasured for as long as AA lags."""
    return score is not None and floor is not None and score <= floor


def _below_floor(candidate, floor: float | None) -> bool:
    return _score_at_or_below(candidate.score, floor)


# Providers beyond the session limit that a run may try when earlier ones cannot be measured.
MEASURE_FALLBACK_PROVIDERS = 2
# Time-bound (daily) runs start another size-search session only while at least this much of the
# budget remains, and never more than this many in one run.
MIN_SESSION_SECONDS = 600
# Review/54 §8.14: configured-route cap re-measurement in the weekly full run.
# Time and session allowances for one run. The first weekly run used 97 of 360 minutes and four
# sessions: the ceiling, not the clock, was binding. Sessions are bounded by this window, by the
# ceiling below, by the 32-session artifact and by REMEASURE_SESSION_BYTES_RESERVE. The ceiling
# (28) leaves the artifact its three new-route sessions plus one spare.
REMEASURE_SECONDS = 10_800
REMEASURE_SESSION_CEILING = 28
# Reachability, the old admitted size and the old refusal.
CONFIRM_MAX_CALLS = 3
# The daily incremental run also re-measures a few caps, on providers it already visits, and never
# spends more than this share of a daily request limit (a route's own, and a provider's shared
# pool) on it. A provider with no published daily limit gets a fixed small allowance instead.
REMEASURE_DAILY_RPD_SHARE = 0.10
REMEASURE_DAILY_UNLIMITED_CALLS = 20
# A confirmation needs two probes; a search from the cap needs about a dozen to finish. A session
# cut off short would still count as this axis's measurement for 28 days, so none is started with
# less than it needs.
CONFIRM_MIN_CALLS = 2
SEARCH_MIN_CALLS = 12
# A session can hold up to 96 attempts of a few KB each. Before starting one, keep room for it and
# for every new-route session this run may still add; an artifact over its 2 MiB limit is not
# saved at all.
REMEASURE_SESSION_BYTES_RESERVE = 400_000
# Typical sessions are far smaller, so the room kept per session follows the largest one this run
# has produced (twice its size), between this floor and the worst case above. Reserving the worst
# case for every session in flight blocked concurrent providers on the second weekly run.
REMEASURE_SESSION_BYTES_FLOOR = 100_000
# The weekly job times out at 360 minutes; re-measurement stops 15 minutes before that so cleanup
# and evidence upload still run (the script starts a few minutes into the job).
REMEASURE_RUN_SECONDS = (360 - 15 - 10) * 60
# Output reservation for input probes when a configured route has no output cap.
INPUT_OUTPUT_COUNTERPART_SEED = 16_384
TIMED_SESSION_CEILING = MAX_ARTIFACT_SESSIONS
# Stubs saved when nothing will be measured automatically; they are never re-queued.
STUB_DISCOVERY_REASONS = (
    "below_automatic_quality_floor",
    "automatic_discovery_already_recorded",
)
DEFERRED_DISCOVERY_REASONS = (
    "automatic_discovery_deferred_run_budget",
    "automatic_discovery_deferred_pause_contended",
)
# A search cut short by 429s: its admitted size is only a lower bound drained by the search's own
# budget use, so the input axis still needs measuring.
PARTIAL_INPUT_REASONS = ("quota_deferred",)
# An input axis that stopped without converging on a bound (every probe failed verification, or
# 429s drained it): the admitted size it kept is a lower bound only.
PARTIAL_INPUT_AXIS_REASONS = ("stalled", "quota_deferred")


def measurement_plan(
    previous_state,
    floor: float | None,
    limit: int,
    *,
    per_provider: bool = True,
    decisions: Decisions | None = None,
    today: date | None = None,
) -> dict[str, str]:
    """Which already-found candidates the next daily sessions should measure, and on what axis.

    A candidate needs an input search until it has one, then an output search unless a provider
    or LiteLLM claim already supplies the output limit. Best-scored first, unscored after, so a
    scarce session goes where the model is most likely to be added. `limit` sessions per run.
    """
    wanted = []
    for row in (previous_state.get("last_full") or {}).get("candidates") or []:
        if not isinstance(row, Mapping) or not row.get("provider") or not row.get("model"):
            continue
        score = row.get("score")
        if score is not None and floor is not None and score <= floor:
            continue
        if decisions is not None and today is not None:
            if decisions.is_ignored(row["provider"], row["model"], today):
                continue  # decided after it was found; the carried row is stale
        discovery = row.get("discovery")
        axes = {
            a.get("axis"): a for a in (discovery or {}).get("axes") or [] if isinstance(a, Mapping)
        }
        attempts = int(
            (
                (previous_state.get("canaries") or {}).get(f"{row['provider']}/{row['model']}")
                or {}
            ).get("measure_attempts")
            or 0
        )
        output_open = not (axes.get("output") or {}).get("admitted") and not (
            (axes.get("output") or {}).get("published")
            or ((discovery or {}).get("litellm") or {}).get("output")
        )
        # A 429-drained search that already holds a verified admitted size, and was tried once
        # more, is a usable lower bound: measure the missing output axis next instead of
        # re-sending the same huge input probe every day (which can starve other candidates).
        lower_bound_ready = bool(
            discovery
            and (axes.get("input") or {}).get("admitted")
            and discovery.get("reason") in PARTIAL_INPUT_REASONS
            and attempts >= 1
            and output_open
        )
        if not discovery or discovery.get("reason") in DEFERRED_DISCOVERY_REASONS:
            axis = "input"
        elif (
            (
                not (axes.get("input") or {}).get("admitted")
                or discovery.get("reason") in PARTIAL_INPUT_REASONS
                or (axes.get("input") or {}).get("reason") in PARTIAL_INPUT_AXIS_REASONS
            )
            and discovery.get("reason") not in STUB_DISCOVERY_REASONS
            and attempts < MAX_AUTO_MEASURE_ATTEMPTS
            and not lower_bound_ready
        ):
            # Interrupted or inconclusive input search (outage, stalled 400s, ...): try again.
            axis = "input"
        elif (axes.get("input") or {}).get("admitted") and not (axes.get("output") or {}).get(
            "admitted"
        ):
            published = (axes.get("output") or {}).get("published")
            litellm = ((discovery.get("litellm") or {}).get("output")) if discovery else None
            if published or litellm:
                continue
            axis = "output"
        else:
            continue
        wanted.append(
            (
                attempts,
                axis == "input",
                score is None,
                -(score or 0.0),
                f"{row['provider']}/{row['model']}",
                axis,
            )
        )
    # One entry per provider, plus fallbacks: a provider whose dispatch pause cannot drain
    # (contended) spends no session, and the next provider's candidate takes the slot instead.
    plan: dict[str, str] = {}
    providers: set[str] = set()
    for *_rest, key, axis in sorted(wanted):
        provider = key.partition("/")[0]
        if not per_provider:
            if len(plan) >= max(0, limit):
                break
            plan[key] = axis
            continue
        if provider in providers:
            continue
        if len(providers) >= max(0, limit) + MEASURE_FALLBACK_PROVIDERS:
            break
        providers.add(provider)
        plan[key] = axis
    return plan


def suggest_lanes(
    score: float | None,
    incumbents: Mapping[str, list[float]],
    *,
    exclude: float | None = None,
) -> tuple[str, ...]:
    """Lanes a scored candidate could back up: it scores at least the lane's weakest scored model.

    Backups add capacity, so they are usually weaker than a lane's primary; the bar is "no worse
    than something this lane already accepts", not "better than everything in it" (the backtest
    showed the stricter rule rejected 12 real lane memberships). A lane with no scored model is
    offered (no comparison is possible). An unscored candidate is offered no lane. `exclude`
    removes one score from each lane (the backtest's own model).
    """
    if score is None:
        return ()
    offered = []
    for purpose, scores in sorted(incumbents.items()):
        pool = list(scores)
        if exclude is not None and exclude in pool:
            pool.remove(exclude)
        if not pool or score >= min(pool):
            offered.append(purpose)
    return tuple(offered)


def other_lanes(
    score: float | None, incumbents: Mapping[str, list[float]]
) -> tuple[tuple[str, float], ...]:
    """Eligible lanes not recommended, with the gap to each lane's weakest scored model."""
    if score is None:
        return ()
    return tuple(
        (purpose, round(min(scores) - score, 1))
        for purpose, scores in sorted(incumbents.items())
        if scores and score < min(scores)
    )


def lane_usage(
    route: Mapping[str, Any],
    lanes: Mapping[str, LaneConfig],
    routes: list[Mapping[str, Any]],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Lanes this route serves, each with what would still serve that lane without it."""
    keys = _route_model_keys(route)
    rid = route.get("route_id")

    def live_elsewhere(model: str) -> bool:
        return any(
            other.get("route_id") != rid
            and other.get("rpd") != 0
            and model in _route_model_keys(other)
            for other in routes
        )

    usage = []
    for purpose, lane in sorted(lanes.items()):
        lane_models = (*lane.models, *lane.backup_models)
        if not keys & set(lane_models):
            continue
        alternates = tuple(
            f"{m} (its other routes)" if m in keys else m for m in lane_models if live_elsewhere(m)
        )
        usage.append((purpose, alternates))
    return tuple(usage)


def _context_limit(record: Mapping[str, Any]) -> int | None:
    return positive_bound(record, _CONTEXT_KEYS)


def _days_since(stamp: str | None, today: date) -> int | None:
    if not stamp:
        return None
    try:
        return (today - date.fromisoformat(stamp)).days
    except ValueError:
        return None


CanaryFn = Callable[[ProviderRules, Mapping[str, Any], str, str, requests.Session], Response]


def reconcile(
    limits: Mapping[str, Any],
    lanes: Mapping[str, LaneConfig],
    decisions: Decisions,
    quality: QualityIndex,
    previous_state: Mapping[str, Any],
    *,
    session: requests.Session,
    control: DispatchControl,
    today: date,
    providers: set[str] | None = None,
    due_only: bool = False,
    candidate_keys: set[str] | None = None,
    route_ids: set[str] | None = None,
    canary_fn: CanaryFn = canary,
    sleep: Callable[[float], None] = time.sleep,
    structured_canary_fn: Callable[..., dict[str, dict[str, Any]]] = structured_canary,
    rate_run_id: str = "",
    rate_now: datetime | None = None,
    early_rate_checks: set[str] | None = None,
    context_run=None,
    discovery_enabled: bool = False,
    discovery_automatic: bool = False,
    discovery_axis: str = "all",
    discovery_history=(),
    discovery_history_calls: Mapping[str, int] | None = None,
    discovery_successful_input_evidence: set[str] | None = None,
    discovery_receipt_id: str | None = None,
    discovery_receipt_ids: Mapping[str, str] | None = None,
    discovery_run_id: str = "",
    retry_candidate_keys: set[str] | None = None,
    new_models: bool = False,
    new_model_limit: int = DAILY_NEW_MODEL_LIMIT,
    measure_pending: bool = False,
    discovery_session_limit: int | None = None,
    discovery_time_budget_seconds: float | None = None,
    discovery_clock: Callable[[], float] = time.monotonic,
    discovery_sessions_sink: Callable[[list[dict[str, Any]]], None] | None = None,
    remeasure_time_budget_seconds: float | None = None,
    remeasure_run_seconds: float | None = None,
    remeasure_session_ceiling: int = REMEASURE_SESSION_CEILING,
    remeasure_workers: int = 1,
    remeasure_session_factory: Callable[[], Any] | None = None,
    remeasure_daily_rpd_share: float | None = None,
) -> Report:
    previous_state = without_other_version_scores(previous_state, quality.version)
    report = Report()
    new_model_budget = new_model_limit
    from citypods.provider_catalog.discovery import MAX_RUN_SESSIONS as MAX_SESSIONS

    session_limit = MAX_SESSIONS if discovery_session_limit is None else discovery_session_limit
    # Time-bound mode (the daily run): sessions start while time remains, across any providers
    # and several per provider, instead of a fixed count of one per provider.
    timed = discovery_time_budget_seconds is not None
    if timed:
        session_limit = TIMED_SESSION_CEILING
    run_started = discovery_clock()

    # Configured-route re-measure artifacts (review/54 §8.14) share the evidence stream, not the
    # new-route session allowance.
    remeasure_artifacts: list[int] = []

    def new_route_sessions() -> list[dict[str, Any]]:
        return [row for row in report.discovery_sessions if id(row) not in remeasure_artifacts]

    def session_slot_open(provider: str) -> bool:
        if len(new_route_sessions()) >= session_limit:
            return False
        if timed:
            spent = discovery_clock() - run_started
            return spent + MIN_SESSION_SECONDS <= (discovery_time_budget_seconds or 0)
        return not any(
            row.get("session", {}).get("provider") == provider for row in new_route_sessions()
        )

    def save_sessions() -> None:
        # A failed evidence write is not a failed measurement: the session already finished, and
        # raising here would let a caller's handler mislabel it as discovery_stopped_safely.
        if discovery_sessions_sink is not None:
            try:
                discovery_sessions_sink(report.discovery_sessions)
            except (OSError, ValueError) as exc:
                print(f"::warning::discovery evidence not saved ({type(exc).__name__}: {exc})")

    if not isinstance(discovery_axis, str) or discovery_axis not in {"all", "input", "output"}:
        raise ValueError("invalid discovery axis")
    if type(discovery_automatic) is not bool:
        raise ValueError("invalid automatic discovery mode")
    if discovery_axis != "all" and not (discovery_enabled and candidate_keys):
        raise ValueError("axis selection requires an exact manual discovery candidate")
    discovery_shared_budget = None
    if discovery_enabled:
        from citypods.provider_catalog.discovery import (
            MAX_RUN_CALLS,
            MAX_RUN_INPUT,
            MAX_RUN_OUTPUT,
            DiscoveryBudget,
        )

        discovery_shared_budget = DiscoveryBudget(
            max_calls=MAX_RUN_CALLS,
            max_input=MAX_RUN_INPUT,
            max_output=MAX_RUN_OUTPUT,
        )
    rechecked_routes: set[str] = set()
    route_verdicts: dict[str, str] = {}
    # Review/54 §8.14: configured-route cap re-measurement (weekly full run only).
    remeasure_due: list[tuple[str, str]] = []
    remeasure_started: float | None = None
    remeasured: set[tuple[str, str]] = set()
    # With remeasure_workers > 1 each provider re-measures in its own thread after the provider
    # loop (its own drain); the lock makes starting a session, and recording it, atomic.
    remeasure_lock = threading.Condition()  # also signals when a session ends and frees room
    remeasure_inflight = [0]
    remeasure_largest = [0]  # bytes of the largest session artifact this run has produced
    # Provider requests the daily slice has spent today, by route and by provider.
    daily_used_route: dict[str, int] = {}
    daily_used_provider: dict[str, int] = {}
    # A second incremental run the same UTC day (a manual dispatch) continues from what the first
    # spent; a new day starts again at zero.
    saved_daily = previous_state.get("remeasure_daily")
    same_day_daily = (
        saved_daily
        if isinstance(saved_daily, Mapping) and saved_daily.get("date") == today.isoformat()
        else None
    )
    if remeasure_daily_rpd_share is not None and same_day_daily is not None:
        for target, key in ((daily_used_route, "route"), (daily_used_provider, "provider")):
            for name, calls in (same_day_daily.get(key) or {}).items():
                if isinstance(calls, int) and not isinstance(calls, bool) and calls >= 0:
                    target[str(name)] = calls
    deferred_remeasure: dict[str, tuple] = {}
    if remeasure_time_budget_seconds is not None:
        from citypods.provider_catalog.limits import remeasure_review

        remeasure_due = list(
            remeasure_review(discovery_history, limits, now=rate_now or datetime.now(UTC)).due
        )

    def remeasure_deadline(inflight: int | None = None) -> float | None:
        """Clock value the next re-measure session must end by, or None when none may start.

        ``inflight`` overrides the count of sessions still running (to ask whether room would
        open once they end)."""
        if remeasure_time_budget_seconds is None:
            return None
        # New-route sessions this run may still add must keep their place in the artifact.
        # A weekly run is built around three bounded new-route searches (MAX_RUN_SESSIONS).
        later_new_route = min(MAX_RUN_SESSIONS, max(0, session_limit - len(new_route_sessions())))
        if inflight is None:
            inflight = remeasure_inflight[0]  # sessions started but not yet in the artifact
        if (
            remeasure_started is not None
            and len([s for s in report.remeasure_sessions if s.get("ran")])
            >= remeasure_session_ceiling
        ) or len(report.discovery_sessions) + inflight + later_new_route >= MAX_ARTIFACT_SESSIONS:
            return None  # one run's evidence artifact holds at most MAX_ARTIFACT_SESSIONS
        used = len(json.dumps(report.discovery_sessions, default=str).encode())
        per_session = min(
            REMEASURE_SESSION_BYTES_RESERVE,
            max(REMEASURE_SESSION_BYTES_FLOOR, 2 * remeasure_largest[0]),
        )
        reserved = per_session * (1 + inflight + later_new_route)
        if used + reserved >= MAX_ARTIFACT_BYTES:
            return None  # leave room under the artifact's byte limit
        start = remeasure_started if remeasure_started is not None else discovery_clock()
        ends = [start + remeasure_time_budget_seconds]
        if remeasure_run_seconds is not None:
            ends.append(run_started + remeasure_run_seconds)
        end = min(ends)
        return end if end - discovery_clock() >= MIN_SESSION_SECONDS else None

    def remeasure_budget() -> float | None:
        """``remeasure_deadline``, waiting (lock held) while running sessions may free room.

        A route that finds no room only because other providers' sessions are still running
        waits for one to end instead of being skipped for the run; a budget that is spent for
        good (ceiling, clock, artifact full of finished sessions) still returns None at once."""
        while True:
            deadline = remeasure_deadline()
            if deadline is not None:
                return deadline
            if remeasure_inflight[0] > 0 and remeasure_deadline(inflight=0) is not None:
                remeasure_lock.wait(timeout=60)
                continue
            return None

    structured_checks = dict(previous_state.get("structured_checks") or {})
    canary_memory: dict[str, dict[str, Any]] = dict(previous_state.get("canaries") or {})
    route_checks: dict[str, str] = dict(previous_state.get("route_checks") or {})
    deferred: dict[str, str] = dict(previous_state.get("deferred") or {})
    known_anomalies = set(previous_state.get("anomalies") or [])
    report.quality_error = quality.error
    if quality.error:
        report.observations.append(f"quality: {quality.error}; every candidate is unscored")

    routes = [r for r in limits.get("routes") or [] if isinstance(r, dict)]
    token_ledgers: dict[tuple[str, str], TokenLedger] = {}

    def ledger_for(provider_name, account_id, budget):
        """One shared per-minute token ledger per provider account, for this whole run."""
        if not budget:
            return None
        return token_ledgers.setdefault(
            (str(provider_name), str(account_id or "")), TokenLedger(budget)
        )

    lane_scores, quality_memory, report.quality_notes = lane_scores_with_memory(
        lanes, routes, quality, previous_state.get("quality") or {}
    )
    report.index_version = quality.version
    report.observations.extend(f"quality: {note}" for note in report.quality_notes)
    incumbents = lane_incumbent_scores(lanes, lane_scores)
    report.floor, report.floor_source = production_floor(incumbents)
    report.ceiling = max((x for scores in incumbents.values() for x in scores), default=None)
    # Data-driven usability floor: no candidate smaller than the smallest configured free route.
    min_context = min(
        (
            int(r["input_context_limit"])
            for r in routes
            if r.get("free") and isinstance(r.get("input_context_limit"), int)
        ),
        default=0,
    )
    provider_cfgs = limits.get("providers") or {}
    catalogs = dict(previous_state.get("catalogs") or {})
    selected = sorted(providers or provider_cfgs)
    if context_run and not due_only:
        from citypods.provider_catalog.limits import plan_context_scan

        ordered = plan_context_scan(limits, context_run.get("rotation", {}))
        rank = {route["route_id"]: i for i, route in enumerate(ordered)}
        selected.sort(
            key=lambda provider: min(
                (rank.get(r["route_id"], len(rank)) for r in routes if r["provider"] == provider),
                default=len(rank),
            )
        )
    if discovery_automatic:
        pending_since: dict[str, str] = {}
        for key, memory in canary_memory.items():
            provider, separator, _model = key.partition("/")
            pending_on = memory.get("discovery_pending_on")
            if separator and memory.get("discovery_pending") and isinstance(pending_on, str):
                pending_since[provider] = min(pending_since.get(provider, pending_on), pending_on)
        original_order = {provider: index for index, provider in enumerate(selected)}
        selected.sort(
            key=lambda provider: (
                0 if provider in pending_since else 1,
                pending_since.get(provider, ""),
                original_order[provider],
            )
        )
    measure_plan = (
        measurement_plan(
            previous_state,
            report.floor,
            session_limit,
            per_provider=not timed,
            decisions=decisions,
            today=today,
        )
        if due_only and measure_pending and discovery_automatic
        else {}
    )
    unmeasured_reason: dict[str, str] = {}
    # What the last run stored per candidate: a daily session measures one axis and must keep the
    # others it did not touch.
    carried_discovery = {
        f"{row.get('provider')}/{row.get('model')}": row["discovery"]
        for row in (previous_state.get("last_full") or {}).get("candidates") or []
        if isinstance(row, Mapping) and row.get("discovery")
    }

    def daily_allowance(route, provider, cfg) -> int | None:
        """Calls left for this route today under the daily share, None when it is not applied."""
        if remeasure_daily_rpd_share is None:
            return None
        caps = []
        route_rpd = route.get("rpd")
        if route_rpd is not None:
            spent = daily_used_route.get(str(route["route_id"]), 0)
            caps.append(math.floor(remeasure_daily_rpd_share * float(route_rpd)) - spent)
        provider_rpd = cfg.get("rpd")
        if provider_rpd is not None:
            spent = daily_used_provider.get(provider, 0)
            caps.append(math.floor(remeasure_daily_rpd_share * float(provider_rpd)) - spent)
        if not caps:
            caps.append(REMEASURE_DAILY_UNLIMITED_CALLS - daily_used_provider.get(provider, 0))
        return max(0, min(caps))

    def spend_daily(rid, provider, calls) -> None:
        daily_used_route[rid] = daily_used_route.get(rid, 0) + calls
        daily_used_provider[provider] = daily_used_provider.get(provider, 0) + calls

    def verify_before_measuring(route, provider, cfg, rules, pause, http, quota, last_request):
        """Health-check a route this run did not check, so it can be measured (weekly run only).

        The weekly health pass tests one route per upstream model, and a scarce route only every
        SCARCE_CHECK_DAYS, so a second account's route of the same model, or a scarce route, has
        no verdict. It gets the same one-request check before its session. A scarce route still
        waits unless its remaining daily quota is known and covers a search.
        Returns ``(verdict, note)``; a note means the route waits."""
        rid = str(route["route_id"])
        rpd = route.get("rpd")
        scarce = rpd is not None and 0 < float(rpd) <= SCARCE_RPD
        remaining = (quota.get(rid) or {}).get("rpd_remaining")
        if scarce and (remaining is None or remaining <= SEARCH_MIN_CALLS):
            return None, "daily quota not confirmed this run; waits for next week"
        api_key = account_key(cfg, route.get("account_id"))
        if not api_key:
            return None, "no API key for its account; waits for next week"
        try:
            control.reserve(rid)
        except DispatchPauseError:
            return None, "dispatch ledger unavailable; waits for next week"
        if rules.canary_interval_seconds and last_request[0] is not None:
            # Space this check from the previous route's last request on the provider.
            wait = rules.canary_interval_seconds - (time.monotonic() - last_request[0])
            if wait > 0:
                sleep(wait)
        pause.renew()
        response = canary_fn(rules, cfg, str(route["upstream_model"]), api_key, http or session)
        last_request[0] = time.monotonic()
        verdict = classify(response, rules).verdict
        route_verdicts[rid] = verdict
        if remaining is not None:
            quota[rid] = {**(quota.get(rid) or {}), "rpd_remaining": remaining - 1}
        if rules.canary_interval_seconds:
            sleep(rules.canary_interval_seconds)  # space this check from the session's first probe
        pause.renew()
        return verdict, None

    def remeasure_routes_for_provider(due, provider, cfg, rules, catalog, pause, http=None) -> None:
        """Re-measure configured caps inside this provider's drain (review/54 §8.14.A)."""
        nonlocal remeasure_started
        from types import SimpleNamespace

        from citypods.provider_catalog.limits import (
            confirmation_history,
            remeasure_current_cap,
            remeasure_identity,
            remeasure_parser_version,
        )

        routes_by_id = {str(r["route_id"]): r for r in routes}
        quota = (
            {}
            if remeasure_daily_rpd_share is not None
            else {k: dict(v) for k, v in (control.route_quota(provider) or {}).items()}
        )
        last_request: list[float | None] = [None]  # when this provider last got a request
        for rid, axis in due:
            route = routes_by_id[rid]
            row = {"route_id": rid, "axis": axis, "ran": False}
            report.remeasure_sessions.append(row)
            try:
                identity = remeasure_identity(route, limits)
            except (KeyError, ValueError, TypeError) as exc:
                row["note"] = f"no measurement identity ({type(exc).__name__})"
                continue
            if (identity, axis) in remeasured:
                row["note"] = "shares a physical route measured earlier in this run"
                continue
            if pause.contended:
                row["note"] = "the provider was not drained; waits for next week"
                continue
            verdict = _physical_verdict(route, routes, route_verdicts)
            if (
                verdict is None
                and route.get("rpd") is not None
                and remeasure_daily_rpd_share is None
            ):
                with remeasure_lock:
                    budget_open = remeasure_budget() is not None
                if not budget_open:  # no request is sent for a session that could not start
                    row["note"] = "this run's re-measure budget was spent; waits for next week"
                    continue
                verdict, why = verify_before_measuring(
                    route, provider, cfg, rules, pause, http, quota, last_request
                )
                if why:
                    row["note"] = why
                    continue
            if verdict is not None and verdict != "proven":
                row["note"] = f"health check this run was {verdict}; waits for next week"
                continue
            if verdict is None and route.get("rpd") is not None:
                # A scarce route the health path deferred (daily quota unknown or spent) is not
                # probed; an unlimited-RPD route that was not checked still runs, and its
                # failures never count as reductions.
                row["note"] = "daily quota not confirmed this run; waits for next week"
                continue
            cap = remeasure_current_cap(route, axis)
            # A bracket already measured tightly around the cap is re-tested, not searched again.
            confirm = confirmation_history(
                discovery_history,
                identity,
                axis,
                remeasure_parser_version(route),
                cap,
                rate_now or datetime.now(UTC),
            )
            # A scarce route's remaining daily quota bounds the session, and shrinks with every
            # request this run sends it (so its second axis cannot start on a spent quota).
            quota_cap = None
            scarce = route.get("rpd") is not None and 0 < float(route["rpd"]) <= SCARCE_RPD
            if remeasure_daily_rpd_share is None and scarce:
                left = (quota.get(rid) or {}).get("rpd_remaining")
                if left is not None:
                    if left < (CONFIRM_MIN_CALLS if confirm else SEARCH_MIN_CALLS):
                        row["note"] = (
                            f"only {left} requests are left of its daily limit; waits for next week"
                        )
                        continue
                    quota_cap = left
            with remeasure_lock:
                allowance = daily_allowance(route, provider, cfg)
                if allowance is not None and allowance < (
                    CONFIRM_MIN_CALLS if confirm else SEARCH_MIN_CALLS
                ):
                    row["note"] = (
                        f"the daily slice may spend {allowance} more requests here "
                        f"({remeasure_daily_rpd_share:.0%} of the daily limit); waits for the "
                        "weekly run"
                    )
                    continue
                deadline = remeasure_budget()
                if deadline is None:
                    row["note"] = "this run's re-measure budget was spent; waits for next week"
                    continue
                if remeasure_started is None:
                    remeasure_started = discovery_clock()
                output = remeasure_current_cap(route, "output")
                seeds = {"output": output or INPUT_OUTPUT_COUNTERPART_SEED}
                if axis == "input":
                    seeds["input"] = cap
                elif cap is not None:
                    seeds["output"] = cap
                remeasured.add((identity, axis))
                row["ran"] = True
                row["cap"] = cap
                if allowance is not None:
                    row["allowance"] = allowance
                remeasure_inflight[0] += 1
            session_started = discovery_clock()
            row["confirm"] = bool(confirm)
            pause.renew()
            try:
                record = _discover_candidate_caps(
                    SimpleNamespace(
                        provider=provider,
                        model=str(route["upstream_model"]),
                        key=rid,
                        evidence={},
                    ),
                    dict((catalog.models or {}).get(str(route["upstream_model"])) or {}),
                    provider_cfg=cfg,
                    rules=rules,
                    pause=pause,
                    session=http or session,
                    today=today,
                    run_id=discovery_run_id,
                    receipt_id=None,
                    # This run's sessions, plus (only when it already brackets the configured cap
                    # tightly) the newest older session: re-testing its admitted size tests the cap
                    # too. Any other older bracket would resume old bounds instead of testing the
                    # configured cap first.
                    history=_history_with_run_sessions(
                        confirm, report.discovery_sessions, identity
                    ),
                    shared_budget=None,
                    selected_axes=(axis,),
                    sleep=sleep,
                    deadline=deadline,
                    fresh_run_budget=True,
                    account_id=str(route["account_id"]),
                    seeds=seeds,
                    recheck_upper=bool(confirm),
                    max_attempts=allowance if allowance is not None else quota_cap,
                    token_budget=(
                        budget := provider_token_budget(
                            [r for r in routes if r.get("provider") == provider], route
                        )
                    ),
                    token_ledger=ledger_for(provider, route.get("account_id"), budget),
                )
            except Exception as exc:  # advisory, like new-route discovery
                row["note"] = f"search stopped safely ({type(exc).__name__})"
                last_request[0] = time.monotonic()
                if quota_cap is not None:  # its calls are unknown: count all that were left
                    quota[rid] = {**(quota.get(rid) or {}), "rpd_remaining": 0}
                with remeasure_lock:
                    remeasure_inflight[0] -= 1
                    remeasure_lock.notify_all()
                    if allowance is not None:  # its calls are unknown: count the whole allowance
                        spend_daily(rid, provider, allowance)
                continue
            with remeasure_lock:
                if allowance is not None:
                    spend_daily(rid, provider, len(record["artifact"].get("attempts") or ()))
                report.discovery_sessions.append(record["artifact"])
                remeasure_artifacts.append(id(record["artifact"]))
                remeasure_largest[0] = max(
                    remeasure_largest[0], len(json.dumps(record["artifact"], default=str))
                )
                save_sessions()
                remeasure_inflight[0] -= 1
                remeasure_lock.notify_all()
            last_request[0] = time.monotonic()
            if quota_cap is not None:
                spent = len(record["artifact"].get("attempts") or ())
                quota[rid] = {**(quota.get(rid) or {}), "rpd_remaining": max(0, quota_cap - spent)}
            row["seconds"] = round(discovery_clock() - session_started)
            row["calls"] = record["summary"].get("calls")
            bracket = next((a for a in record["summary"]["axes"] if a.get("axis") == axis), {})
            # Confirmed means the shortcut finished as a confirmation: converged within the calls
            # it needs (reachability, the old admitted size, the old refusal), not a search that a
            # refusal sent back to the full bracket.
            row["confirmed"] = bool(
                confirm
                and bracket.get("status") == "converged"
                and isinstance(row["calls"], int)
                and row["calls"] <= CONFIRM_MAX_CALLS
            )
            row["admitted"] = bracket.get("admitted")
            row["refused"] = bracket.get("refused")
            row["reason"] = record["summary"].get("reason")

    def start_remeasure(provider, due, cfg, rules, catalog, pause) -> None:
        """Re-measure now inside this drain, or (concurrent mode) after every provider is done."""
        if remeasure_workers > 1:
            deferred_remeasure[provider] = (due, cfg, rules, catalog)
        else:
            remeasure_routes_for_provider(due, provider, cfg, rules, catalog, pause)

    for provider in selected:
        rules = all_rules().get(provider)
        cfg = provider_cfgs.get(provider)
        if rules is None or cfg is None:
            report.observations.append(f"{provider}: no plugin or no config; skipped")
            continue
        if measure_plan and not session_slot_open(provider):
            for planned in measure_plan:
                if planned.partition("/")[0] == provider:
                    unmeasured_reason[planned] = (
                        "this run's time budget was spent before it reached the provider"
                    )
        measure_names = (
            {}
            if not session_slot_open(provider)
            else {
                key.partition("/")[2]: axis
                for key, axis in measure_plan.items()
                if key.partition("/")[0] == provider
            }
        )
        provider_routes = [r for r in routes if r.get("provider") == provider]
        # A daily run calls only providers with deferred routes, bounded early-check triggers or,
        # when `new_models` is set, a catalog that lists a model absent from the last snapshot.
        prior = (previous_state.get("catalogs") or {}).get(provider) or {}
        # An empty snapshot only counts when it was a complete listing, not a failed fetch.
        prior_models = prior.get("models")
        if not prior_models and prior.get("complete") is not True:
            prior_models = None
        has_work = (
            any(
                str(r.get("route_id")) in deferred
                or str(r.get("route_id")) in (early_rate_checks or set())
                for r in provider_routes
            )
            or any(key.startswith(f"{provider}/") for key in retry_candidate_keys or ())
            or bool(measure_names)
        )
        watch_new = bool(
            due_only
            and new_models
            and new_model_budget > 0
            and isinstance(prior_models, (list, tuple))
        )
        if due_only and not has_work and not watch_new:
            continue
        catalog = fetch_catalog(rules, cfg, session)
        fresh_names: set[str] | None = None
        if watch_new:
            known = {r[0] for r in prior_models if isinstance(r, (list, tuple)) and r}
            fresh_names = set() if catalog.error else set(catalog.models) - known
            if not has_work and not fresh_names:
                continue
        if measure_names and not catalog.error:
            # Already-found candidates the plan chose are visited like new models.
            fresh_names = (fresh_names or set()) | (set(measure_names) & set(catalog.models))
            if rules.catalog_is_complete:
                for gone in set(measure_names) - set(catalog.models):
                    unmeasured_reason[f"{provider}/{gone}"] = CATALOG_MISSING_NOTE
        if catalog.error:
            for planned in measure_plan:
                if planned.partition("/")[0] == provider:
                    unmeasured_reason[planned] = "the provider's model catalog failed to load"
            report.anomalies.append(
                Anomaly(provider, f"{provider}:catalog", "-", "inconclusive", catalog.error, False)
            )
        else:
            report.observations.append(f"{provider}: catalog lists {len(catalog.models)} models")
        ctx = rules.prepare(session) if rules.prepare and (not due_only or fresh_names) else {}
        if ctx and ctx.get("error"):
            report.observations.append(
                f"{provider}: free-evidence source unavailable: {ctx['error']}"
            )

        catalog_evidence = CatalogEvidence(
            provider,
            today.isoformat(),
            not catalog.error and rules.catalog_is_complete,
            tuple(
                (
                    model,
                    rules.chat_filter(model, record),
                    rules.free_evidence(model, record, ctx) if rules.free_evidence else False,
                    _context_limit(record),
                    positive_bound(
                        record,
                        (
                            "outputTokenLimit",
                            "max_output_tokens",
                            "max_completion_tokens",
                            "top_provider.max_completion_tokens",
                            "output_context_limit",
                        ),
                    ),
                    logical_identity(provider, model, rules, record, routes),
                )
                for model, record in catalog.models.items()
            ),
        )
        catalogs[provider] = asdict(catalog_evidence)

        def evidenced_candidate(
            model,
            record,
            score,
            proven_on,
            method,
            response=None,
            method_results=None,
            contended=False,
            *,
            provider=provider,
            rules=rules,
            cfg=cfg,
            ctx=ctx,
            catalog_evidence=catalog_evidence,
        ):
            candidate = _candidate(
                provider,
                model,
                record,
                score,
                rules,
                report.floor,
                incumbents,
                proven_on,
                method=method,
            )
            candidate.facts = (
                gather_facts(session, provider, model, record, candidate.links) or None
            )
            accounts = cfg.get("accounts") or []
            account_id = str(accounts[0].get("id") or "") if accounts else ""
            observations = (
                tuple(
                    LimitObservation(
                        metric, value, today.isoformat(), provider, account_id, scope=scope
                    )
                    for metric, value, scope in rules.limit_observations(response)
                    if value > 0
                )
                if response
                else ()
            )
            candidate.evidence = RouteEvidence(
                provider,
                model,
                account_id,
                proven_on,
                catalog_digest(catalog_evidence),
                catalog_evidence.complete,
                rules.free_evidence(model, record, ctx) is True if rules.free_evidence else False,
                candidate.context_limit,
                positive_bound(
                    record,
                    (
                        "outputTokenLimit",
                        "max_output_tokens",
                        "max_completion_tokens",
                        "top_provider.max_completion_tokens",
                        "output_context_limit",
                    ),
                ),
                logical_identity(provider, model, rules, record, routes),
                "proven",
                method,
                proven_on if method else None,
                observations,
                tuple(
                    (
                        m,
                        e.get("outcome", "inconclusive"),
                        e.get("first_byte_seconds"),
                        e.get("completion_seconds"),
                    )
                    for m, e in (method_results or {}).items()
                ),
                contended,
                model_digest=model_catalog_digest(catalog_evidence, model),
            ).to_dict()
            candidate.evidence_digest = candidate_digest(
                RouteEvidence.from_dict(candidate.evidence), candidate.lanes
            )
            if discovery_history:
                candidate.discovery = _discovery_history_summary(
                    provider,
                    model,
                    record,
                    rules,
                    cfg,
                    discovery_history,
                    (discovery_history_calls or {}).get(
                        _candidate_discovery_identity(provider, model, rules, cfg), 0
                    ),
                    discovery_successful_input_evidence or set(),
                )
            return candidate

        # --- configured-route health: one live route per upstream model -------------------------
        health: list[dict[str, Any]] = []
        seen_models: set[str] = set()
        seen_physical: set[tuple[str, str, str]] = set()
        health_routes = provider_routes if candidate_keys is None or route_ids else []
        for route in health_routes:
            rid = str(route["route_id"])
            if route_ids is not None and rid not in route_ids:
                continue
            model = str(route.get("upstream_model") or "")
            phys = (str(route.get("provider") or ""), str(route.get("account_id") or ""), model)
            if all(phys):
                if phys in seen_physical:
                    continue
                seen_physical.add(phys)
            # The health canary is a chat completion; a non-chat route (JEV, review/53 PR2) cannot
            # answer one, and on BeatAPI it would spend the account's single request window.
            if not route_speaks_chat(route):
                continue
            if route.get("rpd") == 0 or (
                route_ids is None
                and model in seen_models
                and rid not in (early_rate_checks or set())
            ):
                continue
            seen_models.add(model)
            scarce = route.get("rpd") is not None and 0 < float(route["rpd"]) <= SCARCE_RPD
            rid = str(route["route_id"])
            if due_only and rid not in deferred and rid not in (early_rate_checks or set()):
                continue
            if scarce and not due_only and route_ids is None:
                since = _days_since(route_checks.get(rid), today)
                if since is not None and since < SCARCE_CHECK_DAYS:
                    continue
            health.append({"route": route, "scarce": scarce})

        # --- candidates ------------------------------------------------------------------------
        candidates: list[tuple[str, Mapping[str, Any], float | None, bool]] = []
        configured_models = {str(r.get("upstream_model") or "") for r in provider_routes}
        configured_identities = {_identity(m, rules.free_suffix): m for m in configured_models if m}
        if (
            (not due_only or retry_candidate_keys or fresh_names)
            and not rules.observation_only
            and not catalog.error
        ):
            retry_models_seen: set[str] = set()
            auto_ignored: list[tuple[str, float]] = []
            explicit_keys = (retry_candidate_keys or set()) | (candidate_keys or set())

            def terminal_retry(
                model,
                record,
                reason,
                calls=0,
                _provider=provider,
                _cfg=cfg,
                _rules=rules,
            ):
                key = f"{_provider}/{model}"
                receipt_id = (discovery_receipt_ids or {}).get(key)
                if (
                    not discovery_enabled
                    or key not in ((retry_candidate_keys or set()) | (candidate_keys or set()))
                    or (not receipt_id and key not in (candidate_keys or set()))
                    or any(
                        row.get("session", {}).get("provider") == _provider
                        and row.get("session", {}).get("upstream_model") == model
                        for row in report.discovery_sessions
                    )
                ):
                    return
                report.discovery_sessions.append(
                    _terminal_discovery_session(
                        _provider,
                        model,
                        record,
                        _cfg,
                        _rules,
                        run_id=discovery_run_id or "local",
                        today=today,
                        receipt_id=receipt_id,
                        reason=reason,
                        calls=calls,
                    )
                )
                save_sessions()

            for model, record in sorted(catalog.models.items()):
                key = f"{provider}/{model}"
                if key in ((retry_candidate_keys or set()) | (candidate_keys or set())):
                    retry_models_seen.add(key)
                if candidate_keys is not None and key not in candidate_keys:
                    continue
                is_fresh = fresh_names is not None and model in fresh_names
                if (
                    retry_candidate_keys is not None
                    and key not in retry_candidate_keys
                    and not is_fresh
                ):
                    continue
                if fresh_names is not None and retry_candidate_keys is None and not is_fresh:
                    continue
                if model in configured_models:
                    terminal_retry(model, record, "route_already_configured")
                    continue
                if not rules.chat_filter(model, record):
                    terminal_retry(model, record, "unsupported_chat_route")
                    continue
                if decisions.is_ignored(provider, model, today):
                    terminal_retry(model, record, "route_ignored_by_maintainer")
                    continue
                alias_of = configured_identities.get(_identity(model, rules.free_suffix))
                if alias_of:
                    terminal_retry(model, record, "route_alias_already_configured")
                    continue  # the same model under another name is already configured
                context = _context_limit(record)
                if context is not None and context < min_context:
                    terminal_retry(model, record, "catalog_context_below_candidate_floor")
                    continue
                free = rules.free_evidence(model, record, ctx) if rules.free_evidence else False
                if free is False:
                    terminal_retry(model, record, "free_route_evidence_no_longer_eligible")
                    continue
                memory = canary_memory.get(f"{provider}/{model}")
                age = _days_since(memory.get("on") if memory else None, today)
                remembered = (
                    candidate_keys is None
                    and retry_candidate_keys is None
                    and model not in measure_names
                    and memory
                    and age is not None
                    and age < CANARY_MEMORY_DAYS
                    and not memory.get("discovery_pending")
                    and memory.get("verdict") in DEFINITIVE_VERDICTS
                    and (memory.get("verdict") != "proven" or memory.get("method"))
                )
                if remembered:
                    if memory.get("verdict") == "proven":
                        score = quality.score(
                            model, creator=rules.creator, free_suffix=rules.free_suffix, key=key
                        )
                        if key not in explicit_keys and _score_at_or_below(score, report.floor):
                            auto_ignored.append((model, score))
                            continue
                        report.candidates.append(
                            evidenced_candidate(
                                model,
                                record,
                                score,
                                memory["on"],
                                memory.get("method"),
                                method_results=memory.get("structured_results"),
                                contended=True,
                            )
                        )
                    continue
                free = rules.free_evidence(model, record, ctx) if rules.free_evidence else False
                if not free:
                    continue
                score = quality.score(
                    model, creator=rules.creator, free_suffix=rules.free_suffix, key=key
                )
                if key not in explicit_keys and _score_at_or_below(score, report.floor):
                    # Confirmed AA score at or under the weakest model our lanes run: nothing is
                    # probed or listed. The bar is recomputed each run, so it reappears if the
                    # bar or AA's score moves.
                    auto_ignored.append((model, score))
                    continue
                candidates.append(
                    (
                        model,
                        record,
                        score,
                        memory is not None and not memory.get("discovery_pending"),
                    )
                )
            if auto_ignored:
                shown = ", ".join(f"{m} ({sc:g})" for m, sc in auto_ignored[:5])
                more = f", +{len(auto_ignored) - 5} more" if len(auto_ignored) > 5 else ""
                note = (
                    f"{provider}: auto-ignored {len(auto_ignored)} model(s) scored at or below "
                    f"the quality bar ({report.floor:g}): {shown}{more}"
                )
                if note not in report.observations:
                    report.observations.append(note)
            for key in (retry_candidate_keys or set()) | (candidate_keys or set()):
                provider_prefix, separator, model = key.partition("/")
                if (
                    provider_prefix == provider
                    and separator
                    and model
                    and key not in retry_models_seen
                    and not catalog.error
                ):
                    terminal_retry(model, {}, "route_absent_from_current_catalog")
            # Never-tried first, then retries of inconclusive results; best-scored first within
            # each, unscored last. So a candidate that keeps failing cannot starve new ones.
            # The measurement plan ranks the already-found candidates (fewest tries first), and
            # a timed run adds them to the usual budget for newly listed models.
            plan_rank = {name: index for index, name in enumerate(measure_names)}
            canary_budget = CANARY_BUDGET_PER_PROVIDER + (len(measure_names) if timed else 0)
            candidates.sort(
                key=lambda c: (
                    plan_rank.get(c[0], len(plan_rank)),
                    c[3],
                    c[2] is None,
                    -(c[2] or 0),
                    c[0],
                )
            )
            if len(candidates) > canary_budget:
                report.observations.append(
                    f"{provider}: {len(candidates) - canary_budget} more free "
                    f"candidate(s) wait for later runs (budget {canary_budget}/run)"
                )
            ordered = candidates
            for waiting in ordered[canary_budget:]:
                unmeasured_reason[f"{provider}/{waiting[0]}"] = (
                    f"it waited behind other {provider} candidates "
                    f"(at most {canary_budget} are visited per run)"
                )
            candidates = candidates[:canary_budget]
            if fresh_names is not None:
                retries = [c for c in candidates if c[0] not in fresh_names]
                measured = [c for c in candidates if c[0] in measure_names]
                fresh = [c for c in candidates if c[0] in fresh_names and c[0] not in measure_names]
                fresh = fresh[: max(0, new_model_budget)]
                new_model_budget -= len(fresh)
                candidates = retries + measured + fresh
                # A new model this run could not afford to canary stays "new" for the next run.
                unserved = {
                    c[0] for c in ordered if c[0] in fresh_names and c[0] not in measure_names
                } - {c[0] for c in fresh}
                if unserved:
                    catalogs[provider]["models"] = tuple(
                        m for m in catalogs[provider]["models"] if m[0] not in unserved
                    )

        context_ready = bool(context_run) and not due_only and not context_run.get("abandoned")
        if context_ready:
            context_ready = any(
                (ready := context_run["readiness"].get(route["route_id"]) or {}).get("enabled")
                and ready.get("quota_scope")
                == f"{route['provider']}:{route['account_id']}:{route['upstream_model']}"
                for route in provider_routes
                if route.get("free") is True and route.get("rpd") != 0
            )
        provider_remeasure = [
            (rid, axis)
            for rid, axis in remeasure_due
            if rid in {str(r["route_id"]) for r in provider_routes}
        ]
        if not health and not candidates and not context_ready and not provider_remeasure:
            continue

        runner = (
            RateProbeRunner(
                apply=True,
                max_requests_total=3,
                max_requests_per_route=3,
                max_wall_seconds=900,
                session=session,
            )
            if rate_run_id or context_ready
            else None
        )

        def count_existing_request(rid, runner=runner):
            if runner is not None:
                runner.total_requests += 1
                runner.route_request_counts[rid] = runner.route_request_counts.get(rid, 0) + 1

        with control.paused(provider) as pause:
            quota = {k: dict(v) for k, v in control.route_quota(provider).items()}
            if pause.contended:
                report.observations.append(
                    f"{provider}: probes ran without a drained dispatch pause; capacity signals "
                    "may reflect production traffic"
                )
            first_probe = True
            cooldown = rules.canary_interval_seconds

            def verify(
                model: str,
                key: str,
                route: Mapping[str, Any] | None = None,
                *,
                quota=quota,
                rules=rules,
                cfg=cfg,
                provider=provider,
            ):
                def before_attempt():
                    nonlocal first_probe
                    if route is not None:
                        rid = str(route["route_id"])
                        remaining = (quota.get(rid) or {}).get("rpd_remaining")
                        if route.get("rpd") is not None and 0 < float(route["rpd"]) <= SCARCE_RPD:
                            if remaining is None or remaining <= 0:
                                deferred[rid] = str((quota.get(rid) or {}).get("rpd_resets_at", ""))
                                return False
                    if not first_probe and rules.canary_interval_seconds:
                        sleep(rules.canary_interval_seconds)
                    pause.renew()  # renew AFTER spacing, immediately before the request
                    first_probe = False
                    if route is not None:
                        try:
                            control.reserve(rid)
                        except DispatchPauseError as exc:
                            report.observations.append(
                                f"{rid}: dispatch ledger unavailable ({exc}); not checked this run"
                            )
                            return False
                        report.rate_attempted_routes.add(rid)
                        if remaining is not None:
                            quota[rid] = {**quota[rid], "rpd_remaining": remaining - 1}
                    count_existing_request(str(route["route_id"]) if route else model)
                    return True

                evidence = structured_canary_fn(
                    rules,
                    cfg,
                    model,
                    key,
                    session,
                    before_attempt=before_attempt,
                    methods=limits.get("structured_output_methods") or {},
                    renew_pause=pause.renew,
                )
                working = [
                    m for m in STRUCTURED_METHODS if evidence.get(m, {}).get("outcome") == "valid"
                ]
                report.observations.append(f"{provider}/{model}: structured output {evidence}")
                if any(
                    e.get("completion_seconds", 0) >= CANARY_TIMEOUT_SECONDS
                    for e in evidence.values()
                ):
                    report.observations.append(
                        f"{provider}/{model}: canary reached the Worker response ceiling; "
                        "task usability is unverified"
                    )
                return (working[0] if working else None), evidence

            for item in health:
                pause.renew()
                route = item["route"]
                rid = str(route["route_id"])
                model = str(route["upstream_model"])
                if item["scarce"] and (
                    (quota.get(rid) or {}).get("rpd_remaining") is None
                    or (quota.get(rid) or {}).get("rpd_remaining") <= 0
                ):
                    deferred[rid] = str((quota.get(rid) or {}).get("rpd_resets_at", ""))
                    report.observations.append(
                        f"{rid}: daily quota unavailable or spent; check deferred to reset"
                    )
                    continue
                api_key = account_key(cfg, route.get("account_id"))
                if not api_key:
                    report.observations.append(f"{rid}: no API key for its account; not checked")
                    continue
                if not first_probe and rules.canary_interval_seconds:
                    sleep(rules.canary_interval_seconds)
                pause.renew()
                first_probe = False
                try:
                    control.reserve(rid)
                except DispatchPauseError as exc:
                    # No reservation means no request: skip this route, keep the rest of the run.
                    report.observations.append(
                        f"{rid}: dispatch ledger unavailable ({exc}); not checked this run"
                    )
                    continue
                report.rate_attempted_routes.add(rid)
                count_existing_request(rid)
                response = canary_fn(rules, cfg, model, api_key, session)
                result = classify(response, rules)
                rechecked_routes.add(rid)
                route_verdicts[rid] = result.verdict
                if rate_run_id and not pause.contended and result.verdict == "proven":
                    # Duplicate physical model/account routes share capacity; assigning the
                    # header to both would turn one account ceiling into independent budgets.
                    siblings = [
                        r
                        for r in provider_routes
                        if r.get("upstream_model") == model
                        and r.get("account_id") == route.get("account_id")
                    ]
                    for metric, value, scope in rules.limit_observations(response):
                        if value == 0:
                            report.anomalies.append(
                                Anomaly(
                                    provider,
                                    rid,
                                    model,
                                    "rate_limit_zero",
                                    f"{metric}: observed zero; no scalar change",
                                    False,
                                )
                            )
                            continue
                        if len(siblings) == 1 and scope == "route":
                            report.rate_observations.append(
                                LimitObservation(
                                    metric,
                                    value,
                                    (rate_now or datetime.now(UTC)).isoformat(),
                                    provider,
                                    route["account_id"],
                                    rid,
                                    scope,
                                    run_id=rate_run_id,
                                )
                            )
                if (quota.get(rid) or {}).get("rpd_remaining") is not None:
                    quota[rid]["rpd_remaining"] -= 1
                deferred.pop(rid, None)
                if item["scarce"] and result.verdict == "quota_exhausted":
                    deferred[rid] = str((quota.get(rid) or {}).get("rpd_resets_at", ""))
                if result.verdict == "proven":
                    method, evidence = verify(model, api_key, route)
                    if item["scarce"] and any(e.get("status") == 429 for e in evidence.values()):
                        deferred[rid] = str((quota.get(rid) or {}).get("rpd_resets_at", ""))
                    if evidence:
                        previous = structured_checks.get(rid) or {}
                        structured_checks[rid] = {
                            "on": today.isoformat(),
                            "method": method or previous.get("method"),
                            "results": {**(previous.get("results") or {}), **evidence},
                        }
                    configured = resolved_method(route, routes, provider_cfgs)
                    outcome = evidence.get(configured, {}).get("outcome")
                    if outcome in {"empty", "invalid", "rejected"}:
                        anomaly = Anomaly(
                            provider,
                            rid,
                            model,
                            "structured_output_invalid",
                            f"structured_output_invalid: {configured} ({outcome}); "
                            f"verified alternative: {method}",
                            False,
                            lane_usage=lane_usage(route, lanes, routes),
                            observed_on=today.isoformat(),
                            config_digest=digest(route),
                            contended=pause.contended,
                            alternative_method=method if method and method != configured else None,
                        )
                        anomaly.new = anomaly.key not in known_anomalies
                        acknowledged = decisions.acknowledgement(provider, model, anomaly.verdict)
                        if acknowledged:
                            report.observations.append(
                                f"{rid}: {anomaly.reason} -- acknowledged: {acknowledged['reason']}"
                            )
                        else:
                            report.anomalies.append(anomaly)
                route_checks[rid] = today.isoformat()
                absent = (
                    not catalog.error and rules.catalog_is_complete and model not in catalog.models
                )
                _record_health(
                    report,
                    Decisions() if route_ids is not None else decisions,
                    provider,
                    rid,
                    model,
                    result,
                    absent,
                    known_anomalies,
                    usage=lane_usage(route, lanes, routes),
                    observed_on=today.isoformat(),
                    config_digest=digest(route),
                    contended=pause.contended,
                )
            api_key = account_key(cfg)
            if not api_key:
                report.observations.append(f"{provider}: no API key; candidates not checked")
                if provider_remeasure:
                    start_remeasure(provider, provider_remeasure, cfg, rules, catalog, pause)
                continue
            quota_waits: dict[str, int] = {}
            resume_queue: list[dict[str, Any]] = []

            def run_session(
                candidate,
                record,
                selected_axes,
                automatic_candidate,
                *,
                first=True,
                provider=provider,
                rules=rules,
                cfg=cfg,
                quota_waits=quota_waits,
                resume_queue=resume_queue,
                provider_routes=provider_routes,
            ):
                """One size-search session; a 429 without Retry-After is queued for a retry."""
                model = candidate.model
                try:
                    identity = _candidate_discovery_identity(provider, model, rules, cfg)
                    session_record = _discover_candidate_caps(
                        candidate,
                        record,
                        provider_cfg=cfg,
                        rules=rules,
                        pause=pause,
                        session=session,
                        today=today,
                        run_id=discovery_run_id,
                        receipt_id=(discovery_receipt_ids or {}).get(
                            candidate.key, discovery_receipt_id
                        ),
                        history=_history_with_run_sessions(
                            discovery_history, report.discovery_sessions, identity
                        ),
                        shared_budget=discovery_shared_budget,
                        selected_axes=selected_axes,
                        sleep=sleep,
                        deadline=(run_started + discovery_time_budget_seconds if timed else None),
                        fresh_run_budget=timed,
                        token_budget=(budget := provider_token_budget(provider_routes)),
                        token_ledger=ledger_for(
                            provider, ((cfg.get("accounts") or [{}])[0]).get("id"), budget
                        ),
                    )
                    carried = carried_discovery.get(candidate.key) or {}
                    if carried.get("identity") not in (None, identity):
                        carried = {}  # another account or endpoint: its bounds do not transfer
                    candidate.discovery = _merge_discovery(
                        candidate.discovery or carried,
                        {**session_record["summary"], "identity": identity},
                    )
                    report.discovery_sessions.append(session_record["artifact"])
                    save_sessions()
                    if automatic_candidate and first:
                        memory_row = canary_memory.setdefault(f"{provider}/{model}", {})
                        attempts = int(memory_row.get("measure_attempts") or 0) + 1
                        memory_row["measure_attempts"] = attempts
                        candidate.discovery["auto_attempts"] = attempts
                    elif automatic_candidate:
                        candidate.discovery["auto_attempts"] = int(
                            (canary_memory.get(candidate.key) or {}).get("measure_attempts") or 0
                        )
                    if timed and _ended_on_unpaced_429(session_record["artifact"]):
                        _schedule_quota_retry(
                            candidate,
                            record,
                            selected_axes,
                            automatic_candidate,
                            quota_waits,
                            resume_queue,
                            session_record["artifact"],
                        )
                except Exception as exc:
                    # Discovery is advisory; preserve the proven reachability result.
                    candidate.discovery = {
                        "retryable": False,
                        "reason": "discovery_stopped_safely",
                        "detail": f"Search stopped safely ({type(exc).__name__}).",
                        "axes": [],
                        "calls": 1 + len((candidate.evidence or {}).get("methods") or ()),
                        "input_tokens": 0,
                        "output_tokens": 0,
                    }

            def _schedule_quota_retry(
                candidate,
                record,
                selected_axes,
                automatic_candidate,
                quota_waits,
                resume_queue,
                artifact,
            ):
                """Back off after an unpaced 429; give up after one that follows the 10-min wait.

                A session whose halved retry was also refused, repeated after
                `QUOTA_SPENT_AFTER_WAITS` waits, means a spent quota that waiting will not clear.
                """
                waited = quota_waits.get(candidate.key, 0)
                last_wait = _quota_wait_seconds(waited - 1) if waited else 0
                if (
                    last_wait >= QUOTA_BACKOFF_MAX_SECONDS
                    or (waited >= QUOTA_SPENT_AFTER_WAITS and _refused_even_when_halved(artifact))
                    or (waited >= QUOTA_WAITS_WITH_ADMISSION and _admitted_then_refused(artifact))
                ):
                    candidate.discovery["quota_gave_up"] = True
                    candidate.discovery["quota_waits"] = waited
                    return
                wait = _quota_wait_seconds(waited)
                quota_waits[candidate.key] = waited + 1
                candidate.discovery["quota_waits"] = waited + 1
                resume_queue.append(
                    {
                        "candidate": candidate,
                        "record": record,
                        "axes": selected_axes,
                        "automatic": automatic_candidate,
                        "ready_at": discovery_clock() + wait,
                    }
                )

            for model, record, score, _retry in candidates:
                pause.renew()
                if not first_probe and rules.canary_interval_seconds:
                    sleep(rules.canary_interval_seconds)
                pause.renew()
                first_probe = False
                # `/apply` re-checks the routes the maintainer ticked while production shares the
                # provider (no drain), so a 429 or timeout there is expected. Each re-check gets a
                # couple of spaced retries; scheduled runs keep one attempt.
                waits = (
                    APPLY_RECHECK_WAITS_SECONDS
                    if candidate_keys is not None
                    else PLANNED_CANARY_WAITS_SECONDS
                    if model in measure_names
                    else ()
                )
                for attempt in range(len(waits) + 1):
                    if attempt:
                        pause.renew()
                        sleep(waits[attempt - 1])
                        pause.renew()
                    count_existing_request(model)
                    response = canary_fn(rules, cfg, model, api_key or "", session)
                    result = classify(response, rules)
                    method, _evidence = None, {}
                    if result.verdict == "proven":
                        method, _evidence = verify(model, api_key or "")
                        if method is None:
                            result = Classification(
                                "inconclusive", result.status, "JSON not verified"
                            )
                    if result.verdict in DEFINITIVE_VERDICTS:
                        break
                if candidate_keys and result.verdict != "proven" and _rate_limited(result):
                    # Still rate-limited after the retries: the catalog (just fetched) lists the
                    # model as free and the key reached the provider, so the route is answerable.
                    # `/apply` may then rely on the maintainer-reviewed stored proof (plan_apply
                    # bounds its age and re-compares every catalog value).
                    report.candidates.append(
                        evidenced_candidate(
                            model, record, score, today.isoformat(), None, None, {}, True
                        )
                    )
                    busy = report.candidates[-1]
                    busy.evidence = {**busy.evidence, "verdict": RATE_LIMITED_VERDICT}
                    busy.evidence_digest = candidate_digest(
                        RouteEvidence.from_dict(busy.evidence), busy.lanes
                    )
                    report.observations.append(
                        f"{provider}/{model}: free-marked but {result.verdict} ({result.reason})"
                    )
                    continue
                discovery_pending_on = memory.get("discovery_pending_on") if memory else None
                prior_attempts = (canary_memory.get(f"{provider}/{model}") or {}).get(
                    "measure_attempts"
                )
                canary_memory[f"{provider}/{model}"] = {
                    "verdict": result.verdict,
                    "on": today.isoformat(),
                    "method": method,
                    "structured_results": _evidence,
                }
                if prior_attempts:
                    # The daily health check rewrites this row; the try counter must survive it,
                    # or every model reads "try 2 of 4" forever and never spends its budget.
                    canary_memory[f"{provider}/{model}"]["measure_attempts"] = prior_attempts
                if result.verdict != "proven":
                    # Report-safe note and status (never a body): why a route stays inconclusive.
                    canary_memory[f"{provider}/{model}"]["reason"] = result.reason
                    canary_memory[f"{provider}/{model}"]["status"] = result.status
                if discovery_pending_on:
                    canary_memory[f"{provider}/{model}"]["discovery_pending_on"] = (
                        discovery_pending_on
                    )
                if result.verdict == "proven":
                    report.candidates.append(
                        evidenced_candidate(
                            model,
                            record,
                            score,
                            today.isoformat(),
                            method,
                            response,
                            _evidence,
                            pause.contended,
                        )
                    )
                    candidate = report.candidates[-1]
                    if discovery_enabled and not pause.contended and session_slot_open(provider):
                        discovery_floor = report.floor
                        identity = _candidate_discovery_identity(provider, model, rules, cfg)
                        receipt_id = (discovery_receipt_ids or {}).get(
                            candidate.key, discovery_receipt_id
                        )
                        automatic_candidate = (
                            discovery_automatic
                            and receipt_id is None
                            and candidate.key not in (retry_candidate_keys or set())
                        )
                        already_discovered = (
                            automatic_candidate
                            and identity in (discovery_history_calls or {})
                            and model not in measure_names
                        )
                        if already_discovered:
                            if not candidate.discovery:
                                candidate.discovery = {
                                    "retryable": False,
                                    "reason": "automatic_discovery_already_recorded",
                                    "detail": (
                                        "Authenticated discovery history already exists; use the "
                                        "reviewed test-again choice to spend another session."
                                    ),
                                    "axes": [],
                                    "calls": 0,
                                    "input_tokens": 0,
                                    "output_tokens": 0,
                                }
                        elif automatic_candidate and _below_floor(candidate, discovery_floor):
                            candidate.discovery = {
                                "retryable": False,
                                "reason": "below_automatic_quality_floor",
                                "detail": (
                                    "Automatic discovery skips a model AA scores at or below "
                                    "the weakest AA-scored model our lanes run."
                                ),
                                "axes": [],
                                "calls": 1 + len((candidate.evidence or {}).get("methods") or ()),
                                "input_tokens": 0,
                                "output_tokens": 0,
                            }
                        else:
                            selected_axes = (
                                (measure_names[model],)
                                if model in measure_names
                                else ("input",)
                                if automatic_candidate
                                else (discovery_axis,)
                                if discovery_axis != "all"
                                else None
                            )
                            run_session(candidate, record, selected_axes, automatic_candidate)
                    elif discovery_automatic:
                        receipt_id = (discovery_receipt_ids or {}).get(
                            candidate.key, discovery_receipt_id
                        )
                        identity = _candidate_discovery_identity(provider, model, rules, cfg)
                        discovery_floor = report.floor
                        if (
                            receipt_id is None
                            and candidate.key not in (retry_candidate_keys or set())
                            and (
                                identity not in (discovery_history_calls or {})
                                or model in measure_names
                            )
                            and not _below_floor(candidate, discovery_floor)
                        ):
                            canary_memory[f"{provider}/{model}"]["discovery_pending"] = True
                            canary_memory[f"{provider}/{model}"].setdefault(
                                "discovery_pending_on", today.isoformat()
                            )
                            candidate.discovery = {
                                "retryable": False,
                                "reason": (
                                    "automatic_discovery_deferred_pause_contended"
                                    if pause.contended
                                    else "automatic_discovery_deferred_run_budget"
                                ),
                                "detail": (
                                    f"Reachability and quality passed, but {provider} still had "
                                    "requests in flight after the drain wait, so nothing was "
                                    "measured; the next daily run tries again."
                                    if pause.contended
                                    else "Reachability and quality passed, but this run's "
                                    "discovery time budget was already spent; the next daily "
                                    "run measures it."
                                ),
                                "axes": [],
                                "calls": 1 + len((candidate.evidence or {}).get("methods") or ()),
                                "input_tokens": 0,
                                "output_tokens": 0,
                            }
                        elif (
                            receipt_id is None
                            and candidate.key not in (retry_candidate_keys or set())
                            and _below_floor(candidate, discovery_floor)
                        ):
                            candidate.discovery = {
                                "retryable": False,
                                "reason": "below_automatic_quality_floor",
                                "detail": (
                                    "Automatic discovery skips a model AA scores at or below "
                                    "the weakest AA-scored model our lanes run."
                                ),
                                "axes": [],
                                "calls": 1 + len((candidate.evidence or {}).get("methods") or ()),
                                "input_tokens": 0,
                                "output_tokens": 0,
                            }
                else:
                    terminal_retry(
                        model,
                        record,
                        "reachability_not_proven",
                        1 + len((_evidence or {}).get("methods") or ()),
                    )
                    report.observations.append(
                        f"{provider}/{model}: free-marked but {result.verdict} ({result.reason})"
                    )

            # Candidates whose size search hit a 429 wait out their backoff here, after the other
            # candidates of this provider have had their turn.
            while resume_queue and timed:
                resume_queue.sort(key=lambda row: row["ready_at"])
                entry = resume_queue.pop(0)
                until = entry["ready_at"]
                if until + MIN_SESSION_SECONDS > run_started + (discovery_time_budget_seconds or 0):
                    continue
                try:
                    while discovery_clock() < until:
                        pause.renew()
                        sleep(max(0.0, min(30, until - discovery_clock())))
                except Exception:
                    break
                run_session(
                    entry["candidate"],
                    entry["record"],
                    entry["axes"],
                    entry["automatic"],
                    first=False,
                )

            if provider_remeasure:
                start_remeasure(provider, provider_remeasure, cfg, rules, catalog, pause)

            if runner is not None and not pause.contended:
                eligible = {o.route_id for o in report.rate_observations if o.provider == provider}
                # Unknown header scope cannot justify spending additional provider quota. Use
                # only an already-successful physical route with an explicitly configured pace.
                compiled = {r["route_id"]: r for r in load_route_catalog()}
                for route in provider_routes:
                    rid = route["route_id"]
                    if rid not in eligible or rid not in compiled or not route.get("rpm"):
                        continue
                    pace = min(float(route["rpm"]), float(cfg.get("rpm") or route["rpm"]), 1.0)
                    if pace <= 0:
                        continue
                    spacing = max(rules.canary_interval_seconds, 60 / pace)

                    def before_sample(
                        runner=runner,
                        spacing=spacing,
                        rid=rid,
                        route=route,
                        quota=quota,
                        pause=pause,
                    ):
                        nonlocal first_probe, cooldown
                        # Reserve room for control calls, a bounded request and the final
                        # cooldown. Recheck after control I/O before any provider request.
                        needed = (spacing if not first_probe else 0) + 55 + spacing
                        if time.monotonic() - runner.start_time + needed >= 900:
                            raise ProbeBudgetExceeded("maintenance time including cooldown spent")
                        runner.check_budgets(rid)
                        remaining = (quota.get(rid) or {}).get("rpd_remaining")
                        if route.get("rpd") is not None and 0 < float(route["rpd"]) <= SCARCE_RPD:
                            if remaining is None or remaining <= 0:
                                raise ProbeBudgetExceeded("scarce daily quota unavailable")
                        if not first_probe:
                            sleep(spacing)
                        pause.renew()
                        try:
                            control.reserve(rid)
                        except DispatchPauseError as exc:
                            raise ProbeBudgetExceeded(
                                f"dispatch ledger unavailable ({exc})"
                            ) from exc
                        report.rate_attempted_routes.add(rid)
                        if remaining is not None:
                            quota[rid]["rpd_remaining"] -= 1
                        left = 900 - (time.monotonic() - runner.start_time) - spacing
                        if left <= 0:
                            raise ProbeBudgetExceeded("maintenance time spent during reservation")
                        runner.request_timeout_seconds = min(15, left)
                        cooldown = max(cooldown, spacing)
                        first_probe = False

                    def capture_sample(
                        sample, rules=rules, provider=provider, route=route, rid=rid
                    ):
                        response = Response(
                            status=sample.get("status"), headers=sample.get("headers") or {}
                        )
                        for metric, value, scope in rules.limit_observations(response):
                            if value == 0:
                                report.observations.append(f"{rid}/{metric}: observed zero")
                            elif scope == "route":
                                report.rate_observations.append(
                                    LimitObservation(
                                        metric,
                                        value,
                                        (rate_now or datetime.now(UTC)).isoformat(),
                                        provider,
                                        route["account_id"],
                                        rid,
                                        scope,
                                        run_id=rate_run_id,
                                    )
                                )

                    runner.before_request = before_sample
                    try:
                        runner.check_budgets(rid)
                        sample = run_phase_0(runner, compiled[rid])
                        capture_sample(sample)
                        if sample.get("status") == 200:
                            run_phase_1(
                                runner, compiled[rid], max_samples=1, on_response=capture_sample
                            )
                    except (ProbeBudgetExceeded, RouteBudgetExceeded):
                        report.observations.append(f"{provider}: optional rate sampling deferred")
                    # One provider-wide allowance, not three requests for each route.
                    break

            if context_ready:
                _measure_context_routes(
                    report,
                    context_run,
                    provider_routes,
                    cfg,
                    rules,
                    runner,
                    pause,
                    control,
                    session,
                    sleep=sleep,
                    cooldown=cooldown,
                )
                if report.context_attempted_routes:
                    first_probe = False

            # Unconfigured candidates have no route ledger entry. Keep the account paused until
            # its final probe's window has cleared, so resumed dispatch does not hit that window.
            if not first_probe and cooldown:
                sleep(cooldown)
                pause.renew()

        if pause.contended:
            report.rate_observations[:] = [
                o for o in report.rate_observations if o.provider != provider
            ]
            report.context_observations[:] = [
                o for o in report.context_observations if o.provider != provider
            ]
            if context_run:
                from citypods.provider_catalog.limits import context_history_states

                context_run["states"] = context_history_states(
                    [*context_run["history"], *report.context_observations], now=datetime.now(UTC)
                )

    if deferred_remeasure:
        # Providers have independent quotas and each runs in its own dispatch pause, so their
        # re-measurements overlap. Routes of one provider stay sequential (they share its quota).
        order = {key: i for i, key in enumerate(remeasure_due)}

        def remeasure_provider(item) -> None:
            provider, (due, cfg, rules, catalog) = item
            http = remeasure_session_factory() if remeasure_session_factory else None
            try:
                with control.paused(provider) as pause:
                    remeasure_routes_for_provider(due, provider, cfg, rules, catalog, pause, http)
            except Exception as exc:  # advisory: one provider never stops the others
                report.observations.append(
                    f"{provider}: configured-route re-measurement stopped safely "
                    f"({type(exc).__name__})"
                )

        with ThreadPoolExecutor(
            max_workers=min(remeasure_workers, len(deferred_remeasure))
        ) as pool:
            list(pool.map(remeasure_provider, deferred_remeasure.items()))
        report.remeasure_sessions.sort(
            key=lambda r: order.get((r.get("route_id"), r.get("axis")), len(order))
        )
    if remeasure_daily_rpd_share is not None and remeasure_due:
        ran = [s for s in report.remeasure_sessions if s.get("ran")]
        report.observations.append(
            f"daily re-measure: {len(ran)} axis/axes, {sum(daily_used_provider.values())} provider "
            f"requests (at most {remeasure_daily_rpd_share:.0%} of a daily limit per provider)"
        )

    # Forget canary memory that has aged out so the state marker stays bounded.
    canary_memory = {
        key: value
        for key, value in canary_memory.items()
        if (_days_since(value.get("on"), today) or 0) < CANARY_MEMORY_DAYS
    }
    if due_only:
        _merge_into_last_full(
            report,
            previous_state.get("last_full") or {},
            rechecked_routes,
            decisions=decisions,
            today=today,
        )
    elif context_run is None:
        previous = Report()
        _merge_into_last_full(
            previous,
            {"context_changes": (previous_state.get("last_full") or {}).get("context_changes")},
            set(),
        )
        report.context_changes = previous.context_changes
    _refresh_aa_scores(report, quality, incumbents, candidate_keys or set())
    share_sibling_limits(report, limits)
    _note_unmeasured(
        report,
        unmeasured_reason,
        set(measure_plan),
        bool(due_only and measure_pending and discovery_automatic),
    )
    report.state = {
        "version": 3,
        "quality": quality_memory,
        "catalogs": catalogs,
        "structured_checks": {
            rid: evidence
            for rid, evidence in structured_checks.items()
            if any(r.get("route_id") == rid for r in routes)
        },
        "canaries": canary_memory,
        **(
            {
                "remeasure_daily": {
                    "date": today.isoformat(),
                    "route": dict(daily_used_route),
                    "provider": dict(daily_used_provider),
                }
            }
            if remeasure_daily_rpd_share is not None
            else {"remeasure_daily": dict(same_day_daily)}
            if same_day_daily is not None
            else {}
        ),
        "route_checks": route_checks,
        "deferred": deferred,
        "anomalies": sorted(a.key for a in report.anomalies),
        "last_full": {
            "candidates": [asdict(c) for c in report.candidates],
            "anomalies": [asdict(a) for a in report.anomalies],
            "observations": list(report.observations),
            "context_changes": list(report.context_changes),
        },
    }
    if context_run:
        report.state["context_v1"] = {
            "version": 1,
            "rotation": context_run.get("rotation", {}),
            "statuses": {
                f"{key[0]}/{key[1]}": value.status
                for key, value in context_run.get("states", {}).items()
            },
        }
        report.context_states = list(context_run.get("states", {}).values())
    elif previous_state.get("context_v1"):
        report.state["context_v1"] = previous_state["context_v1"]
    return report


def _merge_into_last_full(
    report: Report,
    last_full: Mapping[str, Any],
    rechecked_routes: set[str],
    *,
    decisions: Decisions | None = None,
    today: date | None = None,
) -> None:
    """A due-only run re-checks a few deferred routes; everything else carries over unchanged.

    Anomalies for routes this run re-checked are replaced by this run's result; candidates and
    observations from the last full run are kept, so the issue never loses them.
    """
    from citypods.provider_catalog.limits import RateChange

    report.rate_changes = [RateChange(**v) for v in last_full.get("rate_changes") or []]
    from citypods.provider_catalog.apply import parse_context_choice
    from citypods.provider_catalog.limits import context_choice

    report.context_changes = []
    values = last_full.get("context_changes")
    for value in values[:128] if isinstance(values, list) else ():
        try:
            report.context_changes.append(parse_context_choice(context_choice(value)))
        except (TypeError, ValueError):
            continue  # editable advisory state cannot break a scheduled scan or supply proof
    rechecked = {a.route_id for a in report.anomalies} | rechecked_routes
    carried = [
        Anomaly(
            **{
                **a,
                "new": False,
                "lane_usage": tuple(
                    (lane, tuple(alts)) for lane, alts in a.get("lane_usage") or ()
                ),
            }
        )
        for a in last_full.get("anomalies") or []
        if a.get("route_id") not in rechecked
    ]
    candidates = [
        Candidate(
            **{
                **c,
                "links": tuple(map(tuple, c["links"])),
                "lanes": tuple(c["lanes"]),
                "other_lanes": tuple(map(tuple, c.get("other_lanes") or ())),
            }
        )
        for c in last_full.get("candidates") or []
        if c.get("structured_output_method")
        # Re-judged against this run's bar: a model AA scores at or under it is auto-ignored.
        and not _score_at_or_below(c.get("score"), report.floor)
    ]
    if decisions is not None and today is not None:
        # A maintainer decision made after the row was found (the weekly run that would have
        # rebuilt it may have aborted) retires it; otherwise it waits forever for a test the
        # candidate loop skips by design.
        retired = [c for c in candidates if decisions.is_ignored(c.provider, c.model, today)]
        if retired:
            candidates = [c for c in candidates if c not in retired]
            report.observations.append(
                f"{len(retired)} carried candidate(s) dropped: ignored by maintainer decision "
                f"({', '.join(sorted(c.key for c in retired)[:8])})"
            )
    report.anomalies = carried + report.anomalies
    current_candidates = report.candidates
    current_keys = {candidate.key for candidate in current_candidates}
    report.candidates = [candidate for candidate in candidates if candidate.key not in current_keys]
    report.candidates.extend(current_candidates)
    report.observations = list(last_full.get("observations") or []) + report.observations


QUOTA_BACKOFF_START_SECONDS = 30
QUOTA_BACKOFF_MAX_SECONDS = 600


def _quota_wait_seconds(step: int) -> int:
    """Wait before retry number `step` + 1 after a 429: 30 s, doubling, capped at 10 minutes."""
    return min(QUOTA_BACKOFF_MAX_SECONDS, QUOTA_BACKOFF_START_SECONDS * 2 ** max(0, step))


QUOTA_SPENT_AFTER_WAITS = 3


def _refused_even_when_halved(artifact: Mapping[str, Any]) -> bool:
    """The last two answers were both 429s, the second to a smaller input than the first."""
    rows = [
        (a.get("request") or {}, a.get("observation") or {}) for a in artifact.get("attempts") or []
    ][-2:]
    return (
        len(rows) == 2
        and all(obs.get("outcome") == "quota" for _, obs in rows)
        and (rows[1][0].get("target") or 0) < (rows[0][0].get("target") or 0)
    )


# A session that already holds a verified admission and is then refused with a 429 has found the
# provider's rate window, not a bug: one spaced retry is enough. The old 7 identical ~500k-token
# retries spent ~45 minutes a day and starved every other candidate in the run.
QUOTA_WAITS_WITH_ADMISSION = 1


def _admitted_then_refused(artifact: Mapping[str, Any]) -> bool:
    """An input probe was admitted and verified, and the session still ended on a 429."""
    obs = [(a.get("observation") or {}) for a in artifact.get("attempts") or []]
    return (
        bool(obs)
        and obs[-1].get("outcome") == "quota"
        and any(o.get("outcome") == "admitted" and o.get("verified") for o in obs)
    )


def _ended_on_unpaced_429(artifact: Mapping[str, Any]) -> bool:
    """The session's last provider answer was a 429 that did not say how long to wait."""
    attempts = artifact.get("attempts") or []
    last = (attempts[-1].get("observation") if attempts else None) or {}
    return last.get("outcome") == "quota" and not last.get("retry_after_seconds")


def _physical_verdict(route, routes, verdicts):
    """This run's health verdict for the route, or for an alias on the same account and model."""
    if route["route_id"] in verdicts:
        return verdicts[route["route_id"]]
    for other in routes:
        if (
            other.get("route_id") in verdicts
            and other.get("provider") == route.get("provider")
            and str(other.get("account_id")) == str(route.get("account_id"))
            and other.get("upstream_model") == route.get("upstream_model")
        ):
            return verdicts[other["route_id"]]
    return None


def _history_with_run_sessions(history, sessions, identity=None):
    """Authenticated history plus what this run's earlier sessions measured for the same route.

    A session that ended on a 429 resumes from its own bounds instead of probing from scratch.
    """
    from citypods.provider_catalog.discovery import DiscoveryObservation

    rows = list(history or ())
    for artifact in sessions:
        if identity is not None and (artifact.get("session") or {}).get("identity") != identity:
            continue
        for attempt in artifact.get("attempts") or []:
            if attempt.get("observation"):
                rows.append(DiscoveryObservation.from_dict(attempt["observation"]))
    return rows


def _note_unmeasured(report, reasons, planned, daily) -> None:
    """Record, per candidate, why this run did not measure it; clear notes that no longer hold."""
    measured = set()
    for row in report.discovery_sessions:
        meta = row.get("session") or {}
        measured.add(f"{meta.get('provider')}/{meta.get('upstream_model')}")
    for candidate in report.candidates:
        if candidate.key in measured or candidate.discovery:
            candidate.measure_note = None
        elif candidate.key in reasons:
            candidate.measure_note = reasons[candidate.key]
        elif daily and candidate.key in planned:
            candidate.measure_note = "it was planned but this run ended before its turn"
        elif daily:
            candidate.measure_note = "it was not in this run's measurement plan"


def _hf_repo_name(facts: Mapping[str, str] | None) -> str | None:
    card = (facts or {}).get("card") or ""
    prefix = "https://huggingface.co/"
    return card.removeprefix(prefix).rsplit("/", 1)[-1] if card.startswith(prefix) else None


def _refresh_aa_scores(report, quality, incumbents, explicit_keys) -> None:
    """Re-score every listed candidate against this run's AA data and accepted matches.

    A carried candidate keeps the score it had when it was last evaluated; an accepted match or
    a better AA listing would otherwise wait for its next canary. Newly scored ones get their
    lane suggestions and evidence digest recomputed; unscored ones get the closest AA names.
    """
    if quality.error:
        return
    rules_by_provider = all_rules()
    kept, dropped = [], []
    for candidate in report.candidates:
        rules = rules_by_provider.get(candidate.provider)
        if rules is None:
            kept.append(candidate)
            continue
        hf_name = _hf_repo_name(candidate.facts)
        score = quality.score(
            candidate.model,
            creator=rules.creator,
            free_suffix=rules.free_suffix,
            key=candidate.key,
            hf_name=hf_name,
        )
        candidate.aa_matches = None
        if score is None:
            candidate.aa_matches = (
                quality.near_misses(
                    candidate.model,
                    creator=rules.creator,
                    free_suffix=rules.free_suffix,
                    hf_name=hf_name,
                )
                or None
            )
        elif score != candidate.score:
            candidate.score = score
            candidate.below_floor = None if report.floor is None else score < report.floor
            candidate.lanes = suggest_lanes(score, incumbents)
            candidate.other_lanes = other_lanes(score, incumbents)
            if candidate.evidence:
                candidate.evidence_digest = candidate_digest(
                    RouteEvidence.from_dict(candidate.evidence), candidate.lanes
                )
            if candidate.key not in explicit_keys and _score_at_or_below(score, report.floor):
                dropped.append(f"{candidate.key} ({score:g})")
                continue
        kept.append(candidate)
    report.candidates = kept
    if dropped:
        report.observations.append(
            "auto-ignored after re-scoring against current AA data (at or below the quality bar "
            f"{report.floor:g}): " + ", ".join(dropped)
        )


def _candidate(
    provider: str,
    model: str,
    record: Mapping[str, Any],
    score: float | None,
    rules: ProviderRules,
    floor: float | None,
    incumbents: Mapping[str, list[float]],
    proven_on: str,
    method: str | None = None,
) -> Candidate:
    return Candidate(
        provider=provider,
        model=model,
        score=score,
        below_floor=None if score is None or floor is None else score < floor,
        context_limit=_context_limit(record),
        links=rules.research_links(model),
        lanes=suggest_lanes(score, incumbents),
        proven_on=proven_on,
        structured_output_method=method,
        structured_output_verified_on=proven_on if method else None,
        other_lanes=other_lanes(score, incumbents),
    )


def _merge_discovery(previous, new):
    """Fold a just-run session into what authenticated history already says about the candidate.

    An isolated output search reports only the output axis; replacing the summary with it would
    drop the measured input (and the characterization `/apply` keys on) until the next run
    re-reads history. Axes the new session measured replace the old ones; the rest are kept.
    """
    if not isinstance(previous, Mapping) or not previous.get("axes"):
        return new
    # A placeholder for an axis this session did not select says nothing; it must not erase
    # what an earlier session measured (minimax lost its input result to a later output session).
    fresh_axes = {
        a.get("axis"): a for a in new.get("axes") or [] if a.get("reason") != "not_selected"
    }
    unselected = {
        a.get("axis"): a for a in new.get("axes") or [] if a.get("reason") == "not_selected"
    }
    axes = []
    for old in previous["axes"]:
        axis = old.get("axis")
        if axis in fresh_axes:
            axes.append(fresh_axes.pop(axis))
        elif axis in unselected and "published" in unselected[axis]:
            # Keep the measured bounds; the catalog's published claim is today's, not the old one.
            axes.append({**old, "published": unselected[axis]["published"]})
        else:
            axes.append(old)
    axes += list(fresh_axes.values())
    axes += [a for axis, a in unselected.items() if axis not in {x.get("axis") for x in axes}]
    merged = {**new, "axes": axes}
    for key in ("input_characterization", "litellm"):
        if not new.get(key) and previous.get(key):
            merged[key] = previous[key]
    return merged


def _candidate_discovery_identity(provider, model, rules, provider_cfg):
    from citypods.provider_catalog.discovery import discovery_identity
    from citypods.provider_catalog.probe import chat_url

    accounts = provider_cfg.get("accounts") or []
    if not accounts:
        return ""
    return discovery_identity(
        provider, str(accounts[0].get("id") or ""), model, chat_url(rules, provider_cfg)
    )


def _terminal_discovery_session(
    provider, model, record, provider_cfg, rules, *, run_id, today, receipt_id, reason, calls=0
):
    """Record a selected retry that reached a terminal eligibility result without size probes."""
    from citypods.provider_catalog.discovery import discovery_identity
    from citypods.provider_catalog.evidence import digest
    from citypods.provider_catalog.probe import chat_url

    accounts = provider_cfg.get("accounts") or []
    account_id = str(accounts[0].get("id") or "") if accounts else ""
    endpoint = chat_url(rules, provider_cfg)
    identity = discovery_identity(provider, account_id, model, endpoint)
    key = f"{provider}/{model}"
    metadata = {
        "session_id": digest([run_id, receipt_id, key, identity, today.isoformat(), reason]),
        "identity": identity,
        "provider": provider,
        "account_id": account_id,
        "upstream_model": model,
        "endpoint": endpoint,
        "catalog_digest": digest(record),
        "free_evidence_digest": digest([provider, model, record]),
        "parser_version": rules.discovery_parser_version,
        "fixture_version": "discovery-v1",
        "created_at": datetime.now(UTC).isoformat(),
        "sources": [
            rules.catalog.url
            or f"{provider_cfg.get('api_base', '').rstrip('/')}/{rules.catalog.path.lstrip('/')}"
        ],
        "receipt_id": receipt_id,
    }
    if calls:
        metadata["reachability_calls"] = calls
    return {"session": metadata, "attempts": [], "reason": reason}


@lru_cache(maxsize=1)
def _litellm_discovery_catalog():
    """Read pinned package metadata without importing LiteLLM or fetching its remote cost map."""
    import json
    from importlib.metadata import PackageNotFoundError, distribution

    try:
        package = distribution("litellm")
        path = package.locate_file("litellm/model_prices_and_context_window_backup.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        return (data if isinstance(data, dict) else {}), package.version
    except (PackageNotFoundError, OSError, ValueError):
        return {}, "unavailable"


def _litellm_discovery_limits(provider, model):
    """Exact provider-qualified lookup only; never borrow another host's deployment limits."""
    catalog, version = _litellm_discovery_catalog()
    namespace = {"nvidia": "nvidia_nim"}.get(provider, provider)
    key = f"{namespace}/{model}"
    row = catalog.get(key)
    if not isinstance(row, Mapping) or row.get("litellm_provider") != namespace:
        row = {}
    return {
        "key": key,
        "version": version,
        "input": positive_bound(row, ("max_input_tokens",)),
        "output": positive_bound(row, ("max_output_tokens",)),
        "source": "https://github.com/BerriAI/litellm/blob/main/"
        "model_prices_and_context_window.json",
    }


def provider_token_budget(routes, route=None) -> int | None:
    """Per-minute token budget (`tpm`) a size search must stay under.

    The route's own `tpm` when it has one; otherwise the smallest among the provider's configured
    routes, so a candidate is never aimed past the tightest limit the provider is known to enforce.
    """

    def valid(row):
        return isinstance(row, Mapping) and type(row.get("tpm")) is int and row["tpm"] > 0

    if valid(route):
        return route["tpm"]
    budgets = [r["tpm"] for r in routes if valid(r)]
    return min(budgets) if budgets else None


def _discovery_starting_points(record, litellm):
    """Catalog claims seed experiments, never pre-populate a passing or refused boundary."""
    from citypods.provider_catalog.discovery import (
        INPUT_OUTPUT_COUNTERPART,
        MAX_INPUT,
        MAX_OUTPUT,
    )

    claims = _discovery_claims(record)
    seeds = {}
    input_claim = claims["input"] or litellm.get("input")
    output_claim = claims["output"] or litellm.get("output")
    if input_claim:
        seeds["input"] = min(MAX_INPUT, input_claim)
        seeds["total_input_heavy"] = seeds["input"] + INPUT_OUTPUT_COUNTERPART
    if output_claim:
        seeds["output"] = min(MAX_OUTPUT, output_claim)
        seeds["total_output_heavy"] = seeds["output"] + 2048
    for axis in ("total_input_heavy", "total_output_heavy"):
        if claims[axis]:
            # Total is a starting target only; request shaping still enforces each dimension.
            ceiling = (
                MAX_INPUT + INPUT_OUTPUT_COUNTERPART
                if axis == "total_input_heavy"
                else MAX_OUTPUT + 2048
            )
            seeds[axis] = min(ceiling, claims[axis])
    return seeds


def _discovery_claims(record):
    """Extract the same published size claims for fresh and history-built reports."""
    return {
        "input": positive_bound(
            record, ("inputTokenLimit", "max_input_tokens", "input_context_limit")
        ),
        "output": positive_bound(
            record,
            (
                "outputTokenLimit",
                "max_output_tokens",
                "max_completion_tokens",
                "top_provider.max_completion_tokens",
                "output_context_limit",
            ),
        ),
        "total_input_heavy": positive_bound(
            record, ("context_length", "context_window", "max_context_length")
        ),
        "total_output_heavy": positive_bound(
            record, ("context_length", "context_window", "max_context_length")
        ),
    }


def _discovery_history_summary(
    provider,
    model,
    record,
    rules,
    provider_cfg,
    history,
    history_calls=0,
    successful_input_evidence=None,
):
    from citypods.provider_catalog.discovery import (
        Bracket,
        default_discovery_seed,
        discovery_identity,
    )
    from citypods.provider_catalog.probe import chat_url
    from citypods.provider_catalog.rules import general_discovery_rules

    rules = general_discovery_rules(rules)
    accounts = provider_cfg.get("accounts") or []
    if not accounts:
        return None
    identity = discovery_identity(
        provider, str(accounts[0].get("id") or ""), model, chat_url(rules, provider_cfg)
    )
    source = rules.catalog.url or (
        f"{provider_cfg.get('api_base', '').rstrip('/')}/{rules.catalog.path.lstrip('/')}"
    )
    compatible = [
        item
        for item in history
        if item.request.identity == identity
        and item.request.parser_version == rules.discovery_parser_version
        and item.request.fixture_version == "discovery-v1"
    ]
    if not compatible:
        return None
    claims = _discovery_claims(record)
    litellm = _litellm_discovery_limits(provider, model)
    axes = []
    for axis in ("input", "output", "total_input_heavy", "total_output_heavy"):
        bracket = Bracket(axis, default_discovery_seed(axis))
        for item in compatible:
            if item.request.axis == axis:
                bracket.observe(item)
        summary = bracket.summary()
        summary["published"] = claims[axis]
        summary["source"] = source
        axes.append(summary)
    characterization = _discovery_input_characterization(
        axes,
        compatible,
        identity=identity,
        parser_version=rules.discovery_parser_version,
        successful_evidence=successful_input_evidence or set(),
    )
    return {
        "retryable": bool(compatible)
        and any(row["axis"] == "input" and row["status"] != "converged" for row in axes),
        "profile": "history",
        "reason": (
            "input_characterized"
            if any(row["axis"] == "input" and row["status"] == "converged" for row in axes)
            else "partial"
        ),
        "detail": "Bounds are rebuilt from authenticated, compatible provider observations.",
        "reachability": "verified",
        "calls": history_calls or len(compatible),
        "input_tokens": sum(item.request.input_tokens for item in compatible),
        "output_tokens": sum(item.request.output_tokens for item in compatible),
        "axes": axes,
        "input_characterization": characterization,
        "attempt_diagnostics": _discovery_attempt_diagnostics(compatible),
        "litellm": litellm,
    }


def _discovery_input_characterization(
    axes, attempts, *, identity, parser_version, successful_evidence=None
):
    """Advisory input evidence: never mix actual usage with estimated rejected sizes."""
    from citypods.provider_catalog.discovery import INPUT_SIZE_GUIDANCE, positive

    primary = next((axis for axis in axes if axis.get("axis") == "input"), {})
    lower = primary.get("admitted")
    control = primary.get("control")
    if not positive(lower) or not control:
        return {}
    rows = []
    for item in attempts:
        row = item if isinstance(item, Mapping) else asdict(item)
        req, obs = row.get("request") or {}, row.get("observation", row)
        if (
            req.get("identity") == identity
            and req.get("parser_version") == parser_version
            and req.get("fixture_version") == "discovery-v1"
            and req.get("axis") == "input"
            and req.get("control") == control
        ):
            rows.append((req, obs or {}))
    passing = [
        (req, obs)
        for req, obs in rows
        if obs.get("verified") is True
        and obs.get("outcome") == "admitted"
        and obs.get("count_basis") in {"input", "prompt_tokens"}
        and obs.get("usage_state") == "valid"
        and obs.get("reported_input") == lower
        and type(obs.get("reported_output")) is int
        and obs["reported_output"] >= 0
        and positive(req.get("input_tokens"))
        and (
            successful_evidence is None
            or digest({"request": req, "observation": obs}) in successful_evidence
        )
    ]
    if not passing:
        return {}
    req, obs = max(passing, key=lambda pair: pair[1].get("observed_at", ""))
    rejected = sorted(
        (
            (r, o)
            for r, o in rows
            if o.get("diagnostic") in INPUT_SIZE_GUIDANCE | {"size_refused_without_exact_counts"}
            and positive(r.get("input_tokens"))
            and r["input_tokens"] > req["input_tokens"]
            and positive(r.get("target"))
            and r["target"] > lower
        ),
        key=lambda pair: pair[0]["input_tokens"],
    )
    rejected_rows = []
    seen = set()
    for r, o in rejected:
        if r["input_tokens"] in seen:
            continue
        seen.add(r["input_tokens"])
        # This maps local estimates through one admitted sample, not a provider refusal count.
        estimate = (r["input_tokens"] * lower + req["input_tokens"] - 1) // req["input_tokens"]
        rejected_rows.append(
            {
                "local_input_estimate": r["input_tokens"],
                "provider_scale_estimate": estimate,
                "requested_output": r.get("output_tokens"),
                "observed_at": o.get("observed_at"),
            }
        )
        if len(rejected_rows) == 3:
            break
    return {
        "admitted_input": lower,
        "admitted_local_estimate": req["input_tokens"],
        "requested_output": req.get("output_tokens"),
        "generated_output": obs.get("reported_output"),
        "count_basis": obs.get("count_basis"),
        "control": req.get("control"),
        "identity": identity,
        "parser_version": parser_version,
        "fixture_version": req.get("fixture_version"),
        "observed_at": obs.get("observed_at"),
        "evidence_digest": digest({"request": req, "observation": obs}),
        "rejected_estimates": rejected_rows,
    }


def _discovery_attempt_diagnostics(attempts):
    """Keep recent bounded response metadata visible with the candidate's discovery result."""
    rows = []
    for item in list(attempts)[-12:]:
        if isinstance(item, Mapping):
            request_data = item.get("request") or {}
            observation_data = item.get("observation") or {}
        else:
            request_data = item.request
            observation_data = item

        def field(data, key):
            return data.get(key) if isinstance(data, Mapping) else getattr(data, key, None)

        rows.append(
            {
                "axis": field(request_data, "axis"),
                "target": field(request_data, "target"),
                "reserved_input": field(request_data, "input_tokens"),
                "requested_output": field(request_data, "output_tokens"),
                "outcome": field(observation_data, "outcome"),
                "diagnostic": field(observation_data, "diagnostic"),
                "response_status": field(observation_data, "response_status"),
                "response_media_type": field(observation_data, "response_media_type"),
                "response_bytes": field(observation_data, "response_bytes"),
                "stream_bytes": field(observation_data, "stream_bytes"),
                "stream_events": field(observation_data, "stream_events"),
                "message_content_state": field(observation_data, "message_content_state"),
                "finish_reason_state": field(observation_data, "finish_reason_state"),
                "finish_reason": field(observation_data, "finish_reason"),
                "usage_state": field(observation_data, "usage_state"),
                "sentinel_verification": field(observation_data, "sentinel_verification"),
                "reported_input": field(observation_data, "reported_input"),
                "reported_output": field(observation_data, "reported_output"),
                "provider_request_id": field(observation_data, "provider_request_id"),
                "response_id": field(observation_data, "response_id"),
                "response_preview": field(observation_data, "response_preview"),
            }
        )
    return rows


def _discover_candidate_caps(
    candidate,
    record,
    *,
    provider_cfg,
    rules,
    pause,
    session,
    today,
    run_id,
    receipt_id,
    history,
    shared_budget,
    sleep,
    selected_axes=None,
    deadline=None,
    fresh_run_budget=False,
    account_id=None,
    seeds=None,
    recheck_upper=False,
    max_attempts=None,
    token_budget=None,
    token_ledger=None,
):
    """Run the separate, charged size search only after candidate reachability is proven.

    A configured route (review/54 §8.14) passes its own ``account_id`` and ``seeds`` taken from its
    configured caps, so the first probe confirms the current cap before the bracket widens.
    """
    import secrets
    import tempfile
    from pathlib import Path

    from citypods.provider_catalog.discovery import (
        INPUT_OUTPUT_COUNTERPART,
        TOKEN_BUDGET_SEED_PERCENT,
        DiscoveryBudget,
        DiscoveryJournal,
        discovery_identity,
        run_discovery,
    )
    from citypods.provider_catalog.evidence import digest
    from citypods.provider_catalog.probe import (
        account_key,
        build_discovery_request,
        chat_url,
        measure_discovery,
    )
    from citypods.provider_catalog.rules import general_discovery_rules

    rules = general_discovery_rules(rules)
    accounts = provider_cfg.get("accounts") or []
    if not accounts or not isinstance(accounts[0], Mapping):
        raise ValueError("candidate has no verified provider account")
    if account_id is None:
        account_id = str(accounts[0].get("id") or "")
    if not account_id or not account_key(provider_cfg, account_id):
        raise ValueError("candidate provider account is unavailable")
    endpoint = chat_url(rules, provider_cfg)
    identity = discovery_identity(candidate.provider, account_id, candidate.model, endpoint)
    # Count the completed reachability call and each structural-output call against the
    # per-candidate submission ceiling; their prompt sizes are not request-cap reservations.
    evidence = candidate.evidence or {}
    reachability_calls = 1 + len(evidence.get("methods") or ())
    session_id = digest(
        [run_id, receipt_id, candidate.key, identity, today.isoformat(), secrets.token_hex(16)]
    )
    metadata = {
        "session_id": session_id,
        "identity": identity,
        "provider": candidate.provider,
        "account_id": account_id,
        "upstream_model": candidate.model,
        "endpoint": endpoint,
        "catalog_digest": digest(record),
        "free_evidence_digest": digest([candidate.provider, candidate.model, record]),
        "parser_version": rules.discovery_parser_version,
        "fixture_version": "discovery-v1",
        "created_at": datetime.now(UTC).isoformat(),
        "sources": [
            rules.catalog.url
            or f"{provider_cfg.get('api_base', '').rstrip('/')}/{rules.catalog.path.lstrip('/')}"
        ],
        "receipt_id": receipt_id,
        "reachability_calls": reachability_calls,
    }
    route = {
        "provider": candidate.provider,
        "account_id": account_id,
        "upstream_model": candidate.model,
        "route_id": candidate.key,
    }
    litellm = _litellm_discovery_limits(candidate.provider, candidate.model)
    seeds = {**_discovery_starting_points(record, litellm), **(seeds or {})}
    if token_budget and seeds.get("input"):
        # Start under the account's per-minute token budget: a larger request cannot be admitted.
        seeds["input"] = min(
            seeds["input"], max(1, token_budget * TOKEN_BUDGET_SEED_PERCENT // 100)
        )
    counterparts = {
        axis: min(INPUT_OUTPUT_COUNTERPART, seeds["output"])
        for axis in ("input", "total_input_heavy")
        if "output" in seeds
    }
    nonce = secrets.token_hex(32)
    # Token reservations below describe the size-search requests, which carry the
    # explicit measured token sizes.
    budget = DiscoveryBudget(calls=reachability_calls)
    if max_attempts is not None:
        # A hard stop before the call that would exceed it (the daily slice's request allowance).
        budget.max_calls = min(budget.max_calls, reachability_calls + max_attempts)
    if fresh_run_budget:
        # Time-bound runs are limited by the clock, not by the three-session shared envelope;
        # each session still carries the reviewed per-session ceilings.
        from citypods.provider_catalog.discovery import MAX_RUN_CALLS, MAX_RUN_INPUT, MAX_RUN_OUTPUT

        shared_budget = DiscoveryBudget(
            max_calls=MAX_RUN_CALLS, max_input=MAX_RUN_INPUT, max_output=MAX_RUN_OUTPUT
        )
    if shared_budget is not None:
        shared_budget.calls += reachability_calls
    # Reachability/structured-output checks just completed; space the first size probe too.
    last_submission = time.monotonic()
    try:
        provider_rpm = float(provider_cfg.get("rpm") or 0)
    except (TypeError, ValueError):
        provider_rpm = 0
    interval = max(
        rules.canary_interval_seconds,
        60 / provider_rpm if provider_rpm > 0 else 0,
    )

    def measure(request, before_call, timeout):
        def paced_admission():
            nonlocal last_submission
            if last_submission is not None and interval:
                pause.renew()
                sleep(max(0, interval - (time.monotonic() - last_submission)))
            receipt = before_call()
            last_submission = time.monotonic()
            return receipt

        transient = build_discovery_request(request, route, provider_cfg, rules, nonce=nonce)
        return measure_discovery(
            request,
            transient,
            rules,
            session=session,
            before_call=paced_admission,
            clock=time.monotonic,
            timeout=timeout,
        )

    with tempfile.TemporaryDirectory(prefix="citypods-discovery-") as folder:
        journal = DiscoveryJournal(Path(folder) / "checkpoint.json", metadata)
        try:
            result = run_discovery(
                session_id=session_id,
                identity=identity,
                parser_version=rules.discovery_parser_version,
                supported_axes=rules.discovery_axes,
                selected_axes=selected_axes,
                input_priority=selected_axes is None,
                seeds=seeds,
                counterparts=counterparts,
                output_min_tokens=rules.discovery_output_min_tokens(endpoint, candidate.model),
                measure=measure,
                renew=pause.renew,
                journal=journal,
                history=history,
                budget=budget,
                shared_budget=shared_budget,
                sleep=sleep,
                deadline=deadline,
                recheck_upper=recheck_upper,
                token_budget=token_budget,
                token_ledger=token_ledger,
            )
        except Exception as exc:
            # Preserve charged attempts even if orchestration fails after admission.
            reason = f"discovery_stopped_safely:{type(exc).__name__}"
            journal.data["reason"] = reason
            journal.save()
            result = None
        axes = []
        claims = _discovery_claims(record)
        for bracket in result.brackets if result is not None else ():
            axes.append(
                {
                    **bracket,
                    "axis": bracket["axis"],
                    "published": claims.get(bracket["axis"]),
                    "source": metadata["sources"][0],
                }
            )
        summary = {
            "retryable": bool(journal.data["attempts"])
            and (
                result is None
                or any(
                    row["axis"] in (selected_axes or ("input",)) and row["status"] != "converged"
                    for row in axes
                )
            ),
            "profile": "input_priority" if selected_axes is None else "selected_axes",
            "reason": result.reason if result is not None else journal.data["reason"],
            "detail": (
                "Input is primary; output and combined examples are supporting evidence. "
                "Estimated rejected sizes indicate an approximate boundary, not a measured upper."
                if selected_axes is None
                else "Isolated selected-axis search; verified comparable counts establish bounds."
            ),
            "reachability": "verified",
            "calls": reachability_calls + len(journal.data["attempts"]),
            "input_tokens": sum(row["request"]["input_tokens"] for row in journal.data["attempts"]),
            "output_tokens": sum(
                row["request"]["output_tokens"] for row in journal.data["attempts"]
            ),
            "axes": axes,
            "input_characterization": _discovery_input_characterization(
                axes,
                list(history) + list(journal.data["attempts"]),
                identity=identity,
                parser_version=rules.discovery_parser_version,
            ),
            "attempt_diagnostics": _discovery_attempt_diagnostics(journal.data["attempts"]),
            "litellm": litellm,
        }
        if result is not None and result.transport_retries:
            summary["transport_retries"] = [
                [dict(attempt) for attempt in group] for group in result.transport_retries
            ]
        return {
            "summary": summary,
            "artifact": {
                "session": metadata,
                "attempts": journal.data["attempts"],
                "reason": result.reason if result is not None else journal.data["reason"],
            },
        }


def _record_health(
    report: Report,
    decisions: Decisions,
    provider: str,
    route_id: str,
    model: str,
    result: Classification,
    absent: bool,
    known: set[str],
    *,
    usage: tuple[tuple[str, tuple[str, ...]], ...] = (),
    observed_on: str | None = None,
    config_digest: str | None = None,
    contended: bool = True,
) -> None:
    where = " (absent from catalog)" if absent else ""
    if result.verdict not in ANOMALY_VERDICTS:
        if absent:
            report.observations.append(f"{route_id}: absent from catalog but {result.verdict}")
        return
    acknowledged = decisions.acknowledgement(provider, model, result.verdict)
    if acknowledged:
        report.observations.append(
            f"{route_id}: {result.verdict}{where} -- acknowledged: {acknowledged.get('reason')}"
        )
        return
    anomaly = Anomaly(
        provider,
        route_id,
        model,
        result.verdict,
        result.reason,
        absent,
        lane_usage=usage,
        observed_on=observed_on,
        config_digest=config_digest,
        contended=contended,
    )
    anomaly.new = anomaly.key not in known
    report.anomalies.append(anomaly)


def confirm_retirement_candidates(
    report: Report,
    limits: Mapping[str, Any],
    *,
    session: requests.Session,
    control: DispatchControl,
    today: date,
    canary_fn: CanaryFn = canary,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Make an independent exact-account request before a removal can be recommended.

    The normal reconciliation canary is the initial signal. A second request is made only for a
    complete same-day catalog absence plus a definitive retired/not-served result, while that
    provider is paused. The second result must repeat the same verdict; any other outcome leaves
    the anomaly unconfirmed so retirement planning fails closed.
    """
    routes = [r for r in limits.get("routes") or [] if isinstance(r, dict)]
    by_id = {str(route.get("route_id")): route for route in routes}
    rules_by_provider = all_rules()
    providers = limits.get("providers") or {}
    for anomaly in report.anomalies:
        if anomaly.verdict not in RETIREMENT_VERDICTS or not anomaly.absent_from_catalog:
            continue
        catalog = (report.state.get("catalogs") or {}).get(anomaly.provider) or {}
        records = catalog.get("models")
        if (
            catalog.get("provider") != anomaly.provider
            or catalog.get("observed_at") != today.isoformat()
            or catalog.get("complete") is not True
            or not isinstance(records, (list, tuple))
            or any(not isinstance(record, (list, tuple)) or len(record) != 6 for record in records)
            or any(record[0] == anomaly.model for record in records)
        ):
            report.observations.append(
                f"{anomaly.route_id}: fresh removal confirmation skipped; "
                "current complete catalog absence is not verified"
            )
            continue
        route = by_id.get(anomaly.route_id)
        if (
            not route
            or route.get("provider") != anomaly.provider
            or route.get("upstream_model") != anomaly.model
            or anomaly.config_digest != digest(route)
        ):
            report.observations.append(
                f"{anomaly.route_id}: fresh removal confirmation skipped; "
                "route identity or digest does not match the current config"
            )
            continue
        rules = rules_by_provider.get(anomaly.provider)
        provider_cfg = providers.get(anomaly.provider)
        if not rules or not provider_cfg:
            report.observations.append(
                f"{anomaly.route_id}: fresh removal confirmation skipped; "
                "provider configuration is unavailable"
            )
            continue
        api_key = account_key(provider_cfg, route.get("account_id"))
        if not api_key:
            report.observations.append(
                f"{anomaly.route_id}: fresh removal confirmation skipped; "
                "the exact route account has no configured credential"
            )
            continue
        rid = anomaly.route_id
        try:
            scarce = route.get("rpd") is not None and 0 < float(route["rpd"]) <= SCARCE_RPD
        except (TypeError, ValueError):
            scarce = True
        confirmation_data: dict[str, Any] | None = None
        with control.paused(anomaly.provider) as pause:
            if pause.contended:
                report.observations.append(
                    f"{rid}: fresh removal confirmation deferred; provider dispatch pause contended"
                )
                continue
            quota = control.route_quota(anomaly.provider).get(rid) or {}
            remaining = quota.get("rpd_remaining")
            if scarce and (remaining is None or remaining <= 0):
                report.observations.append(
                    f"{rid}: fresh removal confirmation deferred; "
                    "daily quota is unavailable or spent"
                )
                continue
            if rules.canary_interval_seconds:
                sleep(rules.canary_interval_seconds)
            pause.renew()
            try:
                control.reserve(rid)
            except DispatchPauseError as exc:
                report.observations.append(
                    f"{rid}: dispatch ledger unavailable ({exc}); removal confirmation deferred"
                )
                continue
            response = canary_fn(rules, provider_cfg, anomaly.model, api_key, session)
            confirmation = classify(response, rules)
            checked_at = datetime.now(UTC).isoformat()
            if confirmation.verdict != anomaly.verdict:
                report.observations.append(
                    f"{rid}: fresh removal confirmation did not repeat {anomaly.verdict}; "
                    f"observed {confirmation.verdict} at {checked_at}; removal deferred"
                )
                continue
            confirmation_data = {
                "provider": anomaly.provider,
                "account_id": route.get("account_id"),
                "route_id": rid,
                "model": anomaly.model,
                "config_digest": anomaly.config_digest,
                "verdict": confirmation.verdict,
                "status": response.status,
                "checked_at": checked_at,
            }
        # paused() records expiry in its context-manager exit path, so the final contention
        # decision must happen after leaving the block. A result from an expired pause is not
        # independent of production dispatch and cannot support a removal recommendation.
        if pause.contended:
            report.observations.append(
                f"{rid}: fresh removal confirmation deferred; pause expired before completion"
            )
            continue
        assert confirmation_data is not None
        confirmation_data["contended"] = False
        anomaly.retirement_confirmation = confirmation_data
        report.observations.append(
            f"{rid}: independent removal confirmation repeated {confirmation.verdict} "
            f"at {checked_at} for account {route.get('account_id')}"
        )


@dataclass
class BacktestRow:
    provider: str
    route_id: str
    model: str
    gate: str  # "discoverable", or the first discovery gate that would drop this model
    score: float | None
    lanes_offered: tuple[str, ...]
    lanes_actual: tuple[str, ...]


def backtest_discovery(
    limits: Mapping[str, Any],
    lanes: Mapping[str, LaneConfig],
    quality: QualityIndex,
    *,
    session: requests.Session,
    providers: set[str] | None = None,
) -> list[BacktestRow]:
    """Would discovery have found each CONFIGURED model if it were not configured yet?

    Replays the candidate gates (plugin, catalog, chat filter, free evidence) for one route per
    configured (provider, upstream model), plus the lane offer, without sending canaries -- a
    configured route's canary is its weekly health check. A model dropped by a gate here is a model
    the reconciler could never have proposed: evidence to refine a plugin, not a config error.
    """
    rows: list[BacktestRow] = []
    routes = [r for r in limits.get("routes") or [] if isinstance(r, dict)]
    incumbents = lane_incumbent_scores(lanes, lane_model_scores(lanes, routes, quality))
    catalogs: dict[str, Any] = {}
    contexts: dict[str, Mapping[str, Any]] = {}
    seen: set[tuple[str, str]] = set()
    for route in routes:
        provider = str(route.get("provider"))
        model = str(route.get("upstream_model") or "")
        if (providers and provider not in providers) or (provider, model) in seen:
            continue
        seen.add((provider, model))
        rules = all_rules().get(provider)
        cfg = (limits.get("providers") or {}).get(provider)
        keys = _route_model_keys(route)
        # Only lanes that can take catalog backups: per-model comparison lanes never can.
        actual = tuple(
            sorted(
                p
                for p, lane in lanes.items()
                if lane.accepts_catalog_backups and keys & set((*lane.models, *lane.backup_models))
            )
        )
        score = (
            quality.score(model, creator=rules.creator, free_suffix=rules.free_suffix)
            if rules
            else None
        )

        gate = "no plugin"
        if rules is not None and cfg is not None:
            if provider not in catalogs and not rules.observation_only:
                catalogs[provider] = fetch_catalog(rules, cfg, session)
                contexts[provider] = rules.prepare(session) if rules.prepare else {}
            gate = _discovery_gate(rules, model, catalogs.get(provider), contexts.get(provider))
        rows.append(
            BacktestRow(
                provider,
                str(route["route_id"]),
                model,
                gate,
                score,
                suggest_lanes(score, incumbents, exclude=score) if gate == "discoverable" else (),
                actual,
            )
        )
    return rows


def _discovery_gate(
    rules: ProviderRules, model: str, catalog: Any, ctx: Mapping[str, Any] | None
) -> str:
    """The first candidate gate `model` fails, or "discoverable"."""
    if rules.observation_only:
        return "observation-only provider"
    if catalog.error:
        return f"catalog unavailable ({catalog.error})"
    record = catalog.models.get(model)
    if record is None:
        return "not in catalog"
    if not rules.chat_filter(model, record):
        return "chat filter"
    free = rules.free_evidence(model, record, ctx or {}) if rules.free_evidence else False
    if free is None:
        return "free evidence unavailable"
    return "discoverable" if free else "no free evidence"


def backtest_summary(rows: list[BacktestRow]) -> str:
    """One observation line: how many configured models discovery would re-find, and why not."""
    found = sum(r.gate == "discoverable" for r in rows)
    misses = [f"{r.provider}/{r.model} ({r.gate})" for r in rows if r.gate != "discoverable"]
    tail = f"; not: {', '.join(misses)}" if misses else ""
    return f"discovery self-check: {found}/{len(rows)} configured models would be re-found{tail}"


def _measure_context_routes(
    report, context_run, routes, cfg, rules, runner, pause, control, session, *, sleep, cooldown
):
    """Optional context calls share the existing provider request/time allowance, input first."""
    import secrets
    from dataclasses import replace
    from fractions import Fraction

    from citypods.compute.llm_dispatch_pause import DispatchPauseError
    from citypods.provider_catalog.evidence import digest
    from citypods.provider_catalog.limits import (
        ContextSearchState,
        _context_count,
        advance_context_state,
        context_history_states,
        context_input_ratio,
        context_rate_wait_ms,
        next_context_probe,
        plan_context_scan,
    )
    from citypods.provider_catalog.probe import build_context_request, measure_context

    if not context_run or context_run.get("abandoned") or pause.contended or runner is None:
        return
    now = datetime.now(UTC)
    states = context_run.setdefault(
        "states", context_history_states(context_run["history"], now=now)
    )
    eligible = plan_context_scan({"routes": routes}, context_run.get("rotation", {}))
    for route in eligible:
        rid = route["route_id"]
        readiness = context_run["readiness"].get(rid) or {}
        scope = f"{route['provider']}:{route['account_id']}:{route['upstream_model']}"
        if not readiness.get("enabled") or readiness.get("quota_scope") != scope:
            report.observations.append(f"{rid}: context deferred (disabled or unknown quota scope)")
            continue
        key = None
        for dimension in context_run.get("dimensions", ("input", "output")):
            observed = None
            rate_retried_targets = set()
            for _ in range(8 if context_run.get("manual") else 6):
                if context_run.get("abandoned"):
                    return
                budget = context_run["budget"]
                budget["route_requests"] = context_run.setdefault("route_counts", {}).get(rid, 0)
                budget["route_limit"] = 12 if context_run.get("manual") else 6
                budget["remaining_seconds"] = min(
                    (context_run["deadline_ms"] - time.time() * 1000) / 1000,
                    900 - (time.monotonic() - runner.start_time) - cooldown,
                )
                if (
                    runner.total_requests >= runner.max_requests_total
                    or budget["remaining_seconds"] < 205
                ):
                    return
                prior = Fraction(str(route.get("input_token_ratio") or 1))
                baseline = (
                    route.get("hard_input_ceiling") or route.get("input_context_limit")
                    if dimension == "input"
                    else route.get("output_context_limit")
                )
                if type(baseline) is not int or baseline <= 0:
                    break
                # A small fixture is used only to resolve the documented measurement identity.
                try:
                    seed = build_context_request(
                        route,
                        cfg,
                        rules,
                        dimension=dimension,
                        target=1000,
                        ratio=prior,
                        attempt_ordinal=1,
                        nonce="offline-identity-" * 4,
                    )
                except ValueError as exc:
                    report.observations.append(f"{rid}/{dimension}: context deferred ({exc})")
                    break
                key = (seed.identity_digest, dimension)
                from citypods.provider_catalog.rules import context_parser_support

                supported, reason = context_parser_support(rules, seed)
                if not supported:
                    report.observations.append(f"{rid}/{dimension}: context deferred ({reason})")
                    break
                current = states.get(key, ContextSearchState(*key))
                target = next_context_probe(
                    current,
                    {
                        "baseline": baseline,
                        "opposite_reservation": 256 if dimension == "input" else 2048,
                    },
                    budget,
                )
                states[key] = target
                if target.status in {"budget_limited", "uncertain", "unsupported"}:
                    report.observations.append(
                        f"{rid}/{dimension}: context {target.status}; "
                        f"desired target {target.next_target}"
                    )
                    break
                ordinal = context_run.setdefault("ordinal", 0) + 1
                context_run["ordinal"] = ordinal
                try:
                    request = build_context_request(
                        route,
                        cfg,
                        rules,
                        dimension=dimension,
                        target=target.next_target,
                        ratio=context_input_ratio(current, prior),
                        attempt_ordinal=ordinal,
                        nonce=context_run.setdefault("nonce", secrets.token_hex(32)),
                    )
                except ValueError as exc:
                    report.observations.append(f"{rid}/{dimension}: context deferred ({exc})")
                    break
                if request.reserved_input > context_run.get("per_call_input", 524288) or (
                    request.requested_output > context_run.get("per_call_output", 32768)
                ):
                    report.observations.append(
                        f"{rid}/{dimension}: manual per-call ceiling; deferred"
                    )
                    break
                if request.reserved_input > budget["remaining_input"] or (
                    request.requested_output > budget["remaining_output"]
                ):
                    break
                attempt_id = digest([context_run["run_id"], rid, dimension, ordinal])
                request_digest = digest(
                    [request.identity_digest, request.fixture_version, request.shaped_body]
                )
                call_admitted = False

                def before_call(
                    rid=rid,
                    dimension=dimension,
                    request=request,
                    budget=budget,
                    attempt_id=attempt_id,
                    request_digest=request_digest,
                ):
                    nonlocal call_admitted
                    if context_run["deadline_ms"] - time.time() * 1000 < 205000:
                        raise DispatchPauseError("context session has insufficient cleanup time")
                    runner.check_budgets(rid)
                    if rules.canary_interval_seconds:
                        sleep(rules.canary_interval_seconds)
                    pause.renew()
                    report.context_attempted_routes.add(rid)
                    reserve = (
                        control.client.reserve_manual_context
                        if context_run.get("manual")
                        else control.client.reserve_context
                    )
                    admitted = reserve(
                        run_id=context_run["run_id"],
                        catalog_digest=context_run["catalog_digest"],
                        route_id=rid,
                        dimension=dimension,
                        attempt_id=attempt_id,
                        input_tokens=request.reserved_input,
                        output_tokens=request.requested_output,
                        request_digest=request_digest,
                    )
                    call_admitted = True
                    budget["remaining_input"] -= request.reserved_input
                    budget["remaining_output"] -= request.requested_output
                    budget["remaining_requests"] -= 1
                    runner.total_requests += 1
                    runner.route_request_counts[rid] = runner.route_request_counts.get(rid, 0) + 1
                    context_run["route_counts"][rid] = budget["route_requests"] + 1
                    return admitted

                try:
                    observed = measure_context(
                        request,
                        session=session,
                        before_call=before_call,
                        clock=time.monotonic,
                        timeout=120,
                        retain_error_body=bool(context_run.get("manual")),
                    )
                except (DispatchPauseError, ProbeBudgetExceeded, RouteBudgetExceeded):
                    context_run["abandoned"] = (
                        True  # admission ambiguity never permits a new attempt
                    )
                    report.observations.append(
                        f"{rid}: context admission unavailable; run abandoned"
                    )
                    return
                if not call_admitted:
                    report.observations.append(f"{rid}: context preflight unavailable; deferred")
                    break
                observed = replace(
                    observed,
                    observed_at=datetime.now(UTC).isoformat(),
                    run_id=context_run["run_id"],
                    head_sha=context_run["head_sha"],
                    attempt_id=attempt_id,
                )
                report.context_observations.append(observed)
                if (
                    observed.reported_input is not None
                    and observed.reported_input > request.reserved_input
                ) or (
                    observed.reported_output is not None
                    and observed.reported_output > request.requested_output
                ):
                    report.observations.append(
                        f"{rid}/{dimension}: context accounting overshoot; provider input/output "
                        f"{observed.reported_input}/{observed.reported_output}, reserved "
                        f"{request.reserved_input}/{request.requested_output}; route stopped"
                    )
                current = advance_context_state(target, observed)
                states[key] = current
                context_run.setdefault("rotation", {})[rid] = observed.observed_at
                if current.success:
                    lower = _context_count(current.success)
                    upper = current.rejection.reported_ceiling if current.rejection else "unbounded"
                    report.observations.append(
                        f"{rid}/{dimension}: context {current.status}; provider-token interval "
                        f"[{lower}, {upper}], basis {current.success.count_basis}; "
                        f"observed {current.success.observed_at} (not an exact maximum)"
                    )
                if observed.rate_limit_requested_tokens is not None:
                    rate_probe_steered = current.rate_rejection == observed
                    report.observations.append(
                        f"{rid}/{dimension}: provider TPM rejection at "
                        f"{observed.rate_limit_requested_tokens} provider-counted input tokens; "
                        "recorded only as a probe-search hint"
                    )
                    if (
                        context_run.get("manual")
                        and rate_probe_steered
                        and current.status == "rate_refining"
                        and budget["remaining_requests"] > 0
                    ):
                        wait_ms = context_rate_wait_ms(observed)
                        budget["remaining_seconds"] = min(
                            budget["remaining_seconds"],
                            (context_run["deadline_ms"] - time.time() * 1000) / 1000,
                        )
                        if budget["remaining_seconds"] >= wait_ms / 1000 + 205:
                            sleep(wait_ms / 1000)
                            continue
                elif observed.outcome == "quota" and context_run.get("manual"):
                    # Untyped rate errors get one same-size retry after cooldown. This can
                    # confirm transient recovery, but never creates a numeric size bound.
                    retry_target = target.next_target
                    wait_ms = context_rate_wait_ms(observed)
                    if (
                        observed.provider_error_class != "quota"
                        and retry_target not in rate_retried_targets
                        and budget["remaining_requests"] > 0
                    ):
                        budget["remaining_seconds"] = min(
                            budget["remaining_seconds"],
                            (context_run["deadline_ms"] - time.time() * 1000) / 1000,
                        )
                        if budget["remaining_seconds"] >= wait_ms / 1000 + 205:
                            rate_retried_targets.add(retry_target)
                            states[key] = replace(
                                current,
                                next_target=retry_target,
                                status="retrying",
                            )
                            sleep(wait_ms / 1000)
                            continue
                    if current.status == "retrying":
                        current = replace(
                            current,
                            next_target=None,
                            status="exploring" if current.success else "baseline",
                        )
                        states[key] = current
                    report.observations.append(
                        f"{rid}/{dimension}: rate limit deferred; no typed size bound"
                    )
                if observed.outcome != "verified" or current.status in {
                    "uncertain",
                    "converged",
                    "rate_converged",
                }:
                    if current.status != "rate_converged":
                        # Manual searches may downshift after a typed provider token-rate
                        # rejection, but never replay an admission or exceed the run budget.
                        if not (
                            context_run.get("manual")
                            and current.rate_rejection == observed
                            and observed.rate_limit_requested_tokens is not None
                            and current.status == "rate_refining"
                            and budget["remaining_requests"] > 0
                        ):
                            break
                        # The typed rejection branch above waits for the Worker cooldown. If
                        # insufficient deadline remains, retain the next target for a later run.
                        if (
                            budget["remaining_seconds"]
                            < max(60_000, observed.retry_after_ms or 0) / 1000 + 205
                        ):
                            break
                    else:
                        break
            if dimension == "input" and (
                key is None
                or states.get(key) is None
                or states[key].success is None
                or states[key].status == "uncertain"
                or (
                    observed is not None
                    and observed.outcome != "verified"
                    and states[key].status != "rate_converged"
                )
            ):
                break
    report.context_states = list(states.values())
