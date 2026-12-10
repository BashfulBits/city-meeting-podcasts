"""Stage-side plumbing for the locator time-window split (GH#2651, review/65 section 11 step 4).

Default OFF (``locator_split_enabled``); ``LOCATOR_ROUTING_VERSION`` is not bumped, so an unsplit
episode's recipe and reuse check are untouched and only split-part recipes carry the ``split``
key. The stage calls into this module from exactly one place, the over-cap branch, and only when
the switch is on; with it off the existing "held as deferred" behaviour is unchanged.

Parts are ordinary locator jobs keyed by their own recipe hash, so they need no queue or Worker
change (several jobs per episode already exist elsewhere; ``WorkItem`` supports it). Each run is
idempotent: every part is looked up in the deferred registry (completed and pending parts are
returned as-is by the batch dispatcher, never re-sent) and only missing parts are enqueued, in time
order, each spending a producer slot.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import citypods.chapter_locator as chapter_locator
from citypods.chapter_artifacts import AgendaCandidatesArtifact, recipe_hash
from citypods.chapter_jobs import _response_content, build_locator_job
from citypods.chapter_locator import (
    LOCATOR_CONTRACT,
    LocatorAgendaItem,
    LocatorUnit,
    ensure_locator_contract,
    validate_locator_response_partial,
)
from citypods.chapter_locator_split import (
    LOCATOR_SPLIT_VERSION,
    PART_PROMPT_RESERVE_TOKENS,
    SplitWindow,
    agenda_overhead_tokens,
    merge_part_anchors,
    merged_response_json,
    part_budget,
    plan_split_windows,
)
from citypods.compute.base import InferenceJob, JobHandle, JobResult
from citypods.compute.llm import contract_payload, contract_tokens, dispatch_v2_pack_routes
from citypods.compute.packet_sizing import SizeTier, size_tiers
from citypods.compute.token_count import count_input_tokens


@dataclass(frozen=True)
class SplitPlan:
    windows: tuple[SplitWindow, ...]
    jobs: tuple[InferenceJob, ...]
    part_budget: int
    route_cap: int
    input_tokens: int

    def metadata(self) -> dict[str, Any]:
        """Episode-metadata record (review/65 section 7), next to ``locator_routing_version``."""
        return {
            "version": LOCATOR_SPLIT_VERSION,
            "parts": len(self.windows),
            "part_budget": self.part_budget,
            "route_cap_at_split": self.route_cap,
            "input_tokens": self.input_tokens,
            "part_recipes": [job.recipe_hash for job in self.jobs],
        }


def plan_split(
    *,
    episode_uid: str,
    agenda: AgendaCandidatesArtifact,
    transcript_hash: str,
    units: Sequence[LocatorUnit],
    input_tokens: int,
    max_part_tokens: int | None = None,
    part_token_tier: SizeTier | None = None,
) -> SplitPlan:
    """Windows and part jobs for an over-cap packet. Raises ``ValueError`` if it cannot split."""
    route_cap = chapter_locator.LOCATOR_OVERFLOW_MAX_INPUT_TOKENS
    if route_cap <= 0:
        raise ValueError("no locator overflow route is configured; cannot split")
    if max_part_tokens is not None:
        route_cap = min(route_cap, max_part_tokens)
        if route_cap <= 0:
            raise ValueError("no room for a locator part; cannot split")
    items = [
        LocatorAgendaItem(
            index=item.index,
            title=item.title,
            evidence_text=item.evidence_text,
            locator_cues=item.locator_cues,
            display_ref=item.display_ref,
        )
        for item in agenda.items
        if item.status == "accepted"
    ]
    overhead = agenda_overhead_tokens(items, units)

    def _build(budget: int) -> tuple[list[SplitWindow], tuple[InferenceJob, ...]]:
        windows = plan_split_windows(units, budget=budget, agenda_tokens=overhead)
        if len(windows) < 2:
            raise ValueError("packet does not need a split")
        jobs = tuple(
            build_locator_job(
                episode_uid=episode_uid,
                agenda=agenda,
                transcript_hash=transcript_hash,
                units=units,
                split_window=window,
                split_part_budget=budget,
            )
            for window in windows
        )
        return windows, jobs

    budget = part_budget(route_cap)
    windows, jobs = _build(budget)
    if part_token_tier is not None and part_token_tier.model is not None:
        ensure_locator_contract()
        contract = contract_payload(LOCATOR_CONTRACT)
        floor = overhead + PART_PROMPT_RESERVE_TOKENS
        while True:
            counts = [
                count_input_tokens(part_token_tier.model, job.inputs["messages"], contract)
                for job in jobs
            ]
            worst = max((c for c in counts if c is not None), default=0)
            if worst <= part_token_tier.limit:
                break
            if budget <= floor + 1:
                raise ValueError("no room for a locator part under model token limit")
            scaled = int(budget * part_token_tier.limit / worst * 0.98)
            budget = min(budget - 1, max(floor + 1, scaled))
            windows, jobs = _build(budget)
    return SplitPlan(tuple(windows), jobs, budget, route_cap, input_tokens)


def worker_part_tier(backend: Any) -> SizeTier | None:
    """The Worker's largest packing tier for the overflow model, preferring real token counts."""
    if not hasattr(backend, "dispatch_v2_pack_ceiling"):
        return None
    rows = dispatch_v2_pack_routes(
        [chapter_locator.MINIMAX_LOCATOR_MODEL], "agenda-chapter-locate", backend=backend
    )
    counted = size_tiers(rows, counted=True)
    if counted:
        ensure_locator_contract()
        contract = contract_payload(LOCATOR_CONTRACT)
        if count_input_tokens(counted[-1].model, [{"content": "x"}], contract) is not None:
            return counted[-1]
    raw = size_tiers(rows)
    return raw[-1] if raw else None


