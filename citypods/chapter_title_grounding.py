"""Grounding monitor for the chapter-titles lane: the shadow Title Case rule (review/62 §14.20).

The lane rejects a window answer as ``ungrounded`` when a capitalised word is not in the agenda
text. Models that write in Title Case ("Waiver of Funding Application Policy") are rejected for
descriptive words that are not names. The shadow rule (``ungrounded_terms(...,
title_case_lenient=True)``) would read a lone capitalised word in a Title Case title as
descriptive and keep checking numbers, acronyms and street names. It is recorded with each such
rejection (``failures[cid][i]["grounding"]``) and never changes a served title.

This module reads those records from the episode archive and reports, for one rolling GitHub
issue: how many answers were rejected for grounding, how many the rule would accept, what those
chapters got instead (a later model's title or the fallback provider title), examples, and a
recommendation. Titles and excerpts are model and agenda text: they are rendered inside code
spans only, so they can neither format the issue nor mention anyone.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Too few rejections to judge the rule: keep measuring.
MIN_REJECTIONS = 20
# The rule is worth enabling when it would have kept an LLM title for at least this many chapters
# that now serve the fallback provider title, and for at least this share of titled chapters.
MIN_RESCUED_FALLBACKS = 5
MIN_RESCUED_SHARE = 0.01
MAX_ACCEPT_EXAMPLES = 10
MAX_STILL_EXAMPLES = 5

KEEP_MEASURING = "keep-measuring"
RECOMMEND = "recommend"
NOT_YET = "not-recommended"


@dataclass(frozen=True)
class Rejection:
    source: str
    uid: str
    episode: str
    published: str
    chapter_id: str
    model: str
    provider_title: str
    short: str
    standard: str
    terms: tuple[str, ...]
    accepts: bool
    still: tuple[str, ...]
    excerpt: str
    outcome: str  # "titled", "fallback" or "pending"
    served: str  # the short title served instead ("" while pending)
    served_by: str


def iter_archive(state_dir: Path) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """``(source key, record)`` for every persisted episode under ``state_dir``."""
    for path in sorted(Path(state_dir).glob("sources/*/episodes.json")):
        data = json.loads(path.read_text("utf-8"))
        episodes = data.get("episodes", {}) if isinstance(data, Mapping) else {}
        for rec in episodes.values():
            if isinstance(rec, Mapping):
                yield path.parent.name, rec


def _outcome(state: Mapping[str, Any], cid: str, provider_title: str) -> tuple[str, str, str]:
    entry = (state.get("titles") or {}).get(cid)
    if isinstance(entry, Mapping) and entry.get("short"):
        return "titled", str(entry["short"]), str(entry.get("model") or "")
    if cid in set(state.get("provider_fallbacks") or ()):
        from citypods.provider_chapter_titles import fallback_short_title

        return "fallback", fallback_short_title(provider_title), "provider title"
    return "pending", "", ""


def collect(records: Iterable[tuple[str, Mapping[str, Any]]]) -> tuple[list[Rejection], int]:
    """Every recorded grounding rejection, and the number of chapters with an LLM title."""
    rows: list[Rejection] = []
    titled = 0
    for source, rec in records:
        state = rec.get("provider_chapter_titles")
        if not isinstance(state, Mapping):
            continue
        titled += sum(1 for e in (state.get("titles") or {}).values() if isinstance(e, Mapping))
        for cid, attempts in (state.get("failures") or {}).items():
            for attempt in attempts or ():
                shadow = attempt.get("grounding") if isinstance(attempt, Mapping) else None
                if not isinstance(shadow, Mapping):
                    continue
                provider_title = str(shadow.get("provider_title") or "")
                outcome, served, served_by = _outcome(state, cid, provider_title)
                rows.append(
                    Rejection(
                        source=source,
                        uid=str(rec.get("uid") or ""),
                        episode=str(rec.get("title") or ""),
                        published=str(rec.get("published") or "")[:10],
                        chapter_id=str(cid),
                        model=str(attempt.get("model") or ""),
                        provider_title=provider_title,
                        short=str(shadow.get("short") or ""),
                        standard=str(shadow.get("standard") or ""),
                        terms=tuple(shadow.get("terms") or ()),
                        accepts=bool(shadow.get("title_case_accepts")),
                        still=tuple(shadow.get("still_ungrounded") or ()),
                        excerpt=str(shadow.get("source_excerpt") or ""),
                        outcome=outcome,
                        served=served,
                        served_by=served_by,
                    )
                )
    return rows, titled


def summarize(rows: list[Rejection], titled: int) -> dict[str, Any]:
    accepts = [r for r in rows if r.accepts]
    rescued = [r for r in accepts if r.outcome == "fallback"]
    # One chapter can be rejected by several models; a rescue counts it once.
    rescued_chapters = {(r.source, r.uid, r.chapter_id) for r in rescued}
    # No LLM-titled chapter yet: the share is undefined, so only the count threshold applies.
    share = len(rescued_chapters) / titled if titled else None
    if len(rows) < MIN_REJECTIONS:
        verdict = KEEP_MEASURING
    elif len(rescued_chapters) >= MIN_RESCUED_FALLBACKS and (
        share is None or share >= MIN_RESCUED_SHARE
    ):
        verdict = RECOMMEND
    else:
        verdict = NOT_YET
    return {
        "rejections": len(rows),
        "title_case_accepts": len(accepts),
        "accepts_then_titled": sum(1 for r in accepts if r.outcome == "titled"),
        "accepts_then_fallback": len(rescued),
        "accepts_pending": sum(1 for r in accepts if r.outcome == "pending"),
        "rescued_chapters": len(rescued_chapters),
        "titled_chapters": titled,
        "rescued_share": None if share is None else round(share, 4),
        "by_model": dict(Counter(r.model for r in rows).most_common()),
        "terms": dict(Counter(t for r in rows for t in r.terms).most_common(15)),
        "verdict": verdict,
    }


def _code(text: str, limit: int = 200) -> str:
    """Untrusted text as one inline code span: no Markdown, links or mentions survive."""
    text = " ".join(str(text).split())[:limit].replace("`", "'")
    return f"`{text}`" if text else "—"


_VERDICT_TEXT = {
    KEEP_MEASURING: (
        f"**Keep measuring.** Fewer than {MIN_REJECTIONS} grounding rejections so far: too few "
        "to judge the rule."
    ),
    RECOMMEND: (
        "**Recommend enabling the Title Case rule**, after reading the examples below for "
        "invented names. It would have kept an LLM title for chapters that now serve the "
        "fallback provider title."
    ),
    NOT_YET: (
        "**Not recommended yet.** The rule would mostly save an extra model call: the chapters "
        "it would accept almost always get an LLM title from a later model anyway."
    ),
}


def render(summary: Mapping[str, Any], rows: list[Rejection]) -> str:
    s = summary
    share_text = "n/a" if s["rescued_share"] is None else f"{s['rescued_share']:.2%}"
    lines = [
        "## Chapter-title grounding monitor",
        "",
        "Shadow measurement of the Title Case grounding rule (review/62 §14.20). Served titles "
        "do not use it. Updated by the `chapter-titles` workflow.",
        "",
        _VERDICT_TEXT[s["verdict"]],
        "",
        "| Measure | Count |",
        "|---|---|",
        f"| Answers rejected only for grounding | {s['rejections']} |",
        f"| ...that the Title Case rule would accept | {s['title_case_accepts']} |",
        f"| ...of which a later model titled the chapter | {s['accepts_then_titled']} |",
        "| ...of which the chapter got the fallback provider title | "
        f"{s['accepts_then_fallback']} |",
        f"| ...of which the chapter is still pending | {s['accepts_pending']} |",
        f"| Chapters the rule would rescue from the fallback | {s['rescued_chapters']} "
        f"({share_text} of {s['titled_chapters']} LLM-titled chapters) |",
        "",
        f"Threshold to recommend: at least {MIN_RESCUED_FALLBACKS} rescued chapters and "
        f"{MIN_RESCUED_SHARE:.0%} of LLM-titled chapters, after {MIN_REJECTIONS} rejections.",
        "",
        "Rejections by model: "
        + (", ".join(f"{_code(m, 60)} {n}" for m, n in s["by_model"].items()) or "none"),
        "",
        "Most rejected words: "
        + (", ".join(f"{_code(t, 40)} {n}" for t, n in s["terms"].items()) or "none"),
    ]
    # Rescues from the fallback first (what the rule is for), newest first within each group.
    accepts = sorted(
        (r for r in rows if r.accepts),
        key=lambda r: (r.outcome == "fallback", r.published),
        reverse=True,
    )[:MAX_ACCEPT_EXAMPLES]
    if accepts:
        lines += ["", "### Answers the rule would accept", ""]
        lines += [
            "Check each: is every rejected word a description, or did the model invent a name?",
            "",
        ]
        lines += [_example(r) for r in accepts]
    still = sorted((r for r in rows if not r.accepts), key=lambda r: r.published, reverse=True)
    if still:
        lines += ["", "### Answers the rule would still reject", ""]
        lines += [_example(r) for r in still[:MAX_STILL_EXAMPLES]]
    return "\n".join(lines) + "\n"


def _example(r: Rejection) -> str:
    served = {
        "titled": f"titled by {_code(r.served_by, 60)} as {_code(r.served)}",
        "fallback": f"**fallback** {_code(r.served)}",
        "pending": "still pending",
    }[r.outcome]
    still = (
        f"; the rule still rejects {', '.join(_code(t, 40) for t in r.still)}" if r.still else ""
    )
    return "\n".join(
        [
            f"- {_code(r.source, 60)} {r.published} {_code(r.episode, 80)}, chapter "
            f"{_code(r.chapter_id, 60)}, {_code(r.model, 60)}",
            f"  - Provider title: {_code(r.provider_title)}",
            f"  - Rejected: {_code(r.short)} / {_code(r.standard)}",
            f"  - Words not in the agenda: {', '.join(_code(t, 40) for t in r.terms) or '—'}"
            + still,
            f"  - Agenda text: {_code(r.excerpt, 300)}",
            f"  - Served instead: {served}",
        ]
    )


def build(state_dir: Path) -> tuple[dict[str, Any], str]:
    """The summary and the issue body for the archive under ``state_dir``."""
    rows, titled = collect(iter_archive(state_dir))
    summary = summarize(rows, titled)
    return summary, render(summary, rows)
