"""Offline scoped rate-history decisions for review/48 Slice 4.

Callers must rehydrate observations from authenticated, digest-verified workflow artifacts.
Issue markers and a matching run ID alone are not evidence. This module does not fetch artifacts,
probe providers, edit configuration or authorize publication.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction

from citypods.compute.api_shape import route_speaks_chat
from citypods.provider_catalog.evidence import ContextObservation, LimitObservation

RATE_METRICS = frozenset({"rpm", "tpm", "rpd"})
CEILING_SOURCES = frozenset({"header", "documented"})


def _time(observation: LimitObservation) -> datetime | None:
    try:
        value = datetime.fromisoformat(observation.observed_at)
    except (TypeError, ValueError):
        return None
    return value.astimezone(UTC) if value.tzinfo is not None else None


def _scope(observation: LimitObservation) -> tuple:
    return (
        observation.provider,
        observation.account_id,
        observation.route_id if observation.scope == "route" else "",
        observation.scope,
        observation.metric,
    )


def merge_observations(
    existing: Iterable[LimitObservation],
    incoming: Iterable[LimitObservation],
    *,
    now: datetime,
) -> tuple[LimitObservation, ...]:
    """Retain at most six distinct runs per scope/metric in a 90-day verified window.

    Keep evidence kinds separate, taking the largest observation of each kind in one run.
    Throughput can remain advisory history but cannot support ceiling decisions.
    """
    if now.tzinfo is None:
        raise ValueError("rate history requires a timezone-aware current time")
    now = now.astimezone(UTC)
    groups: dict[tuple, dict[tuple, LimitObservation]] = defaultdict(dict)
    for observation in (*existing, *incoming):
        observed = _time(observation)
        if (
            observed is None
            or not now - timedelta(days=90) <= observed <= now
            or not all(
                isinstance(value, str) and value.strip()
                for value in (
                    observation.run_id,
                    observation.provider,
                    observation.account_id,
                    observation.metric,
                    observation.scope,
                    observation.source,
                )
            )
            or (observation.route_id is not None and not isinstance(observation.route_id, str))
            or not observation.run_id
            or not observation.provider
            or not observation.account_id
            or observation.metric not in RATE_METRICS
            or observation.scope not in {"route", "provider_account"}
            or (observation.scope == "route" and not (observation.route_id or "").strip())
            or observation.source not in CEILING_SOURCES | {"throughput"}
        ):
            continue
        group = groups[_scope(observation)]
        key = (observation.run_id, observation.source)
        previous = group.get(key)
        if previous is None or (observation.value, observed) > (previous.value, _time(previous)):
            group[key] = observation
    retained = []
    for group in groups.values():
        latest: dict[str, datetime] = {}
        for observation in group.values():
            observed = _time(observation)
            latest[observation.run_id] = max(latest.get(observation.run_id, observed), observed)
        runs = set(sorted(latest, key=lambda run: (latest[run], run), reverse=True)[:6])
        retained.extend(observation for observation in group.values() if observation.run_id in runs)
    return tuple(
        sorted(
            retained,
            key=lambda observation: (
                *_scope(observation),
                observation.observed_at,
                observation.run_id,
                observation.source,
            ),
        )
    )


def effective_limit(observations: Iterable[LimitObservation]) -> int | None:
    """The conservative maximum of one comparable ceiling-evidence kind, or unknown."""
    observations = tuple(observations)
    if (
        not observations
        or len({_scope(observation) for observation in observations}) != 1
        or len({observation.source for observation in observations}) != 1
        or observations[0].source not in CEILING_SOURCES
    ):
        return None
    return max(observation.value for observation in observations)


@dataclass(frozen=True)
class RateDecision:
    """An internal decision for one existing scalar; never a serialized config instruction."""

    action: str
    value: int | None
    material: bool = False


def plan_limit_changes(
    observations: Iterable[LimitObservation],
    configured_value: int | float,
    *,
    now: datetime,
    recent_runs: tuple[str, ...] | None = None,
) -> RateDecision:
    """Plan one comparable scalar after artifact and target-scope verification by the caller.

    Provider-account decisions additionally require compatible evidence for every configured
    account before the caller may target an existing shared provider cap. This single-scope helper
    never converts account capacity into independent per-route capacity.
    """
    try:
        configured = Fraction(str(configured_value))
    except (ValueError, ZeroDivisionError):
        return RateDecision("defer", None)
    if (
        isinstance(configured_value, bool)
        or not isinstance(configured_value, (int, float))
        or configured <= 0
    ):
        return RateDecision("defer", None)
    history = merge_observations((), observations, now=now)
    effective = effective_limit(history)
    if effective is None:
        return RateDecision("defer", None)
    if effective > configured * Fraction(6, 5):
        return RateDecision("offer_increase", effective)
    runs = sorted(history, key=lambda observation: (_time(observation), observation.run_id))
    if (
        len(runs) >= 3
        and (
            recent_runs is None
            or (len(recent_runs) >= 3 and set(recent_runs[:3]) <= {o.run_id for o in runs})
        )
        and effective < configured * Fraction(4, 5)
        and all(observation.value < configured * Fraction(4, 5) for observation in runs[-3:])
    ):
        return RateDecision("tighten", effective, effective < configured * Fraction(1, 2))
    return RateDecision("unchanged", None)


@dataclass(frozen=True)
class RateChange:
    """An exact existing scalar target, reconstructed from verified evidence and current config."""

    scope: str
    provider: str
    target: str
    metric: str
    old: int | float
    new: int
    action: str
    config_digest: str
    material: bool = False

    @property
    def choice(self) -> str:
        return f"`rate:{self.scope}:{self.target}:{self.metric}`: increase {self.old} to {self.new}"


def configured_limit_changes(observations, limits, *, now, recent_runs):
    """Map authenticated scopes onto existing representable scalars, without splitting caps.

    Shared provider caps require the same effective ceiling and direction for every declared
    account. Unequal capacities, missing accounts and provider RPD (not compiled) defer rather
    than inventing aggregation or a schema. Recent successful runs include empty artifacts, so
    a missing/unknown sample interrupts the three-consecutive-run tightening requirement.
    """
    from citypods.provider_catalog.evidence import digest, provider_rate_digest

    history = merge_observations((), observations, now=now)
    changes, deferred = [], []
    for route in limits.get("routes") or []:
        for metric in sorted(RATE_METRICS):
            if metric not in route:
                continue
            samples = [
                o
                for o in history
                if o.scope == "route"
                and o.route_id == route["route_id"]
                and o.provider == route.get("provider")
                and o.account_id == route.get("account_id")
                and o.metric == metric
            ]
            recent = (
                recent_runs.get(("route", route["route_id"]), ())
                if isinstance(recent_runs, Mapping)
                else recent_runs
            )
            decision = plan_limit_changes(samples, route[metric], now=now, recent_runs=recent)
            if decision.action in {"tighten", "offer_increase"}:
                changes.append(
                    RateChange(
                        "route",
                        route["provider"],
                        route["route_id"],
                        metric,
                        route[metric],
                        decision.value,
                        decision.action,
                        digest(route),
                        decision.material,
                    )
                )
    for provider, config in (limits.get("providers") or {}).items():
        accounts = [a["id"] for a in config.get("accounts") or []]
        for metric in sorted(RATE_METRICS & config.keys()):
            scoped = [
                o
                for o in history
                if o.scope == "provider_account" and o.provider == provider and o.metric == metric
            ]
            if not scoped:
                continue
            decisions = [
                plan_limit_changes(
                    [o for o in scoped if o.account_id == account],
                    config[metric],
                    now=now,
                    recent_runs=(
                        recent_runs.get(("provider_account", provider, account), ())
                        if isinstance(recent_runs, Mapping)
                        else recent_runs
                    ),
                )
                for account in accounts
            ]
            if (
                metric == "rpd"
                or not decisions
                or len({(d.action, d.value) for d in decisions}) != 1
                or decisions[0].action == "defer"
            ):
                deferred.append(f"{provider}/{metric}: shared account scope is not representable")
                continue
            decision = decisions[0]
            if decision.action in {"tighten", "offer_increase"}:
                changes.append(
                    RateChange(
                        "provider",
                        provider,
                        provider,
                        metric,
                        config[metric],
                        decision.value,
                        decision.action,
                        provider_rate_digest(limits, provider),
                        decision.material,
                    )
                )
    return tuple(changes), tuple(deferred)


def scope_recent_runs(accepted, limits):
    """Only attempted scopes participate; an attempted scope with no sample still interrupts."""
    routes = {r["route_id"]: r for r in limits.get("routes") or []}
    scoped = defaultdict(list)
    for run in sorted(accepted, key=lambda r: (r["observed_at"], r["run_id"]), reverse=True):
        touched = set()
        for rid in run.get("attempted_routes") or []:
            if rid not in routes:
                continue
            route = routes[rid]
            touched.add(("route", rid))
            touched.add(("provider_account", route["provider"], route["account_id"]))
        for scope in touched:
            if run["run_id"] not in scoped[scope]:
                scoped[scope].append(run["run_id"])
    return {scope: tuple(runs) for scope, runs in scoped.items()}


def rate_edit_plan(changes, config, *, selected=(), automatic=False, deferred=()):
    """Exact increase choices authorize only current reconstructed offers."""
    from citypods.provider_catalog.apply import SOURCE_PATHS, EditPlan
    from citypods.provider_catalog.evidence import digest

    selected = set(selected)
    applied = tuple(
        c
        for c in changes
        if (automatic and c.action == "tighten")
        or (not automatic and c.action == "offer_increase" and c.choice in selected)
    )
    unavailable = tuple(sorted(selected - {c.choice for c in applied}))
    return EditPlan(
        config.base_commit,
        tuple((p, digest(config.texts[p])) for p in SOURCE_PATHS),
        rate_changes=applied,
        proposal_kind="limits",
        applied=tuple(
            c.choice
            if c.action == "offer_increase"
            else f"{c.target}/{c.metric}: tighten {c.old} to {c.new}"
            for c in applied
        ),
        deferred=(
            *deferred,
            *[f"{choice}: current verified offer unavailable" for choice in unavailable],
        ),
    )


def availability_suspect_routes(failures, limits, state, *, today):
    """Routes the Worker saw retired, forbidden or missing today, for an immediate health check.

    Counters are per status. A 410 or 403 is one demonstration of a retired or unentitled route,
    so two are enough; a 404 is usually a transient upstream fault, so it needs three. A 401 is an
    account credential problem, not a route one, and is not exposed. This only schedules an
    independent probe; the probe, not the counter, decides whether the route is dead.
    """
    thresholds = {"route_gone": 2, "route_forbidden": 2, "route_not_found": 3}
    configured = {r["route_id"] for r in limits.get("routes") or []}
    checked = state.get("route_checks") or {}
    return {
        row["route_id"]
        for row in failures
        if isinstance(row, dict)
        and row.get("route_id") in configured
        and checked.get(row["route_id"]) != today.isoformat()
        and row.get("utc_day") == today.isoformat()
        and type(row.get("count")) is int
        and row["count"] >= thresholds.get(row.get("failure_class"), 10**9)
    }


def stale_health_routes(limits, state, *, today, days=7):
    """The least recently health-checked routes, enough that every route is seen within `days`.

    Deterministic and self-correcting: a route never checked, or checked longest ago, goes first,
    so a missed day or a newly added route is covered by the next run. Routes already checked
    today are left alone, as are paused (`rpd` 0) and non-chat routes (the health loop skips those).
    """
    checks = state.get("route_checks") or {}
    seen_physical = set()
    deduped = []
    for r in limits.get("routes") or []:
        if not isinstance(r, (dict, Mapping)):
            continue
        phys = (r.get("provider"), r.get("account_id"), r.get("upstream_model"))
        if all(phys):
            if phys in seen_physical:
                continue
            seen_physical.add(phys)
        deduped.append(r)
    active = sorted(
        (r for r in deduped if r.get("rpd") != 0 and route_speaks_chat(r)),
        key=lambda r: str(r["route_id"]),
    )
    batch = max(1, -(-len(active) // days))
    # Ties (no stored check dates, e.g. before any rolling issue exists) rotate with the date, so
    # a run that persists nothing still walks through every route instead of repeating the first.
    start = (today.toordinal() * batch) % max(1, len(active))
    ranked = sorted(
        (
            (
                str(checks.get(str(r["route_id"])) or ""),
                (i - start) % len(active),
                str(r["route_id"]),
            )
            for i, r in enumerate(active)
            if checks.get(str(r["route_id"])) != today.isoformat()
        )
    )
    return {rid for _, _, rid in ranked[:batch]}


def early_rate_routes(failures, limits, state, *, today):
    """Today's existing UTC counters schedule observations only, at most once per route/day."""
    configured = {r["route_id"] for r in limits.get("routes") or []}
    counts = defaultdict(dict)
    for failure in failures:
        if not isinstance(failure, dict):
            continue
        rid, kind, count = (failure.get(k) for k in ("route_id", "failure_class", "count"))
        if (
            rid in configured
            and kind in {"own_rpm", "own_tpm", "unknown_429"}
            and failure.get("utc_day") == today.isoformat()
            and type(count) is int
            and count > 0
        ):
            counts[rid][kind] = max(counts[rid].get(kind, 0), count)
    return {
        rid
        for rid, classes in counts.items()
        if sum(classes.values()) >= 3
        and (state.get("route_checks") or {}).get(rid) != today.isoformat()
    }