def raw_part_cap(tier: SizeTier | None) -> int | None:
    """The chars/4 part cap implied by ``tier``, or None when no raw estimate cap applies."""
    if tier is None:
        return None
    raw_limit = tier.limit if tier.model is None else tier.raw_cap
    if raw_limit is None:
        return None
    ensure_locator_contract()
    return raw_limit - contract_tokens(LOCATOR_CONTRACT)


def worker_part_cap(backend: Any) -> int | None:
    """The largest part the Worker will admit for the overflow model, or None when unread.

    Follows route retirement and calibration without a catalog edit."""
    return raw_part_cap(worker_part_tier(backend))


@dataclass(frozen=True)
class SplitDispatch:
    """Per-part outcome of one run, in time order. ``None`` means not sent (producer cap)."""

    results: tuple[JobResult | JobHandle | Exception | None, ...]

    @property
    def capped(self) -> bool:
        return any(result is None for result in self.results)

    @property
    def errors(self) -> list[Exception]:
        return [r for r in self.results if isinstance(r, Exception)]

    @property
    def pending(self) -> int:
        return sum(isinstance(r, JobHandle) for r in self.results)

    @property
    def completed(self) -> bool:
        return all(isinstance(r, JobResult) for r in self.results)


def dispatch_split_parts(
    ctx,
    plan: SplitPlan,
    *,
    work,
    backend,
    dispatch: Callable[..., list] | None = None,
) -> SplitDispatch:
    """Look up every part, reserve a producer slot per NEW part (in time order, stopping at the
    first refusal so a meeting is never left with a hole), and dispatch the admitted parts once."""
    from citypods.compute.llm import dispatch_job_batch
    from citypods.compute.llm_deferred import look_up_deferred

    send: list[tuple[int, InferenceJob, bool]] = []
    for index, job in enumerate(plan.jobs):
        cached = look_up_deferred(ctx.storage, job.recipe_hash)
        is_new = not (
            isinstance(cached, JobResult)
            or (isinstance(cached, JobHandle) and cached.deferred_request is None)
        )
        if is_new and not ctx.reserve_chapter_locator_dispatch():
            break
        send.append((index, work.bind(job), is_new))
    outcomes: list[JobResult | JobHandle | Exception | None] = [None] * len(plan.jobs)
    if send:
        results = (dispatch or dispatch_job_batch)(backend, [job for _, job, _ in send])
        for (index, job, is_new), result in zip(send, results, strict=True):
            if is_new:
                ctx.settle_chapter_locator_dispatch(dispatched=not isinstance(result, Exception))
            work.result(job, result)
            outcomes[index] = result
    return SplitDispatch(tuple(outcomes))


