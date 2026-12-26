"""Transcript-window fallback for chapter titles (GH#2859, review/62 §14.30).

When the agenda-grounded chain finishes with a chapter still untitled (provider fallback) or
with a position-only repeat (``"Item 3"``), and the episode has a stored timed transcript with
segments in the chapter's ``[start, end)`` served-time span, this tier asks the model to title
the chapter from the full spoken transcript section between this chapter's start and the next
chapter's start.

The mechanical checks reuse ``chapter_title_window.window_failures`` against the transcript
excerpt, plus a ``POSITION_ONLY`` guard so a transcript title that only echoes an item number is
rejected.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from citypods.chapter_title_window import (
    CONTRACT,
    ensure_contract,
    rejected_answer,
    served_titles,
    window_failures,
)
from citypods.moments import parse_transcript_segments
from citypods.provider_chapter_titles import (
    OUTPUT_TOKENS_PER_CHAPTER,
    PIPELINE_VERSION,
    POSITION_ONLY,
    PURPOSE,
    TASK,
    chapter_block,
    clean_title,
    job_models,
)

TRANSCRIPT_PROMPT_VERSION = "transcript-v1"
TRANSCRIPT_MAX_CHARS = 60_000
# Transcript characters per job: one long section goes alone, short ones share a job. Without it,
# CHAPTERS_PER_JOB full sections could reach 600k characters in one request.
TRANSCRIPT_CHARS_PER_JOB = 60_000
TRANSCRIPT_TRUNCATION_MARKER = "\n[...]\n"

TRANSCRIPT_PROMPT = """You title chapters of a city government meeting recording for a podcast.
Each chapter comes with the video provider's title and the spoken transcript from that section of
the meeting. Title what is actually discussed in that transcript section, nothing else.

A resident reads the titles: the short one in a podcast app's chapter list, the standard one on the
meeting's web page.
- short_title: at most 40 characters; five words or fewer reads best. Name what sets this item
  apart: the street address, the named project, program, place, person or organization. Prefer
  those words to category words such as Update, Report, Request, Discussion, Item or Resolution.
  Example (invented): "418 Elm Street porch changes", not "Historic Case Review".
- standard_title: at most 65 characters. The same subject plus the one or two most useful
  concrete facts from the transcript: what is proposed, where, for whom, or which year.
- Start with the subject. Never start with Consider, Discuss, Discussion, Approve, Approval,
  Authorize, Receive, Hold, Conduct, Review, Briefing or Possible.
- Never return a bare item number or position label (such as "Item 3" or "Agenda Item 7") when the
  transcript names the topic being discussed.
- Use only words and facts in the given transcript or provider title. No acronyms unless the text
  never spells them out; common ones (ISD, EMS, FY) are fine.
- Never state an outcome: never write approved, passed, adopted, denied, awarded or rejected.
- Procedural items keep a plain name ("Call to Order", "Public Comment", "Executive Session",
  "Consent Agenda"). An executive session may name its listed subject if the transcript states it.
- Never cut a title off mid-phrase or end with "..."; write a shorter title instead.
Return JSON only: {"chapters": [{"id": ..., "short_title": ..., "standard_title": ...}]} with one
entry per chapter id given, ids unchanged."""


def _bound_transcript_excerpt(text: str, max_chars: int = TRANSCRIPT_MAX_CHARS) -> str:
    """Collapse whitespace and keep head + tail when a section exceeds ``max_chars``."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    budget = max_chars - len(TRANSCRIPT_TRUNCATION_MARKER)
    if budget <= 0:
        return collapsed[:max_chars]
    head_budget = (budget * 3) // 4
    tail_budget = budget - head_budget
    head = collapsed[:head_budget].rsplit(" ", 1)[0] or collapsed[:head_budget]
    tail = collapsed[-tail_budget:].split(" ", 1)[-1] or collapsed[-tail_budget:]
    return f"{head}{TRANSCRIPT_TRUNCATION_MARKER}{tail}"


def chapter_transcript_excerpt(
    segments: Sequence[Mapping[str, Any]],
    start: float,
    end: float | None,
    *,
    max_chars: int = TRANSCRIPT_MAX_CHARS,
) -> str:
    """Join transcript segments whose ``start`` lies in ``[start, end)``."""
    parts: list[str] = []
    for seg in segments:
        seg_start = float(seg.get("start") or 0.0)
        if seg_start < start:
            continue
        if end is not None and seg_start >= end:
            continue
        text = str(seg.get("text") or "").strip()
        if text:
            parts.append(text)
    if not parts:
        return ""
    return _bound_transcript_excerpt(" ".join(parts), max_chars=max_chars)


def chapter_transcript_windows(
    chapters: Sequence[Mapping[str, Any]],
    transcript_bytes: bytes,
    transcript_format: str = "vtt",
    *,
    max_chars: int = TRANSCRIPT_MAX_CHARS,
) -> list[str]:
    """One full-section transcript excerpt per chapter, from ``start`` to next chapter's start."""
    segments = parse_transcript_segments(transcript_bytes or b"", transcript_format or "vtt")
    if not segments:
        return [""] * len(chapters)
    out: list[str] = []
    for index, ch in enumerate(chapters):
        start = float(ch.get("start") or 0.0)
        next_start: float | None = None
        if index + 1 < len(chapters) and chapters[index + 1].get("start") is not None:
            cand_next = float(chapters[index + 1]["start"])
            if cand_next > start:
                next_start = cand_next
        if next_start is not None:
            end: float | None = next_start
        elif ch.get("end") is not None and float(ch["end"]) > start:
            end = float(ch["end"])
        else:
            end = None
        out.append(chapter_transcript_excerpt(segments, start, end, max_chars=max_chars))
    return out


