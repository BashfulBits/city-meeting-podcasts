"""The ``moment`` task: is a pull quote supported, publishable, useful, and its meeting's best?"""

from __future__ import annotations

import re
from typing import Any

from citypods.judging.subjects import moment_subject_id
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

QUOTE_CONTEXT_SECONDS = 60.0
CONTEXT_WORD_CAP = 400

SUPPORTED = QuestionSpec(
    id="supported",
    kind="validate",
    instruction=(
        "Does the quote, as spoken in this transcript, actually say what the stated reason claims? "
        "Answer from the transcript only."
    ),
)
PUBLISHABLE = QuestionSpec(
    id="publishable",
    kind="gate",
    instruction=(
        "Is this clip unsafe or unfit to publish on its own? Flag it if it exposes a member of the "
        "public's personal details, mocks or embarrasses a person, is procedural filler, or "
        "depends on context the listener will not have."
    ),
)
# The maintainer's own ranking rubric: it agreed with 215 hand-scored quotes far better (Spearman
# 0.45 Gemini, 0.38 Perplexity) than "how useful is this to a resident" did (0.10, 0.17). The id
# stays; the version bump keeps the old question's grades apart.
USEFULNESS = QuestionSpec(
    id="usefulness",
    kind="grade",
    instruction=(
        "How attention-grabbing is this quote to someone scrolling social media, and can they "
        "understand it from the quote alone, without a lot of explanation?"
    ),
    levels=(
        "needs a lot of complex explanation; a quick scroller would not stick around to read it",
        "informative, but needs a good deal of context to be useful",
        "a good attention-grabbing quote that needs some context",
        "attention-grabbing and clearly understandable",
    ),
    prompt_version="2",
)
BEST = QuestionSpec(
    id="best",
    kind="choose",
    instruction="Which of these quotes from the same meeting is the best one to publish?",
)


def _subjects(ep: Any) -> list[Subject]:
    uid = str(getattr(ep, "uid", None) or getattr(ep, "guid", "") or "")
    if not uid:
        return []
    subjects = []
    for candidate in getattr(ep, "moment_pullquote_candidates", None) or []:
        if not isinstance(candidate, dict) or not str(candidate.get("quote") or "").strip():
            continue
        producer = candidate.get("provider_model")
        subjects.append(
            Subject(
                task="moment",
                subject_id=moment_subject_id(uid, candidate),
                episode_uid=uid,
                group=uid,
                producer_model=str(producer) if producer else None,
                payload=candidate,
                store=judging_store(ep),
            )
        )
    return subjects


_WORD_CHARS = re.compile(r"[^a-z0-9]+")


def _norm(word: str) -> str:
    return _WORD_CHARS.sub("", word.lower())


def _window_around_quote(words: list[str], quote: str, cap: int) -> list[str]:
    """At most ``cap`` words that keep the whole quote in view.

    Provider-aligned transcripts carry whole minutes in one segment, so the segments overlapping
    the quote can start far before it and a head-truncation cuts the quote off (review/60: 34 of
    60 sampled moments). When the quote is already inside the first ``cap`` words nothing changes
    (same evidence, same digest); otherwise the window is centred on the quote. If the quote
    cannot be found the head is kept, as before.
    """
    if len(words) <= cap:
        return words
    needle = [n for n in (_norm(w) for w in quote.split()) if n]
    # Normalized words keep their original positions: punctuation-only tokens ("—") drop out of
    # both sides, so a match maps back to the right span of `words`.
    kept = [(i, n) for i, n in ((i, _norm(w)) for i, w in enumerate(words)) if n]
    normed = [n for _, n in kept]

    def find(pattern: list[str]) -> tuple[int, int] | None:
        for j in range(len(normed) - len(pattern) + 1):
            if normed[j : j + len(pattern)] == pattern:
                return kept[j][0], kept[j + len(pattern) - 1][0] + 1
        return None

    # The whole quote first (an earlier passage can share its opening words); only if it never
    # appears verbatim (an edited or re-punctuated quote) fall back to its opening words.
    span = find(needle) if needle else None
    if span is None and len(needle) > 6:
        span = find(needle[:6])
        if span is not None:
            span = (span[0], span[0] + len(needle))
    if span is None or span[1] <= cap:
        return words[:cap]
    at, stop = span
    width = stop - at
    pad = max(0, (cap - width) // 2)
    begin = min(max(0, at - pad), len(words) - cap)
    return words[begin : begin + cap]


def _evidence(subject: Subject, tier: ContextTier, texts: EpisodeTexts) -> Evidence | None:
    candidate = subject.payload
    if tier not in ("T1", "T2") or not texts.segments:
        return None
    start = float(candidate.get("quote_start") or candidate.get("start") or 0.0)
    end = float(candidate.get("quote_end") or candidate.get("end") or start)
    context = " ".join(
        str(row.get("text") or "")
        for row in texts.segments
        if float(row.get("end") or 0) > start - QUOTE_CONTEXT_SECONDS
        and float(row.get("start") or 0) < end + QUOTE_CONTEXT_SECONDS
    )
    context = " ".join(
        _window_around_quote(context.split(), str(candidate.get("quote") or ""), CONTEXT_WORD_CAP)
    )
    lines = [
        f"Quote: {candidate.get('quote')}",
        f"Stated reason: {candidate.get('why') or ''}",
        f"Transcript around the quote: {context}",
    ]
    if tier == "T2":
        chapter = next((c for c in texts.chapters if c[0] == candidate.get("chapter_id")), None)
        if chapter:
            lines.insert(0, f"Agenda item: {chapter[1]}")
    return make_evidence(tier, "\n".join(lines))


MOMENT_TASK = register(
    TaskSpec(
        name="moment",
        questions=(SUPPORTED, PUBLISHABLE, USEFULNESS, BEST),
        subjects=_subjects,
        evidence=_evidence,
        first_tier="T1",
        escalation=("T2", 0.3, 0.7),
        consensus_policy="moment-gate-validate-choose",
        selection_policy="top_k_per_group",
        top_k=3,
        tiers=("T1", "T2"),
        candidate_attrs=("moment_pullquote_candidates",),
        claims=(("supported", "The quote, as spoken, says what the stated reason claims."),),
    )
)