@dataclass(frozen=True)
class ContextSearchState:
    """One comparable bracket, using provider counts rather than local prompt estimates."""

    identity_digest: str
    dimension: str
    success: ContextObservation | None = None
    rejection: ContextObservation | None = None
    rate_rejection: ContextObservation | None = None
    next_target: int | None = None
    status: str = "baseline"
    last_attempted_at: str | None = None
    count_pairs: tuple[tuple[int, int], ...] = ()

    def __post_init__(self):
        if self.dimension not in {"input", "output"} or self.status not in {
            "baseline",
            "exploring",
            "refining",
            "rate_refining",
            "rate_converged",
            "retrying",
            "converged",
            "budget_limited",
            "uncertain",
            "unsupported",
        }:
            raise ValueError("invalid context state")
        if (
            len(self.count_pairs) > 16
            or any(
                type(value) is not int or not 0 < value <= 2**53 - 1
                for pair in self.count_pairs
                for value in pair
            )
            or any(len(pair) != 2 for pair in self.count_pairs)
        ):
            raise ValueError("invalid context count mapping")
        if self.next_target is not None and (
            type(self.next_target) is not int or not 0 < self.next_target <= 2**53 - 1
        ):
            raise ValueError("invalid context target")
        if self.status == "retrying" and self.next_target is None:
            raise ValueError("retrying context state requires its prior target")
        for observation in (self.success, self.rejection, self.rate_rejection):
            if observation is not None and (
                observation.identity_digest != self.identity_digest
                or observation.dimension != self.dimension
            ):
                raise ValueError("incompatible context state reference")


