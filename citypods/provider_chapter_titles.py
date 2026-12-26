"""Agenda-grounded titles for provider chapters (GH#2859, review/62 §12).

A provider chapter keeps its timing, order, count and ``chapter_id``; only its display title can
change. One job titles up to ``CHAPTERS_PER_JOB`` chapters of a meeting against the whole numbered
agenda (review/62 variant d, prompt ``titles-v1``). Each chapter's answer is checked
mechanically, and where the deterministic agenda locator finds one anchor line for the provider
title, the answer must cite it. A chapter that fails goes to the next model of the
``chapter-titles`` lane, in order. It keeps its provider title only when every model has failed it.

The prompt, the validators and the locator are the ones the offline eval froze
(``scripts/eval_chapter_titles.py`` imports them from here), so the eval measures this code.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from citypods.chapter_titles import _evidence_comparison_text, _evidence_span

CONTRACT = "provider-chapter-titles"
TASK = "chapter-title"
PURPOSE = "chapter-titles"
# The meeting-level prompt (variant d). Since review/62 §14.15 only the eval harness sends it.
PROMPT_VERSION = "titles-v1"
# What the lane sends (review/62 §14.15): the item-window prompt of ``chapter_title_window``.
# Part of the state identity and every recipe: changing it re-titles the catalog.
LANE_PROMPT_VERSION = "window-v1"
# Validation and state handling. Part of every recipe: changing it re-titles the catalog.
# 2 (review/62 §14.5): dash variants compare equal in the evidence check.
# 3 (review/62 §14.15): window-first. The lane asks for titles of a deterministic item window and
# checks them with ``window_failures``; there are no abstentions. Neither 2 nor 3 ran in production.
PIPELINE_VERSION = "3"
# The agenda locator and item window (review/62 §14.29). Not part of the identity: when it moves,
# only chapters the old locator left without an LLM title (a provider-title fallback, or a title
# that only repeats a position label such as "Item 65") are asked again; accepted titles stay.
# 2: "Item #R1", letter and dotted labels, a leading item number, bare-marker and paragraph
#    windows.
LOCATOR_VERSION = "2"
# The eval called with at most 10 chapters of one meeting per request (review/62 §3, §14.13), so
# production stays inside the measured regime. A longer meeting takes several jobs.
CHAPTERS_PER_JOB = 10
# The Worker sends the chosen route's output limit; this is the scheduling reservation.
OUTPUT_TOKENS_PER_CHAPTER = 400

SHORT_LIMIT, STANDARD_LIMIT = 35, 65
# Over these a title is flagged as overlong (a small tolerance over the asked-for length).
SHORT_FLAG, STANDARD_FLAG = 45, 75
MATCH_KINDS = ("item", "section", "multiple", "procedural", "none")
# The mechanical checks that reject an answer. ``wrong_item`` (eval) / ``locator_disagrees``
# (production) are added by the item check.
HARD_FLAGS = ("bad_match_kind", "empty_title", "clipped", "evidence_unverified", "invented_outcome")

SYSTEM_PROMPT = f"""You title chapters of a city government meeting recording for a podcast.
Each chapter already has a title from the video provider. Those titles are often bare agenda
positions ("Item 3B") or long, clipped agenda text. Using ONLY the agenda text given, find the
agenda line(s) each chapter covers and write two titles for it.

Rules:
- Match the exact item. "3B" is item B under section 3: not 3A, not 3C, not section 3 itself.
- match: "item" (one agenda item), "multiple" (the chapter covers several items, e.g. "Items
  4-6"), "section" (a section heading), "procedural" (call to order, roll call, pledge,
  invocation, minutes, public comment, adjournment, recess), or "none" (you cannot find it).
