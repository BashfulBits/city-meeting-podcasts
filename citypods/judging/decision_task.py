"""The ``decision`` task: does a recorded vote say what the transcript shows? (review/71)

A decision candidate (``Episode.moment_decision_candidates``) is an AI reading of a vote: a type
(approved, denied, deferred, tabled, no_decision, unclear), the quote that evidences it and an
explanation. The questions are two gates on one reading, never a ranking:

* ``supported``: the recorded outcome is what the transcript shows this vote decided;
* ``final``: the vote decides the item itself, not a procedural step on the way to it (separating
  an item, amending a motion, order of business). A page can show procedural votes less
  prominently without hiding them.

Evidence is the transcript around the vote: the motion comes before the quote and the result after
it, so the window is wider than a pull quote's and both T1 and T2 include the agenda item.
"""

from __future__ import annotations

from typing import Any

from citypods.judging.evidence import cap_words, chapter_span, segments_between
from citypods.judging.subjects import decision_subject_id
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

CONTEXT_SECONDS = {"T1": 90.0, "T2": 240.0}
CONTEXT_WORDS = {"T1": 500, "T2": 1_200}

SUPPORTED = QuestionSpec(
    id="supported",
    kind="validate",
    prompt_version="4",
    instruction=(
        "Does the recorded outcome match what the transcript and agenda item show happened? "
        "An item with no formal action (no vote, withdrawn, pulled, a previewed "
        "postponement, or an informal direction to staff) is supported when the recorded "
        "outcome says so, such as no_decision, deferred or tabled. Mark false when the "
        "outcome is wrong: it claims a vote or action that did not happen, reports a "
        "different result, or gives the result of another or a procedural motion as the "
        "item's outcome. Do not mark false solely because the transcript refers to the "
        "agenda item only by item or case number without repeating its full title, or "
        "because extra details in the explanation (project names, file numbers, dollar "
        "amounts) are absent from the short excerpt."
    ),
)
FINAL = QuestionSpec(
    id="final",
    kind="validate",
    prompt_version="2",
    instruction=(
        "Is this the board's final approval or denial of the agenda item itself? Mark "
        "false for any procedural vote (dividing/separating, amending, order of "
        "business, executive session) and for any withdrawal, postponement, "
        "continuation, tabling, or deferral where the item may return to the same board."
    ),
)


def _subjects(ep: Any) -> list[Subject]:
    uid = str(getattr(ep, "uid", None) or getattr(ep, "guid", "") or "")
    if not uid:
        return []
    store = judging_store(ep)
    subjects = []
    for candidate in getattr(ep, "moment_decision_candidates", None) or []:
        if not isinstance(candidate, dict) or not str(candidate.get("quote") or "").strip():
            continue
        producer = candidate.get("provider_model")
        subjects.append(
            Subject(
                task="decision",
                subject_id=decision_subject_id(uid, candidate),
                episode_uid=uid,
                group=uid,
                producer_model=str(producer) if producer else None,
                payload=candidate,
                store=store,
            )
        )
    return subjects


def _evidence(subject: Subject, tier: ContextTier, texts: EpisodeTexts) -> Evidence | None:
    if tier not in ("T1", "T2") or not texts.segments:
        return None
    candidate = subject.payload
    start = float(candidate.get("start") or 0.0)
    end = float(candidate.get("end") or start)
    words = segments_between(texts.segments, start, end, pad=CONTEXT_SECONDS[tier])
    if not words:
        return None
    body = " ".join(cap_words(words, CONTEXT_WORDS[tier]))
    lines = [
        f"Recorded outcome: {candidate.get('decision_type') or 'unclear'}",
        f"Explanation: {candidate.get('explanation') or ''}",
        f"Vote quote: {candidate.get('quote')}",
        f"Transcript around the vote: {body}",
    ]
    span = chapter_span(texts, candidate.get("chapter_id"))
    if span:
        lines.insert(0, f"Agenda item: {span[0]}")
    return make_evidence(tier, "\n".join(lines))


DECISION_TASK = register(
    TaskSpec(
        name="decision",
        questions=(SUPPORTED, FINAL),
        subjects=_subjects,
        evidence=_evidence,
        first_tier="T1",
        escalation=("T2", 0.3, 0.7),
        consensus_policy="decision-validate",
        selection_policy="all_admitted",
        tiers=("T1", "T2"),
        candidate_attrs=("moment_decision_candidates",),
        claims=(
            ("supported", "The transcript shows the recorded outcome is what happened."),
            ("final", "This vote finally decides the item, not a procedural step on it."),
        ),
    )
)