def _context_count(observation):
    if observation.count_basis == "combined_reserved":
        return observation.reported_input + observation.requested_output
    if observation.count_basis == "combined_generated":
        return observation.reported_total
    return (
        observation.reported_input
        if observation.dimension == "input"
        else observation.reported_output
    )


def _context_converged(success, rejection):
    lower, upper = _context_count(success), rejection.reported_ceiling
    width = upper - lower
    return width > 0 and (width <= 128 or width * 200 <= lower)


def _rate_probe_converged(success, rejection):
    lower = _context_count(success)
    upper = rejection.rate_limit_requested_tokens
    width = upper - lower
    return width > 0 and (width <= 128 or width * 200 <= lower)


def context_rate_wait_ms(observation):
    """Choose a bounded wait from the quota the provider says was exhausted."""
    wait_ms = max(60_000, observation.retry_after_ms or 0)
    if observation.rate_limit_requested_tokens is not None:
        return max(wait_ms, observation.rate_limit_reset_tokens_ms or 0)
    resets = []
    if observation.rate_limit_remaining_tokens == 0:
        resets.append(observation.rate_limit_reset_tokens_ms or 0)
    if observation.rate_limit_remaining_requests == 0:
        resets.append(observation.rate_limit_reset_requests_ms or 0)
    return max([wait_ms, *resets])


def advance_context_state(state, observation):
    """Update only a compatible actual-count bracket; failures never fabricate progress."""
    from dataclasses import replace

    if (
        observation.identity_digest != state.identity_digest
        or observation.dimension != state.dimension
    ):
        raise ValueError("incompatible context observation")
    attempted = replace(state, last_attempted_at=observation.observed_at)
    if observation.rate_limit_requested_tokens is not None:
        lower = _context_count(state.success) if state.success else 0
        requested = observation.rate_limit_requested_tokens
        if requested <= lower:
            return attempted
        previous = state.rate_rejection
        if previous and previous.rate_limit_requested_tokens <= requested:
            return attempted
        updated = replace(
            attempted,
            rate_rejection=observation,
            status="rate_refining",
        )
        if state.success and _rate_probe_converged(state.success, observation):
            updated = replace(updated, status="rate_converged")
        return updated
    reference = state.success or state.rejection
    if (
        reference
        and reference.count_basis != observation.count_basis
        and observation.count_basis != "unknown"
    ):
        return replace(attempted, status="uncertain")
    if observation.outcome == "unsupported":
        return replace(attempted, status="unsupported")
    if observation.outcome != "verified":
        # A documented size rejection is independently useful, unlike quota/transport errors.
        if observation.evidence_kind != "size_rejection" or observation.outcome != "inconclusive":
            return attempted
        if observation.count_basis not in {
            state.dimension,
            "combined_reserved",
            "combined_generated",
        }:
            return replace(attempted, status="uncertain")
        if state.success and observation.reported_ceiling <= _context_count(state.success):
            return replace(attempted, status="uncertain", rejection=observation)
        if state.rejection and observation.reported_ceiling >= state.rejection.reported_ceiling:
            return attempted
        updated = replace(attempted, rejection=observation, status="refining")
        if state.success and _context_converged(state.success, observation):
            updated = replace(updated, status="converged")
        return updated
    pairs = state.count_pairs
    if observation.local_input_estimate > 0 and observation.reported_input:
        pairs = (*pairs, (observation.local_input_estimate, observation.reported_input))[-16:]
    if (
        observation.reported_input is None
        or observation.reported_input > observation.reserved_input
        or (
            observation.reported_output is not None
            and observation.reported_output > observation.requested_output
        )
    ):
        return replace(attempted, count_pairs=pairs, status="uncertain")
    expected_kind = "processed_input" if state.dimension == "input" else "generated_output"
    if observation.evidence_kind != expected_kind:
        return replace(attempted, status="uncertain")
    count = _context_count(observation)
    if state.success and count <= _context_count(state.success):
        return replace(attempted, count_pairs=pairs, status="uncertain")
    rejection = state.rejection
    if rejection and count > rejection.reported_ceiling:
        rejection = (
            None  # fresh success supersedes the old active rejection, not diagnostic history
        )
    elif rejection and count == rejection.reported_ceiling:
        return replace(attempted, count_pairs=pairs, status="uncertain")
    rate_rejection = state.rate_rejection
    if rate_rejection and count >= rate_rejection.rate_limit_requested_tokens:
        rate_rejection = None  # an accepted request supersedes the prior rate-limit hint
    status = "exploring"
    if rate_rejection:
        status = (
            "rate_converged"
            if _rate_probe_converged(observation, rate_rejection)
            else "rate_refining"
        )
    elif rejection:
        status = "converged" if _context_converged(observation, rejection) else "refining"
    return replace(
        attempted,
        success=observation,
        rejection=rejection,
        rate_rejection=rate_rejection,
        count_pairs=pairs,
        next_target=None,
        status=status,
    )


