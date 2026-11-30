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
from citypods.chapter_artifacts import AgendaCandidatesArtifact
from citypods.chapter_jobs import build_locator_job
from citypods.chapter_locator import LocatorAgendaItem, LocatorUnit
from citypods.chapter_locator_split import (
    LOCATOR_SPLIT_VERSION,
    SplitWindow,
    agenda_overhead_tokens,
    part_budget,
    plan_split_windows,
)
from citypods.compute.base import InferenceJob, JobHandle, JobResult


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
) -> SplitPlan:
    """Windows and part jobs for an over-cap packet. Raises ``ValueError`` if it cannot split."""
    route_cap = chapter_locator.LOCATOR_OVERFLOW_MAX_INPUT_TOKENS
    if route_cap <= 0:
        raise ValueError("no locator overflow route is configured; cannot split")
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
    budget = part_budget(route_cap)
    windows = plan_split_windows(
        units, budget=budget, agenda_tokens=agenda_overhead_tokens(items, units)
    )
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
    return SplitPlan(tuple(windows), jobs, budget, route_cap, input_tokens)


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
