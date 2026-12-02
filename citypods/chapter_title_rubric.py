"""Absolute rubric for one provider-chapter title (GH#2859, review/62 §14).

A title is scored on the surface that shows it:

- ``app``: every chapter surface a podcast app shows (ID3 chapters, the identical JSON sidecar and
  the episode description's timestamps; review/62 §13.3). The short title, at most 45 characters.
  Apple's five-word guideline is advice that agenda items rarely fit, so more than five words is a
  soft flag (``over_five_words``), not a lost point. This is the primary surface.
- ``page``: the meeting page, which has room for the standard title (about 65 characters).

The score has five points. A title that is not grounded scores 0, whatever else it does:

1. **grounded**: it names the right agenda item and invents nothing (the caller supplies these
   two facts: the eval from the gold anchor and the mechanical checks, production from the
   locator cross-check and ``runtime_failures``);
2. **specific**: it carries at least one distinctive word of the item's own agenda text, so a
   resident can tell it from its neighbours (a procedural chapter needs only a plain name);
3. **readable**: no outline marker, no bare position ("Item 3A"), no leading boilerplate verb, no
   legal residue, no shouting and no unexplained acronym;
4. **detailed**: it carries several distinctive words (``DETAIL_TERMS``: 2 for ``app``, 3 for
   ``page``, or all the item's text has), the closest mechanical proxy for the richer titles the
   maintainer ranked higher;
5. **fits**: within the surface's character limit (45 for ``app``, 75 for ``page``).

Every check here is deterministic. The judgement parts of the rubric (is it the right item, is it
specific enough, would a resident read it easily, does it claim anything the agenda does not say)
are written in review/62 §14 for the maintainer to apply on the ranking page.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from citypods.provider_chapter_titles import (
    _ACRONYM,
    _ITEM_REF,
    _LEADING_MARKER,
    COMMON_ACRONYMS,
    _norm,
)

APP_CHARS = 45
# Apple's five-word guideline: reported, never scored (maintainer decision, review/62 §13.3).
APP_SOFT_WORDS = 5
# The prompt asks for about 65; the ranker preferred richer titles over shorter ones (review/62
# §14.3), so the page check is the existing overlong flag, not the asked-for length.
PAGE_CHARS = 75
SURFACES = {"app": APP_CHARS, "page": PAGE_CHARS}
# The surface podcast apps show; summaries lead with it.
PRIMARY_SURFACE = "app"
# Distinctive agenda words a "detailed" title carries; fewer fit in 45 characters.
DETAIL_TERMS = {"app": 2, "page": 3}
# An item's own text: its anchor line and the continuation lines up to the next outline marker.
ITEM_TEXT_LINES = 6

_WORD = re.compile(r"[a-z0-9][a-z0-9'&.-]*", re.I)
# Words that say nothing about which item this is: English function words and the agenda's own
# boilerplate. A title made only of these is generic.
GENERIC_WORDS = frozenset(
    """
    a an and any are as at be by for from in into is it its of on or the this that to with
    upon under over per via all other such than within without regarding related relating
    consider consideration considering discuss discussion discussions action actions possible
    approve approval approving approved authorize authorizing authorization adopt adopting
    receive receiving hold holding take taking appropriate necessary item items agenda
    report reports update updates briefing presentation presentations request requests
    matter matters concerning pertaining including include includes new old regular special
    meeting session council commission commissioners court board committee city county
    staff department office public hearing hearings case cases resolution ordinance order
    contract agreement amendment amendments change changes program project projects plan
    """.split()
)
_BOILERPLATE_LEAD = re.compile(
    r"^\s*(?:consider(?:ation)?|discuss(?:ion)?|approv(?:e|al)|authoriz(?:e|ation)|adopt(?:ion)?|"
    r"receive|hold|conduct|take|possible|review)\b",
    re.I,
)
_LEGAL_RESIDUE = re.compile(
    r"and (?:take )?any (?:appropriate|necessary) action|applicant/agent|"
    r"\((?:judge|commissioner|council ?member|mayor)\b|\bpage \d+ of \d+\b|"
    r"\bin the amount of\b|\bunder the (?:\w+ ){0,3}cooperative contract\b",
    re.I,
)
_OUTLINE_MARKER = re.compile(
    r"^\s*\(?(?:[0-9]{1,3}|[ivxlcdm]{1,6}|[a-z])\s*[.)](?:\s*\(?[0-9a-z]{1,3}\s*[.)])?\s", re.I
)


def words(title: str) -> list[str]:
    return title.split()


def item_text(lines: list[str], anchor: int, max_lines: int = ITEM_TEXT_LINES) -> str:
    """The item's own agenda text: its anchor line (1-based) and its continuation lines."""
    out = [lines[anchor - 1]]
    for line in lines[anchor : anchor - 1 + max_lines]:
        if _LEADING_MARKER.match(line.replace("\xa0", " ")):
            break
        out.append(line)
    return " ".join(out)