def pack_transcript_jobs(
    cids: Sequence[str],
    excerpt_chars: Mapping[str, int],
    *,
    max_chapters: int,
    max_chars: int = TRANSCRIPT_CHARS_PER_JOB,
) -> list[list[str]]:
    """Split chapter ids, in order, into jobs of at most ``max_chapters`` chapters and about
    ``max_chars`` transcript characters (a single larger section still gets its own job)."""
    jobs: list[list[str]] = []
    current: list[str] = []
    size = 0
    for cid in cids:
        n = excerpt_chars.get(cid, 0)
        if current and (len(current) >= max_chapters or size + n > max_chars):
            jobs.append(current)
            current, size = [], 0
        current.append(cid)
        size += n
    if current:
        jobs.append(current)
    return jobs


def build_transcript_messages(
    *,
    body: str,
    published: str,
    chapters: Sequence[Mapping[str, Any]],
    excerpts: Sequence[str],
    rows: Sequence[tuple[str, int]],
) -> list[dict]:
    """Messages for the transcript-window fallback tier."""
    head = f"Meeting: {body or ''} ({(published or '')[:10]})"
    blocks = "\n\n".join(
        f"{chapter_block(cid, chapters, index)}\nTranscript section:\n{excerpts[index]}"
        for cid, index in rows
    )
    return [
        {"role": "system", "content": TRANSCRIPT_PROMPT},
        {"role": "user", "content": f"{head}\n\nCHAPTERS:\n{blocks}"},
    ]


def build_transcript_title_job(
    *,
    episode_uid: str,
    body: str,
    published: str,
    transcript_source_hash: str,
    chapters: Sequence[Mapping[str, Any]],
    excerpts: Sequence[str],
    rows: Sequence[tuple[str, int]],
    model: str,
):
    """Build one transcript-fallback ``InferenceJob`` for ``model``, with the models that may
    answer while it is unavailable."""
    from citypods.chapter_artifacts import recipe_hash
    from citypods.compute.base import InferenceJob
    from citypods.compute.llm import TASK_VERSIONS
    from citypods.compute.llm_policy import LLMRequestPolicy

    ensure_contract()
    messages = build_transcript_messages(
        body=body, published=published, chapters=chapters, excerpts=excerpts, rows=rows
    )
    models = job_models(model)
    # The model list is part of the identity only when there are fallbacks: a job queued without
    # them cannot gain them, so it needs a new recipe.
    identity: list[Any] = [messages, list(models)] if len(models) > 1 else messages
    recipe = recipe_hash(
        task=TASK,
        task_version=TASK_VERSIONS[TASK],
        episode_uid=episode_uid,
        source_hash=transcript_source_hash,
        model=model,
        prompt_version=TRANSCRIPT_PROMPT_VERSION,
        pipeline_version=PIPELINE_VERSION,
        messages_hash=hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
    )
    return InferenceJob(
        task=TASK,
        recipe_hash=recipe,
        inputs={
            "messages": messages,
            "structured_output": CONTRACT,
            "max_tokens": OUTPUT_TOKENS_PER_CHAPTER * len(rows) + OUTPUT_TOKENS_PER_CHAPTER,
            "max_tokens_mode": "route_max",
            "packet": {"items": len(rows)},
            "llm_policy": LLMRequestPolicy(allowed_models=models, purpose=PURPOSE, queue_only=True),
        },
    )


def finalize_transcript_titles(
    answers: Mapping[str, Mapping[str, Any]],
    *,
    chapters: Sequence[Mapping[str, Any]],
    excerpts: Sequence[str],
    rows: Sequence[tuple[str, int]],
    model: str,
    route_id: str | None,
    recipe: str,
    rejected: dict[str, dict] | None = None,
) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """Validate transcript-tier answers against each chapter's transcript section."""
    accepted: dict[str, dict] = {}
    failed: dict[str, list[str]] = {}
    for cid, index in rows:
        provider_title = str(chapters[index].get("title") or "")
        cand = answers.get(cid)
        excerpt = excerpts[index]
        failures = window_failures(cand, excerpt, provider_title)
        if not failures and cand is not None:
            served = served_titles(cand)
            if POSITION_ONLY.match(clean_title(served["short_title"])):
                failures = ["position_only"]
        if failures or cand is None:
            failed[cid] = failures or ["missing"]
            if rejected is not None and cand is not None:
                rejected[cid] = rejected_answer(cand, excerpt, provider_title)
            continue
        served = served_titles(cand)
        accepted[cid] = {
            "standard": served["standard_title"],
            "short": served["short_title"],
            "match": "transcript",
            "line_start": None,
            "line_end": None,
            "provider_title": clean_title(provider_title),
            "model": model,
            "route_id": route_id,
            "recipe": recipe,
            "prompt_version": TRANSCRIPT_PROMPT_VERSION,
            "pipeline_version": PIPELINE_VERSION,
        }
    return accepted, failed


__all__ = [
    "TRANSCRIPT_CHARS_PER_JOB",
    "TRANSCRIPT_MAX_CHARS",
    "TRANSCRIPT_PROMPT",
    "TRANSCRIPT_PROMPT_VERSION",
    "build_transcript_messages",
    "build_transcript_title_job",
    "chapter_transcript_excerpt",
    "chapter_transcript_windows",
    "finalize_transcript_titles",
    "pack_transcript_jobs",
]
