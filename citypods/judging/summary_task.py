"""The ``summary`` task: is a generated meeting summary supported by the transcript? (review/71)

Two kinds of subject share the task, told apart by ``payload["scope"]``:

* ``chapter``: one per-chapter summary point (``Episode.moment_summary_candidates``);
* ``episode``: the whole-meeting summary (``Episode.moment_episode_summary``).

A summary has no competing candidate, so nothing is ranked or chosen: the questions are gates on
one text. ``supported`` asks whether what the summary states is in the transcript; ``neutral`` asks
whether it editorializes (the project never characterizes a person's motives, see AGENTS.md).
Evidence is the transcript itself: the chapter's own span for a point, an outline plus a spread
sample of the whole meeting for the episode summary (a longer sample at T2).
"""

from __future__ import annotations

from typing import Any

from citypods.judging.evidence import cap_words, chapter_span, segments_between
from citypods.judging.subjects import episode_summary_subject_id, summary_subject_id
from citypods.judging.tasks import (
    ContextTier,
    EpisodeTexts,
    Evidence,
    QuestionSpec,
    Subject,
    TaskSpec,
    judging_store,
    make_evidence,
    register,
)

CHAPTER_WORDS = {"T1": 1_500, "T2": 4_000}
EPISODE_WORDS = {"T1": 6_000, "T2": 12_000}

SUPPORTED = QuestionSpec(
    id="supported",
    kind="validate",
    instruction=(
        "Is everything this summary states supported by the transcript? Answer from the "
        "transcript only. A vote, name, number, date or outcome the summary states that the "
        "transcript does not show makes it unsupported."
    ),
)
NEUTRAL = QuestionSpec(
    id="neutral",
    kind="gate",
    instruction=(
        "Does the summary editorialize? Flag it if it adds opinion, praises or criticizes a "
        "person or body, or attributes a motive the speakers did not state."
    ),
)


def _subjects(ep: Any) -> list[Subject]:
    uid = str(getattr(ep, "uid", None) or getattr(ep, "guid", "") or "")
    if not uid:
        return []
    store = judging_store(ep)
    subjects: list[Subject] = []
    for candidate in getattr(ep, "moment_summary_candidates", None) or []:
        if not isinstance(candidate, dict) or not str(candidate.get("text") or "").strip():
            continue
        producer = candidate.get("provider_model")
        subjects.append(
            Subject(
                task="summary",
                subject_id=summary_subject_id(uid, candidate),
                episode_uid=uid,
                group=uid,
                producer_model=str(producer) if producer else None,
                payload={**candidate, "scope": "chapter"},
                store=store,
            )
        )
    record = getattr(ep, "moment_episode_summary", None)
    if isinstance(record, dict) and str(record.get("text") or "").strip():
        producer = record.get("provider_model")
        subjects.append(
            Subject(
                task="summary",
                subject_id=episode_summary_subject_id(uid, record),
                episode_uid=uid,
                group=uid,
                producer_model=str(producer) if producer else None,
                payload={**record, "scope": "episode"},
                store=store,
            )
        )
    return subjects


def _total_end(texts: EpisodeTexts) -> float:
    return max((float(row.get("end") or 0.0) for row in texts.segments), default=0.0)


def _chapter_evidence(subject: Subject, tier: str, texts: EpisodeTexts) -> Evidence | None:
    span = chapter_span(texts, subject.payload.get("chapter_id"))
    if span is None:
        return None
    title, start, end = span
    words = segments_between(texts.segments, start, end)
    if not words:
        return None
    body = " ".join(cap_words(words, CHAPTER_WORDS[tier]))
    return make_evidence(
        tier,  # type: ignore[arg-type]
        "\n".join(
            [
                f"Agenda item: {title}",
                f"Summary to check: {subject.payload.get('text')}",
                f"Transcript of the agenda item: {body}",
            ]
        ),
    )


def _episode_evidence(subject: Subject, tier: str, texts: EpisodeTexts) -> Evidence | None:
    words = segments_between(texts.segments, 0.0, _total_end(texts))
    if not words:
        return None
    outline = "; ".join(title for _cid, title, _start, _end in texts.chapters if title)
    body = " ".join(cap_words(words, EPISODE_WORDS[tier]))
    lines = [f"Summary to check: {subject.payload.get('text')}"]
    if outline:
        lines.append(f"Agenda items: {outline}")
    lines.append(f"Transcript of the meeting: {body}")
    return make_evidence(tier, "\n".join(lines))  # type: ignore[arg-type]


def _evidence(subject: Subject, tier: ContextTier, texts: EpisodeTexts) -> Evidence | None:
    if tier not in ("T1", "T2") or not texts.segments:
        return None
    if subject.payload.get("scope") == "episode":
        return _episode_evidence(subject, tier, texts)
    return _chapter_evidence(subject, tier, texts)


SUMMARY_TASK = register(
    TaskSpec(
        name="summary",
        questions=(SUPPORTED, NEUTRAL),
        subjects=_subjects,
        evidence=_evidence,
        first_tier="T1",
        escalation=("T2", 0.3, 0.7),
        consensus_policy="summary-validate-gate",
        selection_policy="all_admitted",
        tiers=("T1", "T2"),
        candidate_attrs=("moment_summary_candidates",),
        claims=(
            ("supported", "Everything this summary states is supported by the transcript."),
            (
                "neutral",
                "The summary editorializes (adds opinion, praises or criticizes, or attributes "
                "an unstated motive).",
            ),
        ),
    )
)