def next_context_probe(state, limits, budget):
    """Keep an unfit desired target rather than repeating a smaller budget-capped experiment."""
    from dataclasses import replace

    if state.status == "unsupported":
        return state
    if state.status == "rate_converged":
        # The bracket is sufficiently narrow for this run. Reopen exploration next run so a
        # changed provider token bucket can still demonstrate topping-off headroom.
        state = replace(state, rate_rejection=None, status="exploring")
    if state.status == "uncertain":
        # The caller stops this run on uncertainty; its next weekly scan revalidates baseline.
        state = replace(
            state,
            success=None,
            rejection=None,
            rate_rejection=None,
            next_target=None,
            status="baseline",
        )
    if state.status == "retrying":
        target = state.next_target
        status = "retrying"
    elif state.success is None:
        if state.rate_rejection:
            target = state.rate_rejection.rate_limit_requested_tokens // 2
            status = "rate_refining"
        elif state.rejection:
            target = state.rejection.reported_ceiling // 2
            status = "refining"
        else:
            target = state.next_target or limits["baseline"]
            status = "baseline"
    elif state.rate_rejection and state.status != "rate_converged":
        lower = _context_count(state.success)
        upper = state.rate_rejection.rate_limit_requested_tokens
        target = lower + (upper - lower) // 2
        status = "rate_refining"
    elif state.rejection and state.status != "converged":
        target = (_context_count(state.success) + state.rejection.reported_ceiling) // 2
        status = "refining"
    else:
        factor = Fraction(11, 10) if state.rejection else Fraction(3, 2)
        target = -(-(_context_count(state.success) * factor.numerator) // factor.denominator)
        status = "exploring"
    per_call_input, per_call_output = (524288, 256) if state.dimension == "input" else (2048, 32768)
    input_size = target if state.dimension == "input" else limits["opposite_reservation"]
    output_size = limits["opposite_reservation"] if state.dimension == "input" else target
    if (
        input_size > min(per_call_input, budget["remaining_input"])
        or output_size > min(per_call_output, budget["remaining_output"])
        or budget["remaining_requests"] <= 0
        or budget.get("route_requests", 0) >= budget.get("route_limit", 6)
        or budget.get("remaining_seconds", 3600) < 205
    ):
        status = "budget_limited"
    return replace(state, next_target=target, status=status)


def context_input_ratio(state, prior):
    """Fixture-local maximum observed correction and existing prior, without another buffer."""
    if isinstance(prior, bool) or not 0 < prior < float("inf"):
        raise ValueError("invalid configured context ratio")
    return max(
        [
            Fraction(str(prior)),
            *(Fraction(count, estimate) for estimate, count in state.count_pairs),
        ]
    )


def plan_context_scan(limits, rotation):
    """All configured free routes, never-attempted first; untrusted rotation grants no evidence."""
    # Chat measurement only: a non-chat route (JEV's systemone endpoint) has no chat context to
    # measure and would otherwise be reported as permanently deferred (review/53 PR2).
    routes = [
        r
        for r in limits.get("routes") or []
        if r.get("free") is True and r.get("rpd") != 0 and route_speaks_chat(r)
    ]
    if len(routes) > 128:
        raise ValueError("context identity coverage exceeds reviewed bound")

    def order(route):
        stamp = rotation.get(route["route_id"])
        try:
            value = datetime.fromisoformat(stamp)
            if value.tzinfo is None:
                raise ValueError("missing rotation timezone")
            return (1, value.astimezone(UTC), route["route_id"])
        except (TypeError, ValueError):
            return (0, datetime.min.replace(tzinfo=UTC), route["route_id"])

    return tuple(sorted(routes, key=order))


def _replay_context_history(identity, dimension, values):
    """Restart uncertain brackets at a later weekly run; older proof remains diagnostic only."""
    from dataclasses import replace

    state = ContextSearchState(identity, dimension)
    active, previous_run = [], None
    for observation in sorted(values, key=lambda o: (o.observed_at, o.run_id, o.attempt_id)):
        if state.status == "uncertain" and observation.run_id != previous_run:
            state = replace(
                state,
                success=None,
                rejection=None,
                rate_rejection=None,
                next_target=None,
                status="baseline",
            )
            active = []
        state = advance_context_state(state, observation)
        active.append(observation)
        previous_run = observation.run_id
    return state, active


def context_history_states(history, *, now):
    """Rebuild bounded brackets from authenticated unexpired observations, never issue summaries."""
    groups = defaultdict(list)
    for observation in history:
        try:
            stamp = datetime.fromisoformat(observation.observed_at)
        except (ValueError, TypeError):
            continue
        if stamp.tzinfo is None or not now - timedelta(days=90) <= stamp <= now:
            continue
        groups[(observation.identity_digest, observation.dimension)].append(observation)
    if len(groups) > 128:
        raise ValueError("context identity coverage exceeds reviewed bound")
    states = {}
    for key, values in groups.items():
        state, _active = _replay_context_history(*key, values)
        states[key] = state
    return states


def context_choice(change):
    rid, field, old, new, stamp = change
    before = "null" if old is None else str(old)
    return f"`{rid}`: set `{field}` from {before} to {new} <!-- context {stamp} -->"


def edit_key(change):
    """What a tick approves: route, field, old and new value, plus a window raise's ceiling.

    A window raise's digest starts with a digest of the ceiling it also sets, so that companion
    edit is part of the approval while newer evidence for the same edit is not.
    """
    rid, field, old, new, stamp = change
    return rid, field, old, new, stamp[:16] if field == "input_context_limit" else ""


def context_cap_changes(history, config, *, now):
    """Explicit reviewed cap offers from two compatible successful weekly runs, without a buffer."""
    from dataclasses import asdict

    from citypods.provider_catalog.evidence import context_identity, digest
    from citypods.provider_catalog.probe import chat_url
    from citypods.provider_catalog.registry import rules_for

    states = context_history_states(history, now=now)
    routes = {r["route_id"]: r for r in config.get("routes", [])}
    changes = []
    for (identity, dimension), state in states.items():
        if state.success is None or state.status in {"uncertain", "unsupported"}:
            continue
        success = state.success
        route = routes.get(success.route_id)
        if not route or route.get("free") is not True or route.get("rpd") == 0:
            continue
        cfg = config["providers"][route["provider"]]
        current = context_identity(
            route,
            cfg,
            dimension=dimension,
            count_basis=success.count_basis,
            parser_version="chat-usage-v1",
            opposite_reservation=256 if dimension == "input" else 2048,
            gateway_path=chat_url(rules_for(route["provider"]), cfg),
        )
        if current != identity or success.count_basis == "combined_generated":
            continue
        retained = sorted(
            (o for o in history if o.identity_digest == identity and o.dimension == dimension),
            key=lambda o: (o.observed_at, o.run_id, o.attempt_id),
        )[-16:]
        _state, retained = _replay_context_history(identity, dimension, retained)
        compatible = [
            o
            for o in retained
            if o.identity_digest == identity
            and o.dimension == dimension
            and o.outcome == "verified"
            and o.evidence_kind
            == ("processed_input" if dimension == "input" else "generated_output")
            and o.count_basis == success.count_basis
            and o.reported_input is not None
            and o.reported_input <= o.reserved_input
            and o.reported_output is not None
            and o.reported_output <= o.requested_output
        ]
        fresh = []
        for observation in compatible:
            stamp = datetime.fromisoformat(observation.observed_at)
            if stamp.tzinfo is not None and now - timedelta(days=90) <= stamp <= now:
                fresh.append(observation)
        weeks = {
            (
                datetime.fromisoformat(o.observed_at).date()
                - timedelta(days=datetime.fromisoformat(o.observed_at).weekday())
            )
            for o in fresh
        }
        if len({o.run_id for o in fresh}) < 2 or len(weeks) < 2:
            continue
        value = _context_count(success)
        window = route.get("input_context_limit")
        if type(window) is not int or window <= 0:
            continue
        field = "hard_input_ceiling" if dimension == "input" else "output_context_limit"
        if dimension == "input":
            production_output = route.get("output_context_limit")
            if type(production_output) is not int or production_output <= 0:
                continue
            if success.count_basis == "combined_reserved":
                value -= production_output
            # With no ceiling the input cap is already what each request's own output
            # reservation leaves of the window. Writing the clamped value would not raise
            # anything and would cut requests that reserve less than the route's output limit.
            if route.get(field) is None and value >= window - production_output:
                continue
            value = min(value, window - production_output)
        else:
            value = min(value, window)
        # Unsupported plugins cannot turn an old or fabricated endpoint basis into a config offer.

        from citypods.provider_catalog.probe import build_context_request
        from citypods.provider_catalog.rules import context_parser_support

        check = build_context_request(
            route,
            cfg,
            rules_for(route["provider"]),
            dimension=dimension,
            target=1000,
            ratio=1,
            attempt_ordinal=1,
            nonce="offline-support-check-" * 2,
        )
        supported, _reason = context_parser_support(rules_for(route["provider"]), check)
        # The current chat parsers declare per-dimension usage, not combined-window semantics.
        # Future combined-window support must provide its own documented parser fixtures.
        if not supported or success.count_basis != check.dimension or value <= 0:
            continue
        old = route.get(field)
        if old is not None and (type(old) is not int or old <= 0):
            continue
        if old == value:
            continue
        planned = next_context_probe(
            state,
            {
                "baseline": value,
                "opposite_reservation": 256 if dimension == "input" else 2048,
            },
            {
                "remaining_input": 2097152,
                "remaining_output": 131072,
                "remaining_requests": 24,
            },
        )
        if (
            old is not None
            and value < old
            and (planned.status == "budget_limited" or state.rejection is None)
        ):
            # A success is only a lower bound; reducing a cap requires a parsed rejection.
            continue
        if old is not None and value < old and not _rejections_on_two_days(retained, old):
            # Review/54 §8.14.C: one rejection is not enough to lower a cap; a second run on a
            # different UTC day must also be refused below it.
            continue
        stamp = digest(
            {
                "identity": identity,
                "observations": [asdict(o) for o in fresh],
                "rejection": asdict(state.rejection) if state.rejection else None,
                "production_output": route.get("output_context_limit"),
                "window": window,
                "value": value,
            }
        )
        changes.append((route["route_id"], field, old, value, stamp))
    return tuple(sorted(changes))


def compiled_tpm(route, config):
    """The route's effective compiled tpm after review/69 rate-buffer scaling."""
    tpm = route.get("tpm")
    if (
        isinstance(tpm, bool)
        or not isinstance(tpm, (int, float))
        or not math.isfinite(tpm)
        or tpm <= 0
    ):
        return None
    multiplier = 1.0
    for key in ("token_estimate_buffer", "split_cap_multiplier"):
        value = config.get(key, 1.0) if isinstance(config, Mapping) else 1.0
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 < value <= 1
        ):
            multiplier = 1.0
            break
        multiplier *= value
    scaled = tpm * multiplier
    return int(math.floor(scaled)) if scaled >= 1 else scaled


