"""Shared building blocks for judged-task evidence (review/71).

A task's ``evidence`` callable turns one stored candidate plus the episode's transcript into the
text a judge reads. These helpers hold the parts every task repeats: pulling the transcript between
two times, keeping a long passage within a word cap without cutting off its ends, and finding a
chapter's span. They never read a candidate's fields (a task does) and never decide a verdict.

Evidence stays deterministic: the same transcript and candidate always give the same text, so its
digest is a stable identity for the question (see ``tasks.make_evidence``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from citypods.judging.tasks import EpisodeTexts

ELISION = "[...]"


def segments_between(
    segments: Sequence[Mapping[str, object]], start: float, end: float, *, pad: float = 0.0
) -> list[str]:
    """Words of every segment overlapping ``[start - pad, end + pad]``, in transcript order."""
    words: list[str] = []
    for row in segments:
        seg_start = float(row.get("start") or 0.0)  # type: ignore[arg-type]
        seg_end = float(row.get("end") or 0.0)  # type: ignore[arg-type]
        if seg_end > start - pad and seg_start < end + pad:
            words.extend(str(row.get("text") or "").split())
    return words


def cap_words(words: list[str], cap: int) -> list[str]:
    """At most ``cap`` words (plus elision marks) that keep the head and the tail visible.

    Used where the whole passage matters (a chapter, a meeting): a long one is shown as its first
    40%, a middle slice and its last 40%, each separated by an elision mark, so the judge can see
    that text was left out. A passage already within the cap is returned unchanged.
    """
    if cap <= 0:
        return []
    if len(words) <= cap:
        return words
    head = int(cap * 0.4)
    tail = int(cap * 0.4)
    middle = cap - head - tail
    mid_start = max(head, (len(words) - middle) // 2)
    return [
        *words[:head],
        ELISION,
        *words[mid_start : mid_start + middle],
        ELISION,
        *words[len(words) - tail :],
    ]


def chapter_span(
    texts: EpisodeTexts, chapter_id: object, *, total_end: float | None = None
) -> tuple[str, float, float] | None:
    """(title, start, end) of one chapter; the last chapter ends at the transcript's end."""
    for cid, title, start, end in texts.chapters:
        if str(cid) == str(chapter_id):
            if end is None:
                end = total_end if total_end is not None else _transcript_end(texts)
            return title, float(start), float(end)
    return None


def _transcript_end(texts: EpisodeTexts) -> float:
    return max((float(row.get("end") or 0.0) for row in texts.segments), default=0.0)  # type: ignore[arg-type]