def merge_recipe_hash(plan: SplitPlan) -> str:
    """Identity of the merged result: the ordered part recipes plus the merge-rule version."""
    return recipe_hash(
        task="agenda-chapter-locate-split-merge",
        split_version=LOCATOR_SPLIT_VERSION,
        parts=[job.recipe_hash for job in plan.jobs],
    )


@dataclass(frozen=True)
class SplitMerge:
    """``merged`` is an ordinary locator ``JobResult``; otherwise ``invalid_parts`` (0-based) say
    which completed parts failed validation, or ``merge_error`` the final gate's complaint."""

    merged: JobResult | None = None
    invalid_parts: tuple[int, ...] = ()
    merge_error: str | None = None
    conflicts: tuple[dict[str, Any], ...] = ()


def merge_split_parts(
    plan: SplitPlan,
    results: Sequence[JobResult],
    *,
    agenda_item_count: int,
    units: Sequence[LocatorUnit],
) -> SplitMerge:
    """Validate every completed part against its own units, then merge deterministically.

    A part that fails validation is reported, never treated as "no anchors" (review/65 section 5).
    """
    validated = []
    invalid: list[int] = []
    for index, (window, result) in enumerate(zip(plan.windows, results, strict=True)):
        try:
            validation = validate_locator_response_partial(
                _response_content(result.output),
                agenda_item_count=agenda_item_count,
                units=window.units(units),
            )
        except ValueError:
            invalid.append(index)
            continue
        validated.append((window, validation.anchors))
    if invalid:
        return SplitMerge(invalid_parts=tuple(invalid))
    try:
        merged = merge_part_anchors(validated, agenda_item_count=agenda_item_count, units=units)
    except ValueError as exc:
        return SplitMerge(merge_error=str(exc)[:300])
    conflicts = tuple(
        {
            "item": c.agenda_item_index,
            "unit_id": c.unit_id,
            "part": c.part,
            "confidence": c.confidence,
            "reason": c.reason,
        }
        for c in merged.conflicts
    )
    first = results[0]
    return SplitMerge(
        merged=JobResult(
            task=first.task,
            recipe_hash=merge_recipe_hash(plan),
            output=merged_response_json(merged.anchors),
            model=first.model,
            route_id=first.route_id,
            upstream_model=first.upstream_model,
        ),
        conflicts=conflicts,
    )


def merged_result_job(plan: SplitPlan, merged: JobResult, storage) -> InferenceJob | None:
    """A job whose recipe already has the merged result recorded as completed.

    The stage's normal pass then finds it cached (never sent), and its existing finalize path
    validates the result and writes the boundary artifact. The job carries no messages, so if the
    record were ever missing the dispatcher could not send a wrong request under this recipe.
    Returns ``None`` unless the completed record is verifiably in the registry.
    """
    from dataclasses import replace

    from citypods.compute.llm_deferred import look_up_deferred, write_deferred

    write_deferred(storage, merged.recipe_hash, merged)
    if not isinstance(look_up_deferred(storage, merged.recipe_hash), JobResult):
        return None
    base = plan.jobs[0]
    return replace(base, recipe_hash=merged.recipe_hash, inputs={**base.inputs, "messages": []})