def context_edit_plan(
    changes, config, *, selected=(), deferred=(), history=(), now=None, details=None
):
    """Every context edit requires its exact freshly reconstructed maintainer selection.

    ``details`` is the re-measure review's per-choice record; a window raise reads the ceiling it
    also sets from there.
    """
    # A tick approves an edit (edit_key). The digest changes whenever a newer measurement
    # supports the same edit, so it does not have to match.
    from citypods.provider_catalog.apply import SOURCE_PATHS, EditPlan, parse_context_choice
    from citypods.provider_catalog.evidence import digest

    wanted = {edit_key(parse_context_choice(s)): s for s in selected}
    chosen = tuple(c for c in changes if edit_key(c) in wanted)
    missing = sorted(
        choice for key, choice in wanted.items() if key not in {edit_key(c) for c in chosen}
    )
    routes_by_id = {
        r.get("route_id"): r for r in config.limits.get("routes", []) if isinstance(r, Mapping)
    }
    blocked = set()
    for route in config.limits.get("routes", []):
        fields = {c[1]: c[3] for c in chosen if c[0] == route["route_id"]}
        if (
            set(fields) == {"hard_input_ceiling", "output_context_limit"}
            and fields["hard_input_ceiling"] + fields["output_context_limit"]
            > route["input_context_limit"]
        ):
            blocked.add(route["route_id"])
    chosen = tuple(c for c in chosen if c[0] not in blocked)
    chosen, unproven = _expand_window_raises(chosen, routes_by_id, details or {})
    notes = []
    for rid, field, _old, new, _stamp in chosen:
        route = routes_by_id.get(rid) or {}
        tpm = compiled_tpm(route, config.limits)
        if field == "hard_input_ceiling" and tpm is not None and new > tpm:
            notes.append(
                f"Set/raise `{rid}` `burst_tokens` to {new} for hard_input_ceiling above "
                f"tpm {tpm}; the ledger reserves input plus output, so the request output "
                "reservation reduces the maximum admissible input below that credit."
            )
    if history and now is not None:
        states = context_history_states(history, now=now)
        for rid, field, _old, _new, _stamp in chosen:
            if field == "input_context_limit":
                continue  # the ceiling it sets carries the input evidence
            dimension = "input" if field == "hard_input_ceiling" else "output"
            state = next(
                (
                    s
                    for s in states.values()
                    if s.dimension == dimension and s.success and s.success.route_id == rid
                ),
                None,
            )
            if state:
                upper = state.rejection.reported_ceiling if state.rejection else "unbounded"
                planned = next_context_probe(
                    state,
                    {
                        "baseline": _new,
                        "opposite_reservation": 256 if dimension == "input" else 2048,
                    },
                    {
                        "remaining_input": 2097152,
                        "remaining_output": 131072,
                        "remaining_requests": 24,
                    },
                )
                notes.append(
                    f"Evidence {rid}/{dimension}: provider basis {state.success.count_basis}; "
                    f"reasoning {state.success.reasoning_basis}; "
                    f"interval [{_context_count(state.success)}, {upper}]; status {state.status}. "
                    f"Observed {state.success.observed_at}; provider input/output "
                    f"{state.success.reported_input}/{state.success.reported_output}, "
                    f"reserved input/output {state.success.reserved_input}/"
                    f"{state.success.requested_output}. Next target {planned.next_target} "
                    f"({planned.status}). "
                    "Full production output/window guards retained."
                )
    return EditPlan(
        config.base_commit,
        tuple((p, digest(config.texts[p])) for p in SOURCE_PATHS),
        context_changes=chosen,
        proposal_kind="context",
        applied=(*tuple(context_choice(c) for c in chosen), *notes),
        deferred=(
            *deferred,
            *(
                f"{rid}: selected input/output caps exceed retained context window"
                for rid in blocked
            ),
            *(f"{c}: current verified context offer unavailable" for c in missing),
            *(f"{c}: current verified context offer unavailable" for c in unproven),
        ),
    )