- line_start/line_end: the agenda line numbers of the matched lines. evidence_quote: text copied
  VERBATIM from those lines (at least the item's own words). For "none", use null, null and "".
- short_title: at most {SHORT_LIMIT} characters. standard_title: at most {STANDARD_LIMIT}.
- Describe what the item is about in plain words a resident understands. Lead with the subject,
  not with "Consider", "Discuss" or "Approval of".
- Never state an outcome. An agenda lists what will be considered, not what happened: never write
  approved, passed, adopted, denied, awarded or rejected.
- Use only facts in the agenda text. Do not guess names, amounts, places or purposes.
- Spell out an acronym unless it is common knowledge (e.g. ISD, EMS). Keep proper names.
- Never cut a title off mid-phrase or end with "..."; write a shorter title instead.
- For "procedural" chapters keep a plain title (e.g. "Call to Order", "Public Comment").
- For "none", repeat the provider's title as both titles.
Return JSON only: {{"chapters": [{{"id": ..., "match": ..., "line_start": ..., "line_end": ...,
"evidence_quote": ..., "short_title": ..., "standard_title": ...}}]}} with one entry per chapter
id given, ids unchanged."""

# Candidate prompt (review/62 §14), measured on the dev split only. Production keeps
# ``PROMPT_VERSION`` until the maintainer adopts it; matching rules and the reply contract are
# v1's, only the title guidance changes: the short title is now the podcast-app title (Apple's
# chapter guideline: under 45 characters and five words) and both titles lead with the item's
# distinctive words.
APP_TITLE_CHARS, APP_TITLE_WORDS = 40, 5
SYSTEM_PROMPT_V2 = f"""You title chapters of a city government meeting recording for a podcast.
Each chapter already has a title from the video provider. Those titles are often bare agenda
positions ("Item 3B") or long, clipped agenda text. Using ONLY the agenda text given, find the
agenda line(s) each chapter covers and write two titles for it.

Matching:
- Match the exact item. "3B" is item B under section 3: not 3A, not 3C, not section 3 itself.
  For a bare position, use the previous and next chapters to place it in the agenda.
- match: "item" (one agenda item), "multiple" (the chapter covers several items, e.g. "Items
  4-6"), "section" (a section heading), "procedural" (call to order, roll call, pledge,
  invocation, minutes, public comment, adjournment, recess), or "none" (you cannot find it).
- line_start/line_end: the agenda line numbers of the matched lines. evidence_quote: text copied
  VERBATIM from those lines (at least the item's own words). For "none", use null, null and "".

Titles. A resident who has not seen the agenda reads them, the short one in a podcast app's
chapter list and the standard one on the meeting's web page.
- short_title: 2 to {APP_TITLE_WORDS} words, at most {APP_TITLE_CHARS} characters. Name what sets
  this item apart from the others: the street address, the named project, program, place, person
  or organization. Prefer those words to category words such as Update, Report, Request,
  Discussion, Item or Resolution. Example (invented): "418 Elm Street porch changes", not
  "Historic Case Review".
- standard_title: at most 9 words and {STANDARD_LIMIT} characters. The same subject plus the one
  or two most useful concrete facts from the item's own words: what is proposed, where, for whom,
  or which year. Example (invented): "Front porch steps and brick skirting at 418 Elm Street".
- Count the words of each title before answering. If one is too long, drop words in this order:
  the meeting body's own name (county, city, court), the year, category words, then lesser facts.
  Never drop the distinctive subject.
- Start with the subject. Never start with Consider, Discuss, Discussion, Approve, Approval,
  Authorize, Receive, Hold, Conduct, Review, Briefing or Possible.
- No acronyms. In standard_title spell them out from the agenda (e.g. "Planned Unit
  Development"). In short_title, if the spelled-out form does not fit, name the item without it
  ("Riverside Commons zoning"). Keep an acronym only if the agenda never spells it out and
  nothing else names the item. Common ones (ISD, EMS, FY) are fine.
- Leave out outline numbers ("3.A.", "12)"), case or contract numbers, sponsor or presenter
  names in brackets, "and any appropriate action", page headers, and dollar amounts unless they
  are the subject.
- Never state an outcome. An agenda lists what will be considered, not what happened: never write
  approved, passed, adopted, denied, awarded or rejected.
- Use only facts in the agenda text. Do not guess names, amounts, places or purposes.
- Never cut a title off mid-phrase or end with "..."; write a shorter title instead.
- For "procedural" chapters keep a plain name (e.g. "Call to Order", "Public Comment",
  "Consent Agenda", "Minutes of March 3").
- For "none", repeat the provider's title as both titles.
Return JSON only: {{"chapters": [{{"id": ..., "match": ..., "line_start": ..., "line_end": ...,
"evidence_quote": ..., "short_title": ..., "standard_title": ...}}]}} with one entry per chapter
id given, ids unchanged."""
SYSTEM_PROMPTS = {"titles-v1": SYSTEM_PROMPT, "titles-v2": SYSTEM_PROMPT_V2}


# ---------------------------------------------------------------------------------------------
# Text helpers and the deterministic agenda locator
# ---------------------------------------------------------------------------------------------

_PROCEDURAL = re.compile(
    r"^\W*(?:[ivxlcdm]+\.|\d+\.|\d+\)|[a-z]\.)?\s*(?:call(?:ed)? to order|adjourn|pledge|"
    r"invocation|roll call|approval of (?:the )?consent|approval of .{0,40}minutes|minutes|"
    r"consent (?:agenda|motion)"
    r"|reading of the agenda|public (?:communication|comment|hearing\b(?! (?:on|regarding)))|"
    r"citizen (?:comments|presentations|reports)|open microphone|(?:county )?announcements?|"
    r"executive session|closed meeting|work session|regular meeting|future agenda items|"
    r"(?:city council )?requests? for (?:future|clarification)|"
    r"items? (?:to be )?(?:withdrawn|continued)|"
    r"items for deferral|recess|concluding items|report of city staff|council action|"
    r"public comments|written reports|consideration of written reports|action items|date of next)",
    re.IGNORECASE,
)
_LEADING_MARKER = re.compile(r"^\s*\(?([0-9]{1,3}|[ivxlcdm]{1,6}|[a-z]{1,2})\s*[.)]", re.I)
# "Item 5", "Item 5A", "Item C8", "Item #R1", "Item B.1" (dotted), and letter-only labels
# "Item A" / "Item VI" (review/62 §14.29).
_ITEM_REF = re.compile(
    r"^\s*(?P<addendum>addendum\s+)?items?\s+#?\s*"
    r"(?P<ref>[a-z]{1,2}\.\d{1,3}|[a-z]{0,2}-?\d{1,3}[a-z]?|[A-Z]{1,4})(?![\w.]|-[a-z])",
    re.I,
)
_STRIP_MARKER = re.compile(
    r"^\s*\(?(?:[0-9]{1,3}(?:\.(?:[0-9]{1,3}|[a-z]))*"
    r"|[ivxlcdm]{1,6}|[a-z]{1,2})\s*[.)](?!\d)\s*",
    re.I,
)


def clean_title(title: str) -> str:
    return html.unescape(title.replace("\\u0026", "&")).strip()


# Words a title-cased heading keeps in lower case unless they open it.
_SMALL_WORDS = frozenset(
    "a an and as at but by for from in into nor of on or per the to vs via with".split()
)
_WORD_PARTS = re.compile(r"([-/])")
_WORD_CORE = re.compile(r"^(\W*)(.*?)(\W*)$", re.S)


def _title_case_part(part: str, *, first: bool, shouting: bool) -> str:
    lead, core, trail = _WORD_CORE.match(part).groups()  # type: ignore[union-attr]
    if not core or any(c.isdigit() for c in core):
        return part  # "ZC-11-061", "2026-27", "#4"
    letters = [c for c in core if c.isalpha()]
    if letters and all(c.isupper() for c in letters) and len(letters) > 1:
        if not shouting or core.rstrip("s").upper() in COMMON_ACRONYMS:
            return part  # an acronym (PID, TxDOT-style caps) in a normal heading
        core = core.lower()
    elif any(c.isupper() for c in core[1:]):
        return part  # McCoy, iPad: deliberate mixed case
    lower = core.lower()
    if not first and lower in _SMALL_WORDS:
        return f"{lead}{lower}{trail}"
    return f"{lead}{lower[:1].upper()}{lower[1:]}{trail}"


# Words that an item label follows ("Item A", "Phase IV-B", "Exhibit C").
_LABEL_WORDS = frozenset(
    "item items section part phase exhibit attachment appendix schedule option alternative "
    "tract lot block zone case agenda article chapter subchapter".split()
)
_ROMAN = re.compile(r"^(?=[IVXL])X{0,3}(?:IX|IV|V?I{0,3})$|^L$")


def _label(word: str, prev: str, last: bool) -> bool:
    """An item label kept as written: a capital letter or Roman numeral after a label word
    ("Item A", "Item IV-A"), a lone capital letter ending the title, or a letter joined to a
    numeral by a hyphen ("IV-A")."""
    core = word.strip(".,;:()")
    if not core or not core.replace("-", "").isalpha() or not core.isupper():
        return False
    parts = core.split("-")
    if not all(len(p) == 1 or _ROMAN.match(p) for p in parts):
        return False
    if prev.strip(".,;:()").lower() in _LABEL_WORDS:
        return True
    return len(parts) > 1 or (len(core) == 1 and last)


def title_case(title: str) -> str:
    """Headline case for a provider chapter title, keeping acronyms, codes and mixed case.

    A title typed in capitals ("ORDINANCE ADOPTING THE FY 2027 BUDGET") is read as shouting: each
    word is capitalized and only :data:`COMMON_ACRONYMS` stay upper case. Item labels keep their
    case ("Item A", "Item IV-A"), so a label letter is not read as the article "a".
    """
    words = clean_title(title).split()
    letters = [c for c in "".join(words) if c.isalpha()]
    shouting = len(letters) >= 8 and sum(c.isupper() for c in letters) / len(letters) > 0.8
    out = []
    for i, word in enumerate(words):
        if any(c.isdigit() for c in word):
            out.append(word)  # a code or number kept whole ("ZC-11-061", "SF-1", "2026-27")
            continue
        if i > 0 and _label(word, words[i - 1], i == len(words) - 1):
            out.append(word)
            continue
        parts = _WORD_PARTS.split(word)
        out.append(
            "".join(
                p if p in "-/" else _title_case_part(p, first=i == 0 and j == 0, shouting=shouting)
                for j, p in enumerate(parts)
            )
        )
    return " ".join(out)


# Words a cut fallback title should not end on ("…of the" reads as broken).
_DANGLING = _SMALL_WORDS | {"regarding", "including", "&", "-", "–", "—"}


def fallback_short_title(provider_title: str) -> str:
    """The absolute fallback short title, used only when every model failed a chapter (§14.19).

    The provider's own title, title-cased. One over 45 characters loses its leading agenda
    markers ("2.", "6. B.", "IV)"), then is cut at a word boundary, never inside a word or
    after a small word, and ends in "…".
    """
    title = title_case(provider_title)
    if len(title) <= SHORT_FLAG:
        return title
    stripped = title
    for _ in range(3):  # "6. B. Approval of ..." has two
        stripped = _STRIP_MARKER.sub("", stripped, count=1).strip()
    if stripped:
        title = stripped[:1].upper() + stripped[1:]
    if len(title) <= SHORT_FLAG:
        return title
    words = title[:SHORT_FLAG].split()
    if title[SHORT_FLAG - 1] != " " and title[SHORT_FLAG : SHORT_FLAG + 1] not in {"", " "}:
        words = words[:-1]  # the last word was cut
    while len(words) > 1 and (
        len(" ".join(words)) > SHORT_FLAG - 1 or words[-1].strip(" ,;:/(").lower() in _DANGLING
    ):
        words = words[:-1]
    if not words:  # one word longer than the limit
        return title[: SHORT_FLAG - 1] + "…"
    return " ".join(words).rstrip(" ,;:-–—/&(") + "…"


# A title that only names a position: "Item 65", "Items 55 - 60", "Item B.1 (Part 2 of 2)".
POSITION_ONLY = re.compile(
    r"^\s*items?\s+#?[\w.\-]{1,7}(?:\s*(?:,|&|-|–|and)\s*#?[\w.\-]{1,7})*"
    r"(?:\s*\(part \d+ of \d+\))?\s*$",
    re.I,
)


def reopen_for_locator(state: Mapping[str, Any], ids: Sequence[str]) -> tuple[dict, list[str]]:
    """Bring a title state to :data:`LOCATOR_VERSION`, reopening the chapters an older locator
    left without an LLM title: provider-title fallbacks and position-only titles lose their title
    and their failures, so the chain asks for them again. Returns the state and the reopened ids.
    """
    out = dict(state)
    reopened: list[str] = []
    if out.get("locator_version") != LOCATOR_VERSION and out.get("titles") is not None:
        titles = dict(out.get("titles") or {})
        failures = dict(out.get("failures") or {})
        fallbacks = set(out.get("provider_fallbacks") or ())
        for cid in ids:
            short = str((titles.get(cid) or {}).get("short") or "")
            if cid in fallbacks or (cid in titles and POSITION_ONLY.match(clean_title(short))):
                titles.pop(cid, None)
                failures.pop(cid, None)
                reopened.append(cid)
        out["titles"], out["failures"] = titles, failures
        if reopened:
            out["status"] = "pending"
            out["provider_fallbacks"] = [
                c for c in out.get("provider_fallbacks") or () if c not in reopened
            ]
    out["locator_version"] = LOCATOR_VERSION
    return out, reopened


def _norm(value: str) -> str:
    return _evidence_comparison_text(value.replace("\xa0", " ").replace("‐", "-")).casefold()


def _marker_lines(lines: list[str], marker: str, *, exact_case: bool = False) -> list[int]:
    """Lines that open with ``marker``: "5.", "(5)", "R1 -", "Item #R1-", "#R10 - ", or the
    marker alone on its line ("R5", "27.", never a bare "27"). ``exact_case`` keeps a letter
    label ("A") from matching lower-case sub-items ("a.")."""
    # What may follow the marker. A number or a lone letter needs punctuation ("8.", "A)") or,
    # for a number, text on the same line: a bare "8" is a page number and "a ca. 1951 house"
    # is prose. A label mixing letters and digits ("R5", "S2") may also stand alone.
    if marker.isalpha() and len(marker) == 1:
        after = r"\s*[.):]|\s*[-–]\s"
    elif marker.isdigit():
        after = r"\s*[.):]|\s*[-–]\s|\s+\S"
    else:
        after = r"\s*[.):]|\s*[-–]\s|\s+\S|\s*$"
    pattern = re.compile(
        rf"^\s*(?:item\s*)?#?\s*\(?{re.escape(marker)}(?:{after})",
        0 if exact_case else re.I,
    )
    return [i for i, line in enumerate(lines, 1) if pattern.match(line.replace("\xa0", " "))]


# A leading item number on a descriptive title ("27. 23-2577 An ordinance ..."): when the text
# is not found, the agenda line with that number is (Legistar prints the file id elsewhere).
_LEADING_NUMBER = re.compile(r"^\s*(\d{1,3})[.)]\s")


def locate_expected(title: str, agenda_text: str) -> dict[str, Any]:
    """Deterministic expected agenda anchor line(s) for one provider chapter (1-based).

    ``status``: ``located`` (one anchor), ``ambiguous`` (several candidate anchors, listed),
    ``absent`` (no agenda line found). Position-only titles resolve by outline reference;
    others by the provider title's own text (its outline marker stripped). These are machine
    labels: the eval reviewed ambiguous/absent ones by hand; production checks only ``located``.
    """
    lines = agenda_text.splitlines()
    t = clean_title(title)
    m = _ITEM_REF.match(t)
    if m:
        ref = m["ref"]
        if m["addendum"]:
            header = [i for i, line in enumerate(lines, 1) if re.search(r"addendum", line, re.I)]
            if not header:
                return {"status": "absent", "reason": "no addendum in agenda text"}
            candidates = [i for i in _marker_lines(lines, ref) if i > header[0]]
        else:
            compact = re.fullmatch(r"(\d{1,3})([a-z])", ref, re.I)
            if compact:
                parents = _marker_lines(lines, compact[1])
                candidates = []
                for parent in parents:
                    nxt = next(
                        (p for p in _marker_lines(lines, str(int(compact[1]) + 1)) if p > parent),
                        len(lines) + 1,
                    )
                    candidates += [c for c in _marker_lines(lines, compact[2]) if parent < c < nxt]
            elif ref.isalpha():
                # A letter or Roman-numeral label: section headings use capitals.
                candidates = _marker_lines(lines, ref.upper(), exact_case=True)
            else:
                candidates = _marker_lines(lines, ref)
                if not candidates and re.fullmatch(r"[a-z]{1,2}-?\d{1,3}", ref, re.I):
                    letters, digits = re.match(r"([a-z]+)-?(\d+)", ref, re.I).groups()
                    # "C8" is usually item 8 under a "C." section heading (Austin boards);
                    # only then fall back to a line starting with the identifier itself.
                    # Section headings use the capital letter; "c." sub-items do not count.
                    headers = [
                        h
                        for h in _marker_lines(lines, letters)
                        if lines[h - 1].lstrip(" (").startswith(letters.upper())
                    ]
                    if len(headers) == 1:
                        nxt = next(
                            (
                                h
                                for h in _marker_lines(lines, chr(ord(letters[-1].upper()) + 1))
                                if h > headers[0]
                            ),
                            len(lines) + 1,
                        )
                        candidates = [
                            c for c in _marker_lines(lines, digits) if headers[0] < c < nxt
                        ]
                    if not candidates:
                        pattern = re.compile(rf"^\s*{letters}\s*-?\s*{digits}\b", re.I)
                        candidates = [i for i, ln in enumerate(lines, 1) if pattern.match(ln)]
    else:
        text = _norm(_STRIP_MARKER.sub("", t))[:60].strip()
        if not text:
            return {"status": "absent", "reason": "empty title text"}
        candidates = []
        for i in range(1, len(lines) + 1):
            if not _norm(lines[i - 1]):
                continue  # a blank line is never an anchor (its window starts on the next one)
            window = _norm(" ".join(lines[i - 1 : i + 3]))
            bare_head = _STRIP_MARKER.sub("", lines[i - 1])
            bare_window = (
                _norm(" ".join([bare_head, *lines[i : i + 3]]))
                if bare_head.strip() and bare_head != lines[i - 1]
                else ""
            )
            if (
                window.startswith(text[:25])
                or bare_window.startswith(text[:25])
                or (text in window and text[:12] in _norm(lines[i - 1]))
                or (bare_window and text in bare_window and text[:12] in _norm(bare_head))
            ):
                candidates.append(i)
        if len(candidates) > 1:
            # Look-alike items ("Consideration and Approval of FY 2012 Budget Adjustment to the
            # ...") share a 25-character head: keep the line(s) sharing the longest prefix with
            # the whole title text.
            full = _norm(_STRIP_MARKER.sub("", t))

            def _prefix_len(win: str) -> int:
                n = 0
                for a, b in zip(full, win, strict=False):
                    if a != b:
                        break
                    n += 1
                return n

            def shared(i: int) -> int:
                raw_win = _norm(" ".join(lines[i - 1 : i + 3]))
                bare_win = _norm(" ".join([_STRIP_MARKER.sub("", lines[i - 1]), *lines[i : i + 3]]))
                return max(_prefix_len(raw_win), _prefix_len(bare_win))

            best = max(shared(c) for c in candidates)
            candidates = [c for c in candidates if shared(c) == best]

        # A title spanning several lines matches at each of its first lines; keep the first,
        # unless the next line starts its own outline item.
        def _starts_with_marker(line: str) -> bool:
            stripped = _STRIP_MARKER.sub("", line)
            return bool(stripped.strip()) and stripped != line

        candidates = [
            c for c in candidates if c - 1 not in candidates or _starts_with_marker(lines[c - 1])
        ]
        number = _LEADING_NUMBER.match(t)
        if not candidates and number:
            candidates = _marker_lines(lines, number[1])
    if not candidates:
        return {"status": "absent", "reason": "no matching agenda line"}
    if len(candidates) > 1:
        return {"status": "ambiguous", "candidates": candidates}
    return {"status": "located", "anchor": candidates[0]}


def locate_evidence(evidence_text: str, agenda_text: str) -> dict[str, Any] | None:
    """The agenda line a generated chapter was placed on, from its stored ``evidence_text``.

    A generated chapter keeps the agenda text its locator quoted, which names the line exactly;
    the title is only a paraphrase of it ("Adjourn" for "XII. Adjourn"). ``None`` when the quote
    is missing, too short to mean anything, or matches no line, so the caller falls back to the
    title. Several matching lines are narrowed by the quote's following lines, then reported
    ``ambiguous`` for the neighbour rule in ``chapter_windows``.
    """
    raw = [line for line in str(evidence_text or "").splitlines() if _norm(line)]
    quoted = [_norm(line) for line in raw]
    quoted_bare = [_norm(_STRIP_MARKER.sub("", line)) for line in raw]
    if not quoted or len(quoted[0]) < 6:
        return None
    lines = agenda_text.splitlines()
    normed = [_norm(line) for line in lines]
    bare = [_norm(_STRIP_MARKER.sub("", line)) for line in lines]
    head, head_bare = quoted[0], quoted_bare[0]

    def exact(i: int) -> bool:
        return bool(normed[i]) and (normed[i] == head or bare[i] == head or bare[i] == head_bare)

    def prefix(i: int) -> bool:
        return any(
            line and (line.startswith(h) or (len(line) >= 6 and h.startswith(line)))
            for line in (normed[i], bare[i])
            for h in (head, head_bare)
        )

    indexes = range(len(lines))
    # An exact line beats a longer line that merely starts with the quote ("Budget" against
    # "Budget amendment"); prefixes remain for a quote that wraps or trails the heading.
    candidates = [i + 1 for i in indexes if exact(i)] or [i + 1 for i in indexes if prefix(i)]

    def follows(c: int, parts: list[str], source: list[str]) -> bool:
        window = " ".join(n for n in source[c - 1 : c + len(parts)] if n)
        return window.startswith(" ".join(parts)[:60])

    if len(candidates) > 1 and len(quoted) > 1:
        narrowed = [
            c for c in candidates if follows(c, quoted, normed) or follows(c, quoted_bare, bare)
        ]
        candidates = narrowed or candidates
    if not candidates:
        return None
    if len(candidates) > 1:
        return {"status": "ambiguous", "candidates": candidates}
    return {"status": "located", "anchor": candidates[0]}


def locate_chapter(chapter: Mapping[str, Any], agenda_text: str) -> dict[str, Any]:
    """Where one chapter sits in the agenda: its stored evidence line, else its title.

    Provider chapters carry no evidence, so they are located by title exactly as before.
    """
    found = locate_evidence(str(chapter.get("evidence_text") or ""), agenda_text)
    if found is not None:
        return found
    return locate_expected(clean_title(str(chapter.get("title") or "")), agenda_text)


# ---------------------------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------------------------


def numbered(lines: list[str], start: int, end: int) -> str:
    return "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))


def chapter_block(cid: str, chapters: Sequence[Mapping[str, Any]], index: int) -> str:
    prev_t = chapters[index - 1]["title"] if index > 0 else "(none: first chapter)"
    next_t = chapters[index + 1]["title"] if index + 1 < len(chapters) else "(none: last chapter)"
    return (
        f"Chapter id: {cid}\nProvider title: {clean_title(chapters[index]['title'])}\n"
        f"Previous chapter: {clean_title(prev_t)}\nNext chapter: {clean_title(next_t)}"
    )


def build_messages(
    *,
    body: str,
    published: str,
    agenda_text: str,
    chapters: Sequence[Mapping[str, Any]],
    rows: Sequence[tuple[str, int]],
) -> list[dict]:
    """The frozen variant-d messages: the whole numbered agenda and one block per chapter.

    ``chapters`` is the meeting's full served chapter list (for previous/next titles); ``rows``
    are the ``(chapter_id, index)`` pairs this request titles.
    """
    lines = agenda_text.splitlines()
    head = f"Meeting: {body or ''} ({(published or '')[:10]})"
    blocks = "\n\n".join(chapter_block(cid, chapters, index) for cid, index in rows)
    user = (
        f"{head}\n\nAGENDA (numbered lines):\n{numbered(lines, 1, len(lines))}\n\n"
        f"CHAPTERS:\n{blocks}"
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def ensure_contract(name: str = CONTRACT):
    from pydantic import BaseModel, ConfigDict, Field

    from citypods.compute.structured import register_response_model

    class Chapter(BaseModel):
        model_config = ConfigDict(extra="ignore")
        id: str
        match: str
        line_start: int | None = None
        line_end: int | None = None
        evidence_quote: str = ""
        short_title: str = Field(default="", max_length=200)
        standard_title: str = Field(default="", max_length=300)

    class Response(BaseModel):
        model_config = ConfigDict(extra="ignore")
        chapters: list[Chapter] = Field(default_factory=list, max_length=300)

    return register_response_model(name, Response)


# ---------------------------------------------------------------------------------------------
# Mechanical validation. Every check is deterministic; none is a quality judgment.
# ---------------------------------------------------------------------------------------------

_OUTCOME = re.compile(
    r"\b(?:approved|passed|adopted|denied|awarded|rejected|tabled|ratified|failed|"
    r"approves|passes|adopts|denies|awards|rejects)\b",
    re.I,
)
# A title ending in a joining word looks cut off. "A" counts only in lower case: a capital
# "A" ending a title is an item label ("Item A", "Item IV-A"), not the article.
_CLIPPED_END = re.compile(
    r"(?:\.\.\.|…|\b(?:and|or|of|for|the|an|to|in|on|with|by|from|at|regarding|including)"
    r"|\b(?-i:a))\s*$",
    re.I,
)
_ACRONYM = re.compile(r"\b[A-Z]{2,6}s?\b")
# Agenda PDFs use typographic hyphens and dashes (U+2010 in "Discussion and Action ‐ Truck
# Purchase"); models quote them as "-". Mapped on both sides of this lane's evidence check only.
_DASHES = str.maketrans({d: "-" for d in "\u2010\u2011\u2012\u2013\u2014\u2212"})
COMMON_ACRONYMS = {
    "TX",
    "US",
    "USA",
    "ISD",
    "EMS",
    "FY",
    "LLC",
    "INC",
    "AM",
    "PM",
    "ADA",
    "HVAC",
    "II",
    "III",
    "IV",
    "VI",
    "VII",
    "VIII",
    "IX",
    "XI",
    "XII",
    "HOA",
    "DFW",
    "ID",
    "TV",
    "PD",
    "CEO",
    "CPA",
}


def sibling_overreach(lines: list[str], anchor: int, start: int, end: int) -> bool:
    """The cited span runs into another item of the anchor's own outline level (3A -> 3B)."""
    head = _LEADING_MARKER.match(lines[anchor - 1].replace("\xa0", " "))
    if not head:
        return False
    # Numbers vs letters only: a single "c." or "i." is as often a letter item as a numeral.
    kind = head[1].isdigit()
    for i in range(start, end + 1):
        if i == anchor:
            continue
        m = _LEADING_MARKER.match(lines[i - 1].replace("\xa0", " "))
        if m and m[1].isdigit() == kind:
            return True
    return False


def candidate_flags(
    cand: Mapping[str, Any], agenda_text: str, provider_title: str
) -> tuple[dict[str, Any], tuple[int, int] | None]:
    """Mechanical flags for one answer, and its verified agenda span (None when unverified)."""
    lines = agenda_text.splitlines()
    flags: dict[str, Any] = {}
    short = (cand.get("short_title") or "").strip()
    standard = (cand.get("standard_title") or "").strip()
    match = cand.get("match")
    flags["bad_match_kind"] = match not in MATCH_KINDS
    flags["empty_title"] = not short or not standard
    flags["short_overlong"] = len(short) > SHORT_FLAG
    flags["standard_overlong"] = len(standard) > STANDARD_FLAG
    flags["clipped"] = bool(_CLIPPED_END.search(short) or _CLIPPED_END.search(standard)) or any(
        t.count("(") != t.count(")") for t in (short, standard)
    )
    quote = cand.get("evidence_quote") or ""
    span = None
    if match in {"item", "section", "multiple", "procedural"} and quote:
        start, end = cand.get("line_start"), cand.get("line_end")
        if isinstance(start, int) and isinstance(end, int) and 1 <= start <= end <= len(lines):
            try:
                s, e, _moved = _evidence_span(
                    [line.translate(_DASHES) for line in lines],
                    line_start=start,
                    line_end=end,
                    evidence_quote=quote.translate(_DASHES),
                )
                span = (s, e)
            except ValueError:
                span = None
        flags["evidence_unverified"] = span is None
    elif match in {"item", "section", "multiple"}:
        flags["evidence_unverified"] = True
    else:
        flags["evidence_unverified"] = False
    source = (
        (quote + " " + agenda_text).casefold()
        if span is None
        else _norm(" ".join(lines[span[0] - 1 : span[1]]))
    )
    flags["invented_outcome"] = any(
        w.casefold() not in source for t in (short, standard) for w in _OUTCOME.findall(t)
    )
    acronyms = {a.rstrip("s") for t in (short, standard) for a in _ACRONYM.findall(t)}
    flags["unexplained_acronyms"] = sorted(a for a in acronyms - COMMON_ACRONYMS if len(a) > 1)
    flags["unchanged"] = clean_title(provider_title).casefold() == standard.casefold()
    return flags, span


def item_agrees(
    match: Any, span: tuple[int, int] | None, lines: list[str], anchor: Mapping[str, Any] | None
) -> bool | None:
    """Whether an answer cites the expected agenda item. None when there is nothing to check.

    ``anchor`` is a gold label (eval) or a :func:`locate_expected` result (production); an
    ``expect: procedural`` hint exists only on gold labels.
    """
    if not anchor:
        return None
    status = anchor.get("status")
    if status == "absent":
        # Abstaining is right; a procedural chapter may also be named as procedural.
        allowed = {"none", "procedural"} if anchor.get("expect") == "procedural" else {"none"}
        return match in allowed
    if status != "located":
        return None
    line = anchor["anchor"]
    if match in {"item", "multiple", "section"}:
        return (
            span is not None
            and span[0] <= line <= span[1]
            and not (match == "item" and sibling_overreach(lines, line, *span))
        )
    if match == "procedural":
        # A procedural answer is right when the gold says so, or when its verified span covers
        # the anchor and that agenda line is itself procedural (a provider title padded with
        # page-header text can be classed "item" while the agenda line is ADJOURNMENT).
        return anchor.get("expect") == "procedural" or (
            span is not None
            and span[0] <= line <= span[1]
            and bool(_PROCEDURAL.search(lines[line - 1]))
        )
    return False


def runtime_failures(
    cand: Mapping[str, Any] | None, agenda_text: str, provider_title: str
) -> tuple[list[str], tuple[int, int] | None]:
    """Why production rejects one chapter's answer (empty: accepted), and its verified span.

    The eval's hard failures, plus the item check: when the locator finds exactly one anchor
    line for the provider title, the answer must cite it (an abstention there fails too). With
    no single anchor there is nothing to check against, and the answer stands on its own checks.
    """
    if cand is None:
        return ["missing"], None
    flags, span = candidate_flags(cand, agenda_text, provider_title)
    failures = [k for k in HARD_FLAGS if flags[k]]
    located = locate_expected(provider_title, agenda_text)
    if located["status"] == "located":
        if item_agrees(cand.get("match"), span, agenda_text.splitlines(), located) is False:
            failures.append("locator_disagrees")
    return failures, span


# ---------------------------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------------------------


def chain_models() -> tuple[str, ...]:
    """The fallback order: the ``chapter-titles`` lane's ``models``, first to last."""
    from citypods.compute.llm_lanes import lane_for

    return lane_for(PURPOSE).models


def chapters_hash(chapters: Sequence[Mapping[str, Any]], ids: Sequence[str]) -> str:
    """Identity of the provider chapter list a title state was built for."""
    # A generated chapter's evidence line picks its agenda window, so a corrected quote is a new
    # chapter list; provider chapters carry none and keep their hash.
    payload = [
        [
            cid,
            clean_title(str(ch.get("title") or "")),
            *([ev] if (ev := ch.get("evidence_text")) else []),
        ]
        for cid, ch in zip(ids, chapters, strict=True)
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()[:16]


# A model here has a single, often unavailable route, so its jobs may also run on the rest of the
# chain. The Worker keeps such a job on its first model and uses the others only while that model
# is unavailable (cooling after failures, or timed out twice for the job).
_MODELS_WITH_FALLBACK = ("minimaxai/minimax-m3.1-flash",)


def _job_models(model: str) -> tuple[str, ...]:
    """``model``, followed by the models that may answer its job while it is unavailable."""
    if model not in _MODELS_WITH_FALLBACK:
        return (model,)
    return (model, *(other for other in chain_models() if other != model))


def build_title_job(
    *,
    episode_uid: str,
    body: str,
    published: str,
    agenda_text: str,
    agenda_source_hash: str,
    chapters: Sequence[Mapping[str, Any]],
    rows: Sequence[tuple[str, int]],
    model: str,
):
    """One request pinned to ``model``: a later model is a new recipe, never a retry of this one."""
    from citypods.chapter_artifacts import recipe_hash
    from citypods.chapter_title_window import CONTRACT as WINDOW_CONTRACT
    from citypods.chapter_title_window import build_messages as window_messages
    from citypods.chapter_title_window import ensure_contract as ensure_window_contract
    from citypods.compute.base import InferenceJob
    from citypods.compute.llm import TASK_VERSIONS
    from citypods.compute.llm_policy import LLMRequestPolicy

    ensure_window_contract()
    messages = window_messages(
        body=body, published=published, agenda_text=agenda_text, chapters=chapters, rows=rows
    )
    recipe = recipe_hash(
        task=TASK,
        task_version=TASK_VERSIONS[TASK],
        episode_uid=episode_uid,
        source_hash=agenda_source_hash,
        model=model,
        prompt_version=LANE_PROMPT_VERSION,
        pipeline_version=PIPELINE_VERSION,
        # The exact chapter text sent, so a provider title edit is a new recipe.
        messages_hash=hashlib.sha256(json.dumps(messages).encode()).hexdigest(),
    )
    return InferenceJob(
        task=TASK,
        recipe_hash=recipe,
        inputs={
            "messages": messages,
            "structured_output": WINDOW_CONTRACT,
            "max_tokens": OUTPUT_TOKENS_PER_CHAPTER * len(rows) + OUTPUT_TOKENS_PER_CHAPTER,
            "max_tokens_mode": "route_max",
            "packet": {"items": len(rows)},
            "llm_policy": LLMRequestPolicy(
                allowed_models=_job_models(model),
                purpose=PURPOSE,
                # Finalized on a later pass of the lane, so Worker-owned queueing is safer than a
                # runner-side deadline (as for chapter-agenda).
                queue_only=True,
            ),
        },
    )


BUNDLE_PROMPT_VERSION = "window-v1-bundle"


def bundle_chapter_id(uid: str, cid: str) -> str:
    """A chapter id unique across the meetings of one bundled call."""
    return f"{uid}|{cid}"


def unbundle_answers(answers: Mapping[str, Mapping[str, Any]], uid: str) -> dict[str, dict]:
    """One meeting's answers, under their own chapter ids, from a bundled call's flat answer."""
    prefix = f"{uid}|"
    return {
        cid[len(prefix) :]: dict(answer)
        for cid, answer in answers.items()
        if isinstance(cid, str) and cid.startswith(prefix)
    }


def bundle_prompt_chars(member: Mapping[str, Any]) -> int:
    """Size one meeting adds to a bundled prompt, for packing.

    Measured as it is sent: chapter ids carry their ``uid|`` prefix, plus the section separator and
    a share of the count note (``BUNDLE_SECTION_OVERHEAD``), so a pack that fits here fits the
    bound once rendered.
    """
    from citypods.chapter_title_window import BUNDLE_SECTION_OVERHEAD, meeting_block

    return BUNDLE_SECTION_OVERHEAD + len(
        meeting_block(
            body=member["body"],
            published=member["published"],
            agenda_text=member["agenda_text"],
            chapters=member["chapters"],
            rows=[(bundle_chapter_id(member["uid"], cid), index) for cid, index in member["rows"]],
        )
    )


def build_bundle_job(members: Sequence[Mapping[str, Any]], *, model: str):
    """One request, pinned to ``model``, titling several meetings' chapters (review/62 §14.21).

    A member is ``uid``, ``body``, ``published``, ``agenda_text``, ``agenda_source_hash``,
    ``chapters`` and ``rows`` (chapter id, index) as for ``build_title_job``. The recipe covers
    every member's exact chapter text, so any member's change makes a new bundle rather than
    reusing a stale answer.
    """
    from citypods.chapter_artifacts import recipe_hash
    from citypods.chapter_title_window import CONTRACT as WINDOW_CONTRACT
    from citypods.chapter_title_window import build_bundle_messages
    from citypods.chapter_title_window import ensure_contract as ensure_window_contract
    from citypods.compute.base import InferenceJob
    from citypods.compute.llm import TASK_VERSIONS
    from citypods.compute.llm_policy import LLMRequestPolicy

    ensure_window_contract()
    messages = build_bundle_messages(
        [
            {
                "body": m["body"],
                "published": m["published"],
                "agenda_text": m["agenda_text"],
                "chapters": m["chapters"],
                "rows": [(bundle_chapter_id(m["uid"], cid), index) for cid, index in m["rows"]],
            }
            for m in members
        ]
    )
    total = sum(len(m["rows"]) for m in members)
    members_key = hashlib.sha256(
        json.dumps([[m["uid"], m["agenda_source_hash"]] for m in members]).encode()
    ).hexdigest()
    recipe = recipe_hash(
        task=TASK,
        task_version=TASK_VERSIONS[TASK],
        episode_uid=f"bundle:{members[0]['uid']}",
        source_hash=members_key,
        model=model,
        prompt_version=BUNDLE_PROMPT_VERSION,
        pipeline_version=PIPELINE_VERSION,
        messages_hash=hashlib.sha256(json.dumps(messages).encode()).hexdigest(),
    )
    return InferenceJob(
        task=TASK,
        recipe_hash=recipe,
        inputs={
            "messages": messages,
            "structured_output": WINDOW_CONTRACT,
            "max_tokens": OUTPUT_TOKENS_PER_CHAPTER * total + OUTPUT_TOKENS_PER_CHAPTER,
            "max_tokens_mode": "route_max",
            "packet": {"items": total},
            "llm_policy": LLMRequestPolicy(
                allowed_models=_job_models(model), purpose=PURPOSE, queue_only=True
            ),
        },
    )


def parse_answers(output: Any) -> dict[str, dict]:
    """Per-chapter answers by id. Raises ValueError on an unparseable reply."""
    from citypods.chapter_jobs import _response_content
    from citypods.chapter_title_window import ensure_contract as ensure_window_contract
    from citypods.compute.structured import parse_structured_json

    model = ensure_window_contract()
    content = _response_content(output)
    parsed = model.model_validate(parse_structured_json(content, context="chapter titles"))
    return {c.id: c.model_dump() for c in parsed.chapters}


def finalize_titles(
    answers: Mapping[str, Mapping[str, Any]],
    *,
    agenda_text: str,
    chapters: Sequence[Mapping[str, Any]],
    rows: Sequence[tuple[str, int]],
    model: str,
    route_id: str | None,
    recipe: str,
    rejected: dict[str, dict] | None = None,
) -> tuple[dict[str, dict], list[str], dict[str, list[str]]]:
    """Split one job's answers into accepted titles, abstentions and failures, by chapter id.

    ``rejected``, when given, is filled with what each rejected answer said
    (``rejected_answer``, review/62 §14.27) so fallbacks can be studied; it never changes what
    is accepted.

    Window-first (review/62 §14.15): each chapter's answer is checked against its own item
    window (``window_failures``). The window fixes the item, so there is no locator cross-check,
    and a chapter the agenda lacks is titled from its provider title rather than abstained: the
    abstention list is always empty. A failure goes to the next model.
    """
    from citypods.chapter_title_window import (
        chapter_windows,
        grounding_source,
        rejected_answer,
        served_titles,
        window_failures,
    )

    windows = chapter_windows(agenda_text, chapters)
    accepted: dict[str, dict] = {}
    failed: dict[str, list[str]] = {}
    for cid, index in rows:
        provider_title = str(chapters[index].get("title") or "")
        cand = answers.get(cid)
        window = windows[index]
        source = grounding_source(agenda_text, window, provider_title)
        failures = window_failures(cand, source, provider_title)
        if failures:
            failed[cid] = failures
            if rejected is not None and cand is not None:
                rejected[cid] = rejected_answer(cand, source, provider_title)
            continue
        assert cand is not None
        served = served_titles(cand)
        located = window["status"] == "item"
        accepted[cid] = {
            "standard": served["standard_title"],
            "short": served["short_title"],
            "match": "item" if located else "absent",
            "line_start": window["start"] if located else None,
            "line_end": window["end"] if located else None,
            "provider_title": clean_title(provider_title),
            "model": model,
            "route_id": route_id,
            "recipe": recipe,
            "prompt_version": LANE_PROMPT_VERSION,
            "pipeline_version": PIPELINE_VERSION,
        }
    return accepted, [], failed


def current_state(ep: Any) -> Mapping[str, Any]:
    """The stored title state, or empty once the episode's agenda artifact has moved on.

    Titles are validated against one agenda artifact (its key is content-addressed). Until the
    lane re-titles the meeting, a newer agenda serves the provider title (or #1855 overlay),
    never a title checked against the old one.
    """
    state = getattr(ep, "provider_chapter_titles", None)
    if not isinstance(state, Mapping) or not state:
        return {}
    agenda_key = (getattr(ep, "links", None) or {}).get("agenda_text_artifact_key")
    return state if agenda_key and state.get("source_artifact") == agenda_key else {}


def served_title(state: Mapping[str, Any] | None, cid: str) -> str | None:
    """The standard title to serve for one chapter, or None to keep what is served today."""
    if not isinstance(state, Mapping):
        return None
    titles = state.get("titles")
    entry = titles.get(cid) if isinstance(titles, Mapping) else None
    title = entry.get("standard") if isinstance(entry, Mapping) else None
    return title if isinstance(title, str) and title.strip() else None