def _terms(text: str) -> set[str]:
    out = set()
    # Hyphens separate words here ("Courthouse-on-the-Square" matches "Courthouse on the Square");
    # the evidence check, which needs verbatim text, is unaffected.
    for w in _WORD.findall(_norm(text).replace("-", " ")):
        w = w.strip("'.-")
        if len(w) < 3 and not w.isdigit():
            continue
        if w in GENERIC_WORDS:
            continue
        out.add(w.rstrip("s") if len(w) > 4 and not w.endswith("ss") else w)
    return out


def specific_terms(title: str, reference: str) -> list[str]:
    """The distinctive words of the item's agenda text that the title carries."""
    return sorted(_terms(title) & _terms(reference))


def readability_issues(title: str) -> list[str]:
    issues = []
    t = title.strip()
    if _ITEM_REF.match(t) and len(words(re.sub(r"\(.*?\)", "", t))) <= 3:
        issues.append("position_only")
    if _OUTLINE_MARKER.match(t + " "):
        issues.append("outline_marker")
    if _BOILERPLATE_LEAD.match(t):
        issues.append("boilerplate_lead")
    if _LEGAL_RESIDUE.search(t):
        issues.append("legal_residue")
    letters = [c for c in t if c.isalpha()]
    if len(words(t)) >= 3 and letters and sum(c.isupper() for c in letters) / len(letters) > 0.8:
        issues.append("all_caps")
    acronyms = {a.rstrip("s") for a in _ACRONYM.findall(t)} - COMMON_ACRONYMS
    if any(len(a) > 1 for a in acronyms) and "all_caps" not in issues:
        issues.append("unexplained_acronym")
    return issues


def fits(title: str, surface: str) -> bool:
    return len(title.strip()) <= SURFACES[surface]


def soft_flags(title: str, surface: str) -> list[str]:
    """Advice that costs no point: more than five words on the app surface."""
    return ["over_five_words"] if surface == "app" and len(words(title)) > APP_SOFT_WORDS else []


def score_title(
    title: str,
    *,
    surface: str,
    reference: str,
    correct: bool | None,
    supported: bool,
    procedural: bool = False,
) -> dict[str, Any]:
    """Score one title for one surface (0-5). ``reference`` is the item's own agenda text.

    ``correct`` None (no anchor to check against) counts as grounded only when ``supported``.
    """
    grounded = bool(supported) and correct is not False
    available = _terms(reference) if reference else set()
    terms = specific_terms(title, reference) if reference else []
    issues = readability_issues(title)
    # A procedural chapter's plain name ("Public Comment") is as specific as it should be, and so
    # is any title of an item whose agenda text has no distinctive word ("Informal Reports").
    if procedural or not available:
        specific = "position_only" not in issues
    else:
        specific = bool(terms) and "position_only" not in issues
    readable = not issues
    # Detailed: as many distinctive words as the surface asks for, or as the item offers.
    need = 0 if procedural else min(DETAIL_TERMS[surface], len(available))
    detailed = specific and len(terms) >= need
    fit = fits(title, surface)
    points = {
        "grounded": grounded,
        "specific": specific,
        "readable": readable,
        "detailed": detailed,
        "fits": fit,
    }
    return {
        "score": sum(points.values()) if grounded else 0,
        **points,
        "specific_terms": terms,
        "readability_issues": issues,
        "soft_flags": soft_flags(title, surface),
        "chars": len(title.strip()),
        "words": len(words(title)),
    }


def mean_score(scores: Iterable[dict[str, Any]]) -> float | None:
    vals = [s["score"] for s in scores]
    return round(sum(vals) / len(vals), 3) if vals else None