def _expand_window_raises(chosen, routes_by_id, details):
    """Each selected window raise also sets the route's ``hard_input_ceiling`` to what was served.

    It replaces any other selected ceiling change for that route. A raise whose ceiling cannot be
    read is returned as unproven instead.
    """
    raises, unproven = {}, []
    for change in chosen:
        if change[1] == "input_context_limit":
            ceiling = (details.get(context_choice(change)) or {}).get("ceiling")
            if type(ceiling) is int and ceiling > 0:
                raises[change[0]] = (change, ceiling)
            else:
                unproven.append(context_choice(change))
    edits = [
        c
        for c in chosen
        if c[1] != "input_context_limit" and not (c[1] == "hard_input_ceiling" and c[0] in raises)
    ]
    for rid, (change, ceiling) in raises.items():
        edits.append(change)
        old = (routes_by_id.get(rid) or {}).get("hard_input_ceiling")
        if old is None or ceiling > old:
            edits.append((rid, "hard_input_ceiling", old, ceiling, change[4]))
    return tuple(sorted(edits, key=lambda c: (c[0], c[1]))), tuple(unproven)


def _rejections_on_two_days(observations, cap):
    """Parsed rejections below ``cap`` from at least two runs on two distinct UTC days."""
    rejected = [
        o
        for o in observations
        if getattr(o, "reported_ceiling", None) is not None and o.reported_ceiling < cap
    ]
    days = {datetime.fromisoformat(o.observed_at).astimezone(UTC).date() for o in rejected}
    return len(days) >= 2 and len({o.run_id for o in rejected}) >= 2


# Review/54 §8.14: the weekly full run re-measures configured routes' input/output caps.
REMEASURE_INTERVAL_DAYS = 28
REDUCTION_WINDOW_DAYS = 28
REMEASURE_AXES = ("input", "output")
REMEASURE_FIELDS = {"input": "hard_input_ceiling", "output": "output_context_limit"}
# A typed context_length limit is a refusal statement, not a served size: offer below it.
TYPED_LIMIT_HEADROOM_PERCENT = 95
# Observations carry their session, not their run. No reconcile job runs longer than the 360-minute
# weekly timeout, so two sessions this far apart cannot share a run.
REDUCTION_MIN_SEPARATION = timedelta(hours=6)


@dataclass(frozen=True)
class SessionAxisResult:
    """One discovery session's verified bracket on one axis of one identity."""

    session_id: str
    observed_at: datetime
    admitted: int | None
    refused: int | None
    hint: int | None
    basis: str | None
    control: str | None
    admissions: tuple[int, ...]

    @property
    def day(self):
        return self.observed_at.date()


@dataclass(frozen=True)
class ReductionObservation:
    session_id: str
    observed_at: datetime
    candidate: int
    bound: int
    basis: str | None
    control: str | None
    admitted: int | None = None

    @property
    def day(self):
        return self.observed_at.date()


@dataclass(frozen=True)
class RemeasureReview:
    """Offers in the `/apply` context-choice tuple shape plus what the issue and PR explain."""

    changes: tuple
    details: Mapping[str, Mapping]
    pending: tuple
    due: tuple


def remeasure_identity(route, config):
    """The discovery identity a configured route is measured under (its own account)."""
    from citypods.provider_catalog.discovery import discovery_identity
    from citypods.provider_catalog.probe import chat_url
    from citypods.provider_catalog.registry import rules_for
    from citypods.provider_catalog.rules import general_discovery_rules

    cfg = (config.get("providers") or {})[route["provider"]]
    rules = general_discovery_rules(rules_for(route["provider"]))
    return discovery_identity(
        route["provider"], str(route["account_id"]), route["upstream_model"], chat_url(rules, cfg)
    )


def remeasure_eligible(route, config):
    """Free, enabled chat routes with a configured account and a known context window."""
    cfg = (config.get("providers") or {}).get(route.get("provider"))
    if not isinstance(cfg, Mapping):
        return False
    accounts = {str(a.get("id")) for a in cfg.get("accounts") or [] if isinstance(a, Mapping)}
    window = route.get("input_context_limit")
    return (
        route.get("free") is True
        and route.get("rpd") != 0
        and route_speaks_chat(route)
        and str(route.get("account_id")) in accounts
        and type(window) is int
        and window > 0
    )


def remeasure_current_cap(route, axis):
    """The configured cap a re-measurement compares against (None when the route has none)."""
    window = route.get("input_context_limit")
    output = route.get("output_context_limit")
    if axis == "output":
        return output if type(output) is int and output > 0 else None
    ceiling = route.get("hard_input_ceiling")
    if type(ceiling) is int and ceiling > 0:
        return ceiling
    if type(window) is int and type(output) is int and 0 < output < window:
        return window - output
    return None


def remeasure_parser_version(route):
    """The discovery parser version current rules record for the route's provider, or None."""
    from citypods.provider_catalog.registry import rules_for
    from citypods.provider_catalog.rules import general_discovery_rules

    try:
        return general_discovery_rules(rules_for(route["provider"])).discovery_parser_version
    except (KeyError, ValueError, TypeError):
        return None


def session_axis_results(history, identity, axis, parser_version=None):
    """Per-session verified brackets for one identity and axis, oldest first.

    With ``parser_version``, only observations from the current parser and fixture count, as for
    new-route discovery.
    """
    from citypods.provider_catalog.discovery import Bracket

    sessions = defaultdict(list)
    for item in history:
        if (
            item.request.identity == identity
            and item.request.axis == axis
            and (
                parser_version is None
                or (
                    item.request.parser_version == parser_version
                    and item.request.fixture_version == "discovery-v1"
                )
            )
        ):
            sessions[item.request.session_id].append(item)
    rows = []
    for session_id, items in sessions.items():
        items.sort(key=lambda o: (o.observed_at, o.request.attempt_id))
        bracket = Bracket(axis, 1)
        for item in items:
            if item.outcome == "admitted" and not item.verified:
                continue  # an unverified success is not a served size
            bracket.observe(item)
        accepted = bracket.basis
        admissions = tuple(
            sorted(
                item.coordinate
                for item in items
                if item.outcome == "admitted"
                and item.verified
                and item.coordinate is not None
                and item.count_basis == accepted
            )
        )
        hints = [i.target_limit_hint for i in items if i.target_limit_hint]
        stamps = [datetime.fromisoformat(i.observed_at).astimezone(UTC) for i in items]
        rows.append(
            SessionAxisResult(
                session_id=session_id,
                observed_at=max(stamps),
                admitted=bracket.lower,
                refused=bracket.upper,
                hint=min(hints) if hints else None,
                basis=bracket.basis,
                control=bracket.control,
                admissions=admissions,
            )
        )
    return sorted(rows, key=lambda r: (r.observed_at, r.session_id))


# A confirmed bracket older than this is searched again from the configured cap.
CONFIRM_MAX_AGE_DAYS = 56


