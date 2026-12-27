"""Production job builders/finalizers for agenda extraction and chapter locating."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from citypods.chapter_artifacts import (
    AgendaCandidate,
    AgendaCandidatesArtifact,
    BoundaryResultArtifact,
    recipe_hash,
)
from citypods.chapter_locator import (
    LOCATOR_NEMOTRON_MAX_INPUT_TOKENS,
    LOCATOR_RETIRED_REUSABLE_MODELS,
    LOCATOR_ROUTING_VERSION,
    NEMOTRON_LOCATOR_MODEL,
    PRODUCTION_LOCATOR_MODEL,
    PRODUCTION_LOCATOR_MODELS,
    DuplicateLocatorUnitError,
    LocatorAgendaItem,
    LocatorUnit,
    build_production_locator_request,
    validate_locator_response_partial,
)
from citypods.chapter_locator_split import (
    SplitWindow,
    build_split_part_request,
    split_recipe_part,
)
from citypods.chapter_titles import (
    AGENDA_BACKUP_AFTER_ATTEMPTS,
    AGENDA_BACKUP_MODELS,
    AGENDA_ITEM_EXTRACTOR_CONTRACT,
    AGENDA_OUTPUT_TOKEN_BUDGET,
    AGENDA_PRODUCTION_MODEL,
    AGENDA_PRODUCTION_MODELS,
    build_production_agenda_item_extraction_request,
    ensure_agenda_item_extractor_contract,
    record_llm_cache_telemetry,
    recover_agenda_item_extractor_response,
)
from citypods.compute.base import InferenceJob, JobResult
from citypods.compute.llm import TASK_VERSIONS
from citypods.compute.llm_lanes import lane_for
from citypods.compute.llm_policy import LLMRequestPolicy

# chapter_locator.py is the single source of truth for the production locator model name.
LOCATOR_MODEL = PRODUCTION_LOCATOR_MODEL
LOCATOR_MODELS = PRODUCTION_LOCATOR_MODELS
# Models whose completed results the reuse checks accept: the lane's models plus retired ones whose
# results were produced under the current prompt and routing version (see chapter_locator.py).
LOCATOR_REUSABLE_MODELS = (*LOCATOR_MODELS, *LOCATOR_RETIRED_REUSABLE_MODELS)
# Prompt variant used for all production agenda extraction jobs.
AGENDA_PROMPT_VERSION = "agenda-flow"
# THIS STRING FEEDS build_locator_job()'s recipe_hash directly (unlike
# stages.CHAPTER_LOCATOR_PIPELINE_VERSION, which does not -- see that constant's own comment).
# Bumped v1 -> v2: every dispatched locator job was missing an explicit max_tokens, silently
# falling back to LiteLLMBackend's generic 1024-token default instead of the 20000 tokens
# select_locator_models() already assumes as LOCATOR_OUTPUT_TOKEN_RESERVE when fitting a request
# into a route's context window (see build_locator_job's own comment). Responses were routinely
# truncated mid-JSON. Bumping this is what changes the recipe hash so a fresh dispatch cannot be
# served the same dead-end terminal result a pre-fix job left behind at the Worker -- combined
# with ChapterBoundaryLocatorStage's finalize-failure state reset (which stops an episode wedged
# in "pending" on that dead recipe from retrying it forever) and its is_current_locator_artifact
# reuse check (which compares this value against each completed episode's stored
# locator_prompt_version before reusing it, so this bump also forces re-extraction of every
# already-completed locator result, not just currently-stuck work -- mirroring
# stages.CHAPTER_AGENDA_PIPELINE_VERSION's own backfill story), this is what lets the backlog
# that accumulated from the max_tokens bug actually drain with the fix applied.
LOCATOR_PROMPT_VERSION = "locator-baseline-v3"


def _locator_cues(display_ref: str | None, evidence_text: str) -> tuple[str, ...]:
    """Derive compact, immutable agenda phrases from the validated source span."""

    values: list[str] = []
    if display_ref:
        values.append(display_ref)
    for line in evidence_text.splitlines():
        normalized = re.sub(r"\s+", " ", line).strip()
        if normalized:
            values.append(normalized)
    return tuple(dict.fromkeys(values))


# The share of a response's items that may be dropped as unverifiable before the whole response
# is treated as bad output and retried (2026-09-24 eval: 2-7% per affected response).
MAX_DROPPED_AGENDA_ITEM_SHARE = 0.10


class AgendaCitationError(ValueError):
    """A response whose items mostly cite text the agenda does not contain.

    Carries every dropped item's reason so the one corrective retry can name what went wrong, not
    just the first reason. ``str()`` is still that first reason, as before.
    """

    def __init__(self, reasons: Sequence[str], total_items: int) -> None:
        self.reasons = tuple(reasons)
        self.total_items = total_items
        super().__init__(self.reasons[0])


def agenda_citation_retry_hint(error: AgendaCitationError, *, line_count: int) -> str:
    """The single corrective message for an agenda extraction whose citations failed.

    Names the failure classes and the real line bounds. The replacement job carries this text in
    its recipe, so it is a new lineage rather than another draw from the failed one.
    """
    counts: dict[str, int] = {}
    for reason in error.reasons:
        counts[reason] = counts.get(reason, 0) + 1
    problems = "; ".join(f"{reason} (x{count})" for reason, count in sorted(counts.items()))
    return (
        f"Your previous answer was rejected: {len(error.reasons)} of {error.total_items} items "
        f"failed source verification: {problems}. The source has {line_count} lines; "
        f"line_start and line_end must lie within 1 to {line_count}. Copy each evidence_quote "
        "exactly, character for character, from the lines you cite, and cite only the lines "
        "that contain it. Omit any item you cannot quote verbatim from the source; fewer "
        "verified items is correct. Return the complete corrected JSON object."
    )


_DUPLICATE_EVIDENCE_REASON = "duplicate agenda item source evidence"


def _response_content(output: Any) -> str:
    """Extract the assistant JSON content from a provider-neutral completion response."""

    if isinstance(output, Mapping):
        choices = output.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            message = choices[0].get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                return message["content"]
    if isinstance(output, str):
        return output
    raise ValueError("LLM job output did not contain assistant content")


def build_agenda_job(
    *,
    episode_uid: str,
    agenda_text: str,
    agenda_source_hash: str,
    candidate_hints: Sequence[Mapping[str, object]] = (),
    pipeline_version: str = "",
    retry_hint: str | None = None,
) -> InferenceJob:
    """``pipeline_version`` should be ``stages.CHAPTER_AGENDA_PIPELINE_VERSION`` in production --
    folded into the recipe hash so a pipeline-version bump (a validation/post-processing behavior
    change independent of ``model``) re-queues the catalog exactly like a model change does.
    """
    request = build_production_agenda_item_extraction_request(
        agenda_text, candidate_hints=candidate_hints
    )
    recipe_parts: dict[str, Any] = {
        "task": "agenda-item-extract",
        "task_version": TASK_VERSIONS["agenda-item-extract"],
        "episode_uid": episode_uid,
        "source_hash": agenda_source_hash,
        "model": AGENDA_PRODUCTION_MODEL,
        "prompt_version": AGENDA_PROMPT_VERSION,
        "pipeline_version": pipeline_version,
    }
    if candidate_hints:
        recipe_parts["candidate_hints"] = [dict(h) for h in candidate_hints]
    messages = list(request.messages)
    if retry_hint:
        # Part of the recipe: the corrected request is a new lineage, so it is neither the failed
        # recipe's cached answer nor gated by that recipe's failure marker.
        recipe_parts["retry_hint"] = retry_hint
        messages.append({"role": "user", "content": retry_hint})
    recipe = recipe_hash(**recipe_parts)
    ensure_agenda_item_extractor_contract()
    return InferenceJob(
        task="agenda-item-extract",
        recipe_hash=recipe,
        inputs={
            "messages": messages,
            "structured_output": AGENDA_ITEM_EXTRACTOR_CONTRACT,
            "max_tokens": AGENDA_OUTPUT_TOKEN_BUDGET,
            "max_tokens_mode": "route_max",
            "llm_policy": LLMRequestPolicy(
                allowed_models=AGENDA_PRODUCTION_MODELS,
                backup_models=AGENDA_BACKUP_MODELS,
                backup_after_attempts=AGENDA_BACKUP_AFTER_ATTEMPTS,
                purpose="chapter-agenda",
                # This stage persists its pending recipe and finalizes on a later chapter-lane
                # pass, so Worker-owned queueing is safer than a runner-side deadline.
                queue_only=True,
            ),
        },
    )


def finalize_agenda_job(
    result: JobResult,
    *,
    episode_uid: str,
    agenda_text: str,
    agenda_source_hash: str,
    model: str | None = None,
    pipeline_version: str = "",
) -> AgendaCandidatesArtifact:
    """Validate a completed agenda response and build its durable source-backed artifact.

    ``model`` defaults to ``result.model`` -- the model the scheduler actually dispatched to, now
    that ``AGENDA_PRODUCTION_MODELS`` (R13) offers more than one same-priority candidate.  Falls
    back to ``AGENDA_PRODUCTION_MODEL`` only for a caller/backend that never set ``result.model``.

    Runs the GH#1078 recovery-shadow layer (``recover_agenda_item_extractor_response``) rather than
    the strict-only validator: an item whose ``display_ref`` doesn't literally validate but whose
    evidence is confirmed present in the source text by a source-only search is still a real,
    grounded agenda item, and one borderline item must not abort the whole episode's extraction.
    Raises only on ``unrecovered`` items -- genuinely bad output the recovery search could not
    rescue, preserving today's fail-and-retry-later behavior for those.
    """
    resolved_model = model or result.model or AGENDA_PRODUCTION_MODEL
    if isinstance(result.output, Mapping):
        usage = result.output.get("usage")
        if isinstance(usage, Mapping):
            record_llm_cache_telemetry(resolved_model, usage)

    content = _response_content(result.output)
    assessment = recover_agenda_item_extractor_response(content, agenda_text=agenda_text)
    # A repeated item adds nothing, so it is dropped rather than failing the response. Any other
    # unrecoverable item is dropped only while such items stay a small share of the response: one
    # bad quote no longer discards (and re-spends a scarce call on) an otherwise grounded agenda,
    # but a response that is mostly ungrounded still fails and is retried. Nothing unverified is
    # ever kept -- every surviving item passed the same evidence checks as before.
    duplicates = [
        item for item in assessment.unrecovered if item.reason == _DUPLICATE_EVIDENCE_REASON
    ]
    dropped = [item for item in assessment.unrecovered if item.reason != _DUPLICATE_EVIDENCE_REASON]
    # Repeats are excluded from the denominator: padding a reply with copies of one good item must
    # not let an ungrounded item slip under the share.
    total_items = (
        len(assessment.items)
        + len(assessment.recovered)
        + len(assessment.unrecovered)
        - len(duplicates)
    )
    if dropped and len(dropped) > MAX_DROPPED_AGENDA_ITEM_SHARE * total_items:
        raise AgendaCitationError([item.reason for item in dropped], total_items)
    lines = agenda_text.splitlines()
    candidates: list[AgendaCandidate] = []
    for item in assessment.items:
        evidence_text = "\n".join(lines[item.line_start - 1 : item.line_end]).strip()
        cues = _locator_cues(item.display_ref, evidence_text)
        candidates.append(
            AgendaCandidate(
                index=len(candidates),
                title=item.title,
                kind="substantive_action",
                line_start=item.line_start,
                line_end=item.line_end,
                evidence_text=evidence_text,
                locator_cues=cues,
                display_ref=item.display_ref,
                evidence_quote=item.evidence_quote,
                source="strict",
            )
        )
    for recovered in assessment.recovered:
        # source_evidence is the verbatim joined source window -- safe to use as evidence_text
        # unlike evidence_quote, which may be a discontinuous token-subsequence match.
        evidence_text = recovered.source_evidence.strip()
        cues = _locator_cues(recovered.display_ref, evidence_text)
        candidates.append(
            AgendaCandidate(
                index=len(candidates),
                title=recovered.title,
                kind="substantive_action",
                line_start=recovered.line_start,
                line_end=recovered.line_end,
                evidence_text=evidence_text,
                locator_cues=cues,
                display_ref=recovered.display_ref,
                evidence_quote=recovered.evidence_quote,
                source="recovery",
            )
        )
    return AgendaCandidatesArtifact(
        episode_uid=episode_uid,
        source_hash=agenda_source_hash,
        model=resolved_model,
        prompt_version=AGENDA_PROMPT_VERSION,
        recipe=result.recipe_hash,
        items=tuple(candidates),
        diagnostics={
            "source_line_count": len(lines),
            "recovered_item_count": len(assessment.recovered),
            "duplicate_item_count": len(duplicates),
            "dropped_item_count": len(dropped),
            "dropped_item_reasons": sorted({item.reason for item in dropped}),
        },
        pipeline_version=pipeline_version,
    )


# A locator part this small is retried as it is after a failure instead of being cut again.
MIN_RESPLIT_PART_TOKENS = 20_000


def build_locator_job(
    *,
    episode_uid: str,
    agenda: AgendaCandidatesArtifact,
    transcript_hash: str,
    units: Sequence[LocatorUnit],
    unit_annotations: Mapping[str, Mapping[str, Any]] | None = None,
    retry_hint: str | None = None,
    split_window: SplitWindow | None = None,
    split_part_budget: int | None = None,
) -> InferenceJob:
    """Build one locator job. ``split_window`` (GH#2651, default None and unused by any stage)
    makes it one part of a time-window split: the request carries only that window's units, and
    ONLY then does ``recipe_parts`` gain a ``split`` key, so unsplit recipes are byte-identical."""
    locator_items = [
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
    if split_window is None:
        request = build_production_locator_request(
            locator_items, units, unit_annotations=unit_annotations, retry_hint=retry_hint
        )
    else:
        request = build_split_part_request(
            locator_items,
            units,
            split_window,
            unit_annotations=unit_annotations,
            retry_hint=retry_hint,
        )
    messages = list(request.messages)
    hint_mode = "none" if not unit_annotations else "research"
    recipe_parts: dict[str, Any] = {
        "task": "agenda-chapter-locate",
        "task_version": TASK_VERSIONS["agenda-chapter-locate"],
        "episode_uid": episode_uid,
        "agenda_recipe": agenda.recipe,
        "transcript_hash": transcript_hash,
        "model": request.model,
        "prompt_version": LOCATOR_PROMPT_VERSION,
        "routing_version": LOCATOR_ROUTING_VERSION,
        "hint_mode": hint_mode,
        "retry_hint": retry_hint,
    }
    if unit_annotations:
        recipe_parts["unit_annotations"] = {k: dict(v) for k, v in unit_annotations.items()}
    if split_window is not None:
        if split_part_budget is None:
            raise ValueError("split_part_budget is required with split_window")
        recipe_parts["split"] = split_recipe_part(
            split_window, part_budget_tokens=split_part_budget
        )
    recipe = recipe_hash(**recipe_parts)
    from citypods.chapter_locator import LOCATOR_CONTRACT, ensure_locator_contract

    ensure_locator_contract()
    from citypods.chapter_locator_split import locator_split_enabled

    return InferenceJob(
        task="agenda-chapter-locate",
        recipe_hash=recipe,
        inputs={
            "messages": messages,
            "structured_output": LOCATOR_CONTRACT,
            # Admission must fit every candidate; route_max sends the selected route's limit.
            "max_tokens": request.max_output_tokens,
            "max_tokens_mode": "route_max",
            "packet": {
                "items": len(locator_items),
                "splittable": locator_split_enabled()
                # ``units`` is the whole transcript; a split part sends only its window.
                and (len(units) if split_window is None else split_window.last - split_window.first)
                > 1
                and (split_part_budget is None or split_part_budget > MIN_RESPLIT_PART_TOKENS),
            },
            "llm_policy": LLMRequestPolicy(
                allowed_models=request.models,
                # DeepSeek is the primary only within its safe input band, but stays a backup above
                # it: the Worker checks every route's own size limit, and leaving it out kept
                # packets that fit waiting on dead providers. Nemotron Ultra with reasoning ON is
                # bounded by LOCATOR_NEMOTRON_MAX_INPUT_TOKENS.
                backup_models=tuple(
                    model
                    for model in LOCATOR_MODELS
                    if model not in request.models
                    and (
                        model != NEMOTRON_LOCATOR_MODEL
                        or request.input_tokens <= LOCATOR_NEMOTRON_MAX_INPUT_TOKENS
                    )
                ),
                backup_after_attempts=lane_for("chapter-locator").backup_after_attempts,
                purpose="chapter-locator",
                queue_only=True,
            ),
        },
    )


def finalize_locator_job(
    result: JobResult,
    *,
    episode_uid: str,
    agenda: AgendaCandidatesArtifact,
    transcript_hash: str,
    units: Sequence[LocatorUnit],
) -> BoundaryResultArtifact:
    """Validate unit references and map selected units to durable boundary records."""

    content = _response_content(result.output)
    validation = validate_locator_response_partial(
        content, agenda_item_count=len(agenda.items), units=units
    )
    anchors = validation.anchors
    accepted = {item.index for item in agenda.items if item.status == "accepted"}
    if validation.conflicts and not any(a.agenda_item_index in accepted for a in anchors):
        # Nothing publishable survived (typically every item parked on one unit; an anchor on a
        # rejected item does not count, since the stage never publishes it), so completing would
        # save an empty result for an episode the model simply failed to locate.
        first = validation.conflicts[0]
        raise DuplicateLocatorUnitError(first.unit.id, first.agenda_item_indices[:2])
    normalized = []
    for anchor in anchors:
        normalized.append(
            {
                "agenda_item_index": anchor.agenda_item_index,
                "unit_id": anchor.unit.id,
                "start": anchor.unit.start,
                "end": anchor.unit.end,
                "basis": "served",
                "transition_quote": anchor.transition_quote,
                "confidence": anchor.confidence,
                "rationale": anchor.rationale,
                "item_confidence": anchor.item_confidence,
                "boundary_confidence": anchor.boundary_confidence,
                "evidence_type": anchor.evidence_type,
                "alternative_agenda_item_index": anchor.alternative_agenda_item_index,
                "alternative_unit_id": anchor.alternative_unit_id,
                "uncertainty_reason": anchor.uncertainty_reason,
            }
        )
    return BoundaryResultArtifact(
        episode_uid=episode_uid,
        agenda_recipe=agenda.recipe,
        transcript_hash=transcript_hash,
        model=result.model or LOCATOR_MODEL,
        prompt_version=LOCATOR_PROMPT_VERSION,
        recipe=result.recipe_hash,
        anchors=tuple(normalized),
        diagnostics={
            "unit_count": len(units),
            "agenda_item_count": len(agenda.items),
            # Items the response put on a unit another item also claimed. They are left out of
            # `anchors` rather than guessed between; recorded so a later pass can place them.
            **(
                {
                    "unit_conflicts": [
                        {
                            "unit_id": conflict.unit.id,
                            "start": conflict.unit.start,
                            "agenda_item_indices": list(conflict.agenda_item_indices),
                        }
                        for conflict in validation.conflicts
                    ]
                }
                if validation.conflicts
                else {}
            ),
        },
    )


__all__ = [
    "AGENDA_PROMPT_VERSION",
    "AgendaCitationError",
    "agenda_citation_retry_hint",
    "LOCATOR_MODEL",
    "LOCATOR_MODELS",
    "LOCATOR_PROMPT_VERSION",
    "LOCATOR_REUSABLE_MODELS",
    "build_agenda_job",
    "build_locator_job",
    "finalize_agenda_job",
    "finalize_locator_job",
]