def confirmation_history(history, identity, axis, parser_version, cap, now):
    """The verified observations of the newest session when it already brackets ``cap`` tightly.

    Given as the search's history, they make it re-test that session's admitted size twice and
    keep its refusal (the search's existing resume rule), so an unchanged cap is confirmed in two
    calls instead of a fresh search from the cap. Only the newest session counts, and only when it
    converged (admitted below refused within the search's width), admitted at least ``cap`` (so
    re-testing it also tests the cap) and is recent. A refusal at that size ends the shortcut and
    the search continues as a fresh one. Otherwise ``()``: the search starts at the cap.
    """
    if cap is None:
        return ()
    results = session_axis_results(history, identity, axis, parser_version)
    if not results:
        return ()
    newest = results[-1]
    if newest.admitted is None or newest.refused is None or newest.admitted < cap:
        return ()
    if not 0 < newest.refused - newest.admitted <= max(1, math.ceil(newest.admitted / 200)):
        return ()
    if now - newest.observed_at > timedelta(days=CONFIRM_MAX_AGE_DAYS):
        return ()
    return tuple(
        item
        for item in history
        if item.request.session_id == newest.session_id
        and item.request.identity == identity
        and item.request.axis == axis
        and item.outcome in {"admitted", "refused"}
        and item.verified
    )


def reduction_observation(result, cap):
    """A session that, on this axis, was refused at or below ``cap`` (§8.14.C), else None.

    Timeouts, slow successes, 429s and outages never reach the bracket or the typed hint, so they
    can never count here.
    """
    if cap is None:
        return None
    bounds = []
    if result.refused is not None and result.refused <= cap:
        bounds.append(result.refused)
    if result.hint is not None and result.hint < cap:
        bounds.append(result.hint)
    if not bounds:
        return None
    bound = min(bounds)
    if result.admitted is not None and result.admitted < bound:
        candidate = result.admitted
    else:
        candidate = bound * TYPED_LIMIT_HEADROOM_PERCENT // 100
    if candidate <= 0:
        return None
    return ReductionObservation(
        result.session_id,
        result.observed_at,
        candidate,
        bound,
        result.basis,
        result.control,
        result.admitted,
    )


def _comparable(first, second):
    """Same count basis and control, where both sessions recorded one."""
    return all(
        a is None or b is None or a == b
        for a, b in ((first.basis, second.basis), (first.control, second.control))
    )


def reductions_consistent(first, second):
    """Each candidate lies below the other's refused bound (§8.14.C)."""
    return max(first.candidate, second.candidate) < min(first.bound, second.bound)


def reduction_state(results, cap, *, now):
    """(confirmed pair or None, pending observation or None) within the reduction window."""
    since = now - timedelta(days=REDUCTION_WINDOW_DAYS)
    last, confirmed = None, None
    for result in results:
        if not since <= result.observed_at <= now:
            continue
        if cap is not None and any(size >= cap for size in result.admissions):
            last, confirmed = None, None  # a served size at the cap resets a pending reduction
            continue
        observation = reduction_observation(result, cap)
        if observation is None:
            continue
        if (
            last is not None
            and last.day != observation.day
            and observation.observed_at - last.observed_at > REDUCTION_MIN_SEPARATION
            and last.session_id != observation.session_id
            and _comparable(last, observation)
            and reductions_consistent(last, observation)
        ):
            confirmed = (last, observation)
        else:
            confirmed = None  # inconsistent: the newer observation becomes the pending one
        last = observation
    return confirmed, (None if confirmed else last)


def _clip_remeasured(route, axis, value, kind):
    """Keep input plus output inside the route's window (§8.14.B)."""
    window = route.get("input_context_limit")
    if type(window) is not int or window <= 0:
        return None
    if axis == "input":
        output = route.get("output_context_limit")
        if type(output) is not int or output <= 0 or output >= window:
            return None
        return min(value, window - output)
    ceiling = route.get("hard_input_ceiling")
    if type(ceiling) is int and 0 < ceiling < window:
        # A ceiling plus the current output limit can already exceed the window (every route
        # added from a measurement is like this). The window then does not bound the pair, and
        # clipping a reduction to what the ceiling leaves would cut output to a few hundred.
        current = route.get("output_context_limit")
        if kind == "reduction" and type(current) is int and current > window - ceiling:
            return min(value, window)
        return min(value, window - ceiling)
    return min(value, window)


def _served_output(history, identity, session_id, admitted):
    """Output generated by the admission of ``admitted`` input tokens, on a pure input basis."""
    generated = [
        item.reported_output or 0
        for item in history
        if item.request.identity == identity
        and item.request.axis == "input"
        and item.request.session_id == session_id
        and item.outcome == "admitted"
        and item.verified
        and item.coordinate == admitted
        and item.count_basis in {"input", "prompt_tokens"}
    ]
    return max(generated) if generated else None


def _raise_value(result, cap):
    """Two verified served sizes beyond the cap by more than the bracket width, else None."""
    if cap is None:
        above = list(result.admissions)
    else:
        width = max(1, -(-cap // 200))
        above = [size for size in result.admissions if size > cap + width]
    return max(above) if len(above) >= 2 else None


def _recent_raise(recent, cap):
    """(value, session) from the newest recent session that shows a raise, or None.

    A later session that learned less (a quota error, one admission) does not withdraw it; a later
    refusal or typed limit at or below the value does.
    """
    refused = math.inf
    for session in sorted(recent, key=lambda r: (r.observed_at, r.session_id), reverse=True):
        value = _raise_value(session, cap)
        refused = min(refused, *(b for b in (session.refused, session.hint) if b), math.inf)
        if value is not None and value < refused:
            return value, session
    return None


def remeasure_review(history, config, *, now):
    """Raises from one session, reductions from two consistent sessions on different days."""
    from citypods.provider_catalog.evidence import digest

    routes = [r for r in config.get("routes") or [] if isinstance(r, Mapping)]
    changes, details, pending, due = [], {}, [], []
    results_cache = {}
    for route in routes:
        if not remeasure_eligible(route, config):
            continue
        try:
            identity = remeasure_identity(route, config)
        except (KeyError, ValueError, TypeError):
            continue
        for axis in REMEASURE_AXES:
            parser_version = remeasure_parser_version(route)
            key = (identity, axis, parser_version)
            if key not in results_cache:
                results_cache[key] = session_axis_results(history, identity, axis, parser_version)
            results = results_cache[key]
            cap = remeasure_current_cap(route, axis)
            if axis == "input" and cap is None:
                continue
            field = REMEASURE_FIELDS[axis]
            recent = [
                r
                for r in results
                if now - timedelta(days=REMEASURE_INTERVAL_DAYS) <= r.observed_at <= now
            ]
            confirmed, waiting = reduction_state(results, cap, now=now)
            if waiting is not None:
                pending.append((route["route_id"], axis, cap, waiting))
            last = max(recent, key=lambda r: r.observed_at) if recent else None
            raised = _recent_raise(recent, cap)
            due.append(
                (
                    0 if waiting is not None else 1,
                    last.observed_at.isoformat() if last else "",
                    route["route_id"],
                    axis,
                    not recent or waiting is not None,
                )
            )
            kind, value, sessions = None, None, ()
            if confirmed is not None:
                kind = "reduction"
                value = max(o.candidate for o in confirmed)
                sessions = confirmed
            elif raised is not None:
                kind, value, sessions = "raise", raised[0], (raised[1],)
            if kind is None:
                continue
            ceiling = None
            window = route["input_context_limit"]
            if kind == "raise" and axis == "input":
                generated = _served_output(history, identity, sessions[0].session_id, value)
                if generated is not None and value + generated > window:
                    # More was served than the configured window holds, so the window is wrong.
                    # Offer what a new route gets: admitted input plus generated output.
                    field, ceiling, value = "input_context_limit", value, value + generated
            if ceiling is None:
                value = _clip_remeasured(route, axis, value, kind)
            old = route.get(field)
            if old is not None and (type(old) is not int or old <= 0):
                continue
            if value is None or value <= 0 or value == old:
                continue
            # A missing ceiling counts as the window's own limit (window minus output): clipping
            # a larger measurement to it is not a raise, and writing it would lower the room of
            # requests that reserve less output than the route allows.
            known = old if old is not None else cap  # an output cap can be unset
            if kind == "raise" and known is not None and value <= known:
                continue
            # With no hard ceiling the effective input cap is window minus output; a cut below it
            # creates the ceiling and is still a reduction.
            if kind == "reduction" and value >= (old if old is not None else cap):
                continue
            stamp = digest(
                {
                    "identity": identity,
                    "axis": axis,
                    "kind": kind,
                    "sessions": [
                        {
                            "session_id": s.session_id,
                            "observed_at": s.observed_at.isoformat(),
                            **(
                                {"candidate": s.candidate, "bound": s.bound}
                                if kind == "reduction"
                                else {"admitted": s.admitted, "refused": s.refused}
                            ),
                        }
                        for s in sessions
                    ],
                    "window": route.get("input_context_limit"),
                    "opposite": route.get(
                        "output_context_limit" if axis == "input" else "hard_input_ceiling"
                    ),
                    "value": value,
                    **({"ceiling": ceiling} if ceiling is not None else {}),
                }
            )
            if ceiling is not None:
                stamp = digest({"ceiling": ceiling})[:16] + stamp[:48]
            change = (route["route_id"], field, old, value, stamp)
            changes.append(change)
            details[context_choice(change)] = {
                "route_id": route["route_id"],
                "field": field,
                "kind": kind,
                "old": old,
                "effective_old": old if old is not None else cap,
                "new": value,
                **({"ceiling": ceiling} if ceiling is not None else {}),
                "sessions": [
                    {
                        "date": s.observed_at.date().isoformat(),
                        "admitted": s.admitted,
                        "refused": s.bound if kind == "reduction" else s.refused,
                        **({"proposed": s.candidate} if kind == "reduction" else {}),
                        "basis": s.basis,
                    }
                    for s in sessions
                ],
            }
    due_rows = tuple(
        (rid, axis) for _p, _t, rid, axis, needed in sorted(due, key=lambda r: r[:3]) if needed
    )
    return RemeasureReview(tuple(sorted(changes)), details, tuple(pending), due_rows)


def remeasure_cap_changes(history, config, *, now):
    return remeasure_review(history, config, now=now).changes


def merge_context_changes(older, remeasured):
    """Union of offers; the re-measure offer wins a route/field both paths offer (§8.14.D)."""
    taken = {(c[0], c[1]) for c in remeasured}
    return tuple(sorted((*remeasured, *(c for c in older if (c[0], c[1]) not in taken))))


def is_reduction(change):
    _rid, _field, old, new, _stamp = change
    return old is not None and new < old


def reduced_caps(changes, details, routes=()):
    """(route, field, effective old, new) for each lowered cap, including an implicit input cap."""
    by_id = {r.get("route_id"): r for r in routes if isinstance(r, Mapping)}
    rows = []
    for change in changes:
        rid, field, old, new, _stamp = change
        detail = details.get(context_choice(change)) or {}
        if detail.get("kind") == "reduction":
            rows.append((rid, field, detail.get("effective_old"), new))
        elif is_reduction(change):
            rows.append((rid, field, old, new))
        elif old is None and field == "hard_input_ceiling" and rid in by_id:
            # The older calibration path can create a ceiling below the implicit window cap.
            effective = remeasure_current_cap(by_id[rid], "input")
            if effective is not None and new < effective:
                rows.append((rid, field, effective, new))
    return tuple(rows)


def remeasure_notes(changes, details):
    """PR lines for chosen re-measured caps: old → new, kind, sessions and count basis."""
    notes = []
    for change in changes:
        detail = details.get(context_choice(change))
        if not detail:
            continue
        sessions = "; ".join(
            f"{s.get('date')}: admitted {s.get('admitted')}, refused {s.get('refused')}"
            + (f", proposes {s['proposed']}" if "proposed" in s else "")
            + f", basis {s.get('basis') or 'unknown'}"
            for s in detail.get("sessions") or []
        )
        old = (
            detail["old"]
            if detail["old"] is not None
            else f"unset (effective {detail.get('effective_old')})"
        )
        also = f", sets hard_input_ceiling to {detail['ceiling']}" if detail.get("ceiling") else ""
        notes.append(
            f"Re-measured `{detail['route_id']}` {detail['field']}: {old} → "
            f"{detail['new']}{also} ({detail['kind']}; {sessions})"
        )
    return tuple(notes)


PRODUCER_REVIEW_LABELS = ("provider-catalog", "area:provider")


def producer_review_title(change):
    rid, field, old, new = change[:4]
    return f"Review producer packet sizes for {rid}: {field} reduced {old} → {new}"


def producer_review_body(change):
    """Review/54 §8.14.D checklist: a lowered cap must not leave producers sending old sizes."""
    rid, field, old, new = change[:4]
    return "\n".join(
        (
            f"`/apply` proposes lowering `{rid}` `{field}` from {old} to {new} after two "
            "consistent re-measurements on different days (review/54 §8.14.C).",
            "",
            "Jobs have stalled when a cap was reduced but producers kept building packets for "
            "the old size. Before closing, confirm:",
            "",
            "- [ ] The compiled limits (`scripts/compile_llm_limits.py` → "
            "`citypods/compute/llm_routes.json`, "
            "`workers/llm-dispatch-v2/src/dispatch_limits.json`) carry the new value "
            "after merge and deploy.",
            "- [ ] Hard-coded Worker caps for the route (`CONTEXT_INPUT_CEILINGS` in "
            "`coordinator.js`) are at or below the new value.",
            "- [ ] Each producer that sizes packets from the route's caps (tags, moments, chapter "
            "locator, judging runner, deferred LLM work) sizes from the compiled value, not a "
            "cached or constant size; queued packets above the new value are re-split or drained.",
            "- [ ] Worker refusal and learned-ceiling counts (review/55) for the route over the "
            "following week show no rise in over-size refusals.",
        )
    )
