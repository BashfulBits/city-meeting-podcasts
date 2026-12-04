"""Item-window titles, the lane's prompt for provider chapters (GH#2859, review/62 §14.13, §14.15).

The meeting-level stages (variant d) ask a model to find each chapter's agenda line, quote it and
title it. Almost every chapter they cannot finish fails on the finding and quoting, not on the
title. This tier removes that part of the task:

1. **Deterministic window.** For each chapter, the locator (``locate_chapter``: a generated
   chapter's evidence line, else its title) picks the agenda anchor. An ambiguous anchor is
   resolved by the neighbouring chapters: the one candidate between the previous chapter's anchor
   and the next chapter's. The window is the item's own text, from the anchor up to the next
   agenda item marker, never past the next chapter's anchor, capped in lines and characters. A
   bare heading ("EXECUTIVE SESSION") also takes the lines under it, up to that same bound.
2. **Title only.** The model receives the provider title and that text (or, when the agenda has
   no such item, the provider title alone) and returns two titles. It matches nothing, so it
   cannot pick a wrong item: the item is whatever the window says.
3. **Mechanical checks** (``window_failures``): a short title of at most 45 characters, not cut
   off, no outcome the text does not state, and every distinctive word found in the window or
   the provider title.

Nothing here calls a model or reads configuration. Since review/62 §14.15 the lane is window-first:
``provider_chapter_titles.build_title_job`` sends this prompt and ``finalize_titles`` applies
``window_failures``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from citypods.chapter_title_rubric import _WORD
from citypods.provider_chapter_titles import (
    _CLIPPED_END,
    _LEADING_MARKER,
    _OUTCOME,
    COMMON_ACRONYMS,
    STANDARD_FLAG,
    _norm,
    clean_title,
    locate_chapter,
)

WINDOW_PROMPT_VERSION = "window-v1"
CONTRACT = "chapter-title-window"
# Hard limit for the short title: every chapter surface a podcast app shows (review/62 §13.5).
SHORT_HARD = 45
ITEM_MAX_LINES = 12
ITEM_MAX_CHARS = 1500
# An anchor line shorter than this (marker and spaces aside) is a heading: the window also takes
# the lines under it.
HEADING_CHARS = 40
# A title word counts as grounded when a word of the source shares this many leading letters
# ("recognition" / "recognizing"); shorter words must match whole.
STEM_CHARS = 6

WINDOW_PROMPT = """You title chapters of a city government meeting recording for a podcast.
Each chapter comes with the video provider's title and, when it was found, the agenda item's own
text. The item has already been matched for you: title exactly that text, nothing else.

A resident who has not seen the agenda reads the titles: the short one in a podcast app's
chapter list, the standard one on the meeting's web page.
- short_title: at most 40 characters; five words or fewer reads best. Name what sets this item
  apart: the street address, the named project, program, place, person or organization. Prefer
  those words to category words such as Update, Report, Request, Discussion, Item or Resolution.
  Example (invented): "418 Elm Street porch changes", not "Historic Case Review".
- standard_title: at most 65 characters. The same subject plus the one or two most useful
  concrete facts from the item's text: what is proposed, where, for whom, or which year.
- Start with the subject. Never start with Consider, Discuss, Discussion, Approve, Approval,
  Authorize, Receive, Hold, Conduct, Review, Briefing or Possible.
- Use only words and facts in the given text. No acronyms unless the text never spells them out;
  common ones (ISD, EMS, FY) are fine.
- Leave out outline numbers ("3.A.", "12)"), case or contract numbers, sponsor or presenter names
  in brackets, "and any appropriate action", page headers, and dollar amounts unless they are the
  subject.
- Never state an outcome: never write approved, passed, adopted, denied, awarded or rejected.
- Procedural items keep a plain name ("Call to Order", "Public Comment", "Executive Session",
  "Consent Agenda"). An executive session may name its listed subject ("Executive Session: City
  Manager hiring") if it fits.
- When the agenda text is missing, write the titles from the provider's title alone: drop outline
  numbers and boilerplate, and never add a subject it does not name ("Addendum Item 16" stays
  "Addendum Item 16").
- Never cut a title off mid-phrase or end with "..."; write a shorter title instead.
Return JSON only: {"chapters": [{"id": ..., "short_title": ..., "standard_title": ...}]} with one
entry per chapter id given, ids unchanged."""


def _caps_heading(line: str) -> bool:
    """An unmarked all-caps line ("PUBLIC COMMENT"): a new heading, not a continuation."""
    letters = [c for c in line if c.isalpha()]
    return len(line.strip()) < 60 and len(letters) >= 4 and all(c.isupper() for c in letters)


def item_window(lines: Sequence[str], anchor: int, stop: int | None = None) -> tuple[int, int]:
    """The item's own lines (1-based, inclusive): the anchor and its continuation lines.

    An item ends at the first blank line or line starting with an outline marker, before
    ``stop`` (the next chapter's anchor) and within the line and character caps. A heading
    anchor ("EXECUTIVE SESSION") instead takes the marked sub-items directly under it, with their
    continuation lines, and ends at the first unmarked line that does not continue one (the next
    heading), or at a sibling of a marked anchor ("1. Oak Street rezoning" stops at "2.").
    """
    last = len(lines) if stop is None else min(len(lines), stop - 1)
    last = min(max(last, anchor), anchor + ITEM_MAX_LINES - 1)
    heading = len(_LEADING_MARKER.sub("", lines[anchor - 1]).strip()) < HEADING_CHARS
    own = _LEADING_MARKER.match(lines[anchor - 1].replace("\xa0", " "))
    end, chars, in_sub = anchor, len(lines[anchor - 1]), False
    for i in range(anchor + 1, last + 1):
        line = lines[i - 1].replace("\xa0", " ")
        mark = _LEADING_MARKER.match(line)
        marked = bool(mark)
        if heading and own and mark and mark[1].isdigit() == own[1].isdigit():
            break  # a sibling ("1." then "2."): a short item, not a heading over sub-items
        if chars + len(line) > ITEM_MAX_CHARS:
            break
        if not line.strip():
            if heading:
                in_sub = False
                continue
            break
        if heading:
            if marked:
                in_sub = True
            elif not in_sub or _caps_heading(line):
                break
        elif marked:
            break
        chars += len(line)
        end = i
    return anchor, end


def chapter_windows(
    agenda_text: str, chapters: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """One window per chapter: ``{"status": "item", "start", "end"}`` or ``{"status": "absent"}``.

    ``chapters`` is the meeting's served chapter list, in order (``title`` per chapter).
    """
    lines = agenda_text.splitlines()
    found = [locate_chapter(c, agenda_text) for c in chapters]
    anchors: list[int | None] = [f["anchor"] if f["status"] == "located" else None for f in found]
    # Ambiguous anchors: keep the one candidate between the neighbouring chapters' anchors.
    for i, f in enumerate(found):
        if f["status"] != "ambiguous":
            continue
        lo = next((a for a in reversed(anchors[:i]) if a is not None), 0)
        hi = next((a for a in anchors[i + 1 :] if a is not None), len(lines) + 1)
        inside = [c for c in f.get("candidates") or [] if lo <= c <= hi]
        if len(inside) == 1:
            anchors[i] = inside[0]
    out = []
    for i, anchor in enumerate(anchors):
        if anchor is None:
            out.append({"status": "absent"})
            continue
        stop = next((a for a in anchors[i + 1 :] if a is not None and a > anchor), None)
        start, end = item_window(lines, anchor, stop)
        out.append({"status": "item", "anchor": anchor, "start": start, "end": end})
    return out


def window_text(agenda_text: str, window: Mapping[str, Any]) -> str:
    if window.get("status") != "item":
        return ""
    lines = agenda_text.splitlines()
    return "\n".join(line.strip() for line in lines[window["start"] - 1 : window["end"]]).strip()


def grounding_source(agenda_text: str, window: Mapping[str, Any], provider_title: str) -> str:
    """What a window answer may draw facts from: the window, its section heading and the
    provider title."""
    heading = ""
    if window.get("status") == "item":
        heading = section_heading(agenda_text.splitlines(), window["start"])
    return "\n".join((window_text(agenda_text, window), heading, clean_title(provider_title)))


def chapter_block(cid: str, chapters: Sequence[Mapping[str, Any]], index: int, text: str) -> str:
    prev_t = chapters[index - 1]["title"] if index > 0 else "(none: first chapter)"
    next_t = chapters[index + 1]["title"] if index + 1 < len(chapters) else "(none: last chapter)"
    body = text or "(missing: the agenda has no line for this chapter)"
    return (
        f"Chapter id: {cid}\nProvider title: {clean_title(chapters[index]['title'])}\n"
        f"Previous chapter: {clean_title(prev_t)}\nNext chapter: {clean_title(next_t)}\n"
        f"Agenda item text:\n{body}"
    )


def build_messages(
    *,
    body: str,
    published: str,
    agenda_text: str,
    chapters: Sequence[Mapping[str, Any]],
    rows: Sequence[tuple[str, int]],
) -> list[dict]:
    """Messages for one meeting's window call: one block per chapter, no full agenda."""
    windows = chapter_windows(agenda_text, chapters)
    head = f"Meeting: {body or ''} ({(published or '')[:10]})"
    blocks = "\n\n".join(
        chapter_block(cid, chapters, index, window_text(agenda_text, windows[index]))
        for cid, index in rows
    )
    user = f"{head}\n\nCHAPTERS:\n{blocks}"
    return [{"role": "system", "content": WINDOW_PROMPT}, {"role": "user", "content": user}]


# A bundled call carries several meetings' chapters (review/62 §14.21): short meetings otherwise
# cost one Worker job, queue slot and request each. The bound is on chapters and on prompt
# characters, whichever is hit first; a meeting never splits across bundles.
BUNDLE_MAX_CHAPTERS = 30
BUNDLE_MAX_CHARS = 40_000
# What the meeting sections may add up to: the system prompt is sent once, whatever the bundle.
BUNDLE_PACK_CHARS = BUNDLE_MAX_CHARS - len(WINDOW_PROMPT)
# The separator between sections plus the count note, charged to each meeting when packing.
BUNDLE_SECTION_OVERHEAD = 400
BUNDLE_NOTE = (
    "{meetings} meetings follow, {chapters} chapters in all. Each chapter belongs to the meeting "
    "named above it, and its title must use only that chapter's own item text. Answer with "
    "exactly {chapters} entries, one per chapter id, none left out."
)


def meeting_block(
    *,
    body: str,
    published: str,
    agenda_text: str,
    chapters: Sequence[Mapping[str, Any]],
    rows: Sequence[tuple[str, int]],
) -> str:
    """One meeting's section of a prompt: its header and a block per chapter."""
    windows = chapter_windows(agenda_text, chapters)
    head = f"Meeting: {body or ''} ({(published or '')[:10]})"
    blocks = "\n\n".join(
        chapter_block(cid, chapters, index, window_text(agenda_text, windows[index]))
        for cid, index in rows
    )
    return f"{head}\n\nCHAPTERS:\n{blocks}"


def build_bundle_messages(meetings: Sequence[Mapping[str, Any]]) -> list[dict]:
    """Messages for one call that titles chapters of several meetings.

    Each meeting is a mapping with ``body``, ``published``, ``agenda_text``, ``chapters`` and
    ``rows`` (as for ``build_messages``). Chapter ids must be unique across the bundle: the answer
    is one flat list. The system prompt is the single-meeting one, unchanged.
    """
    sections = [meeting_block(**dict(m)) for m in meetings]
    note = BUNDLE_NOTE.format(
        meetings=len(sections), chapters=sum(len(m["rows"]) for m in meetings)
    )
    user = f"{note}\n\n" + "\n\n=====\n\n".join(sections)
    return [{"role": "system", "content": WINDOW_PROMPT}, {"role": "user", "content": user}]


def pack_bundles(
    sizes: Sequence[tuple[int, int]],
    *,
    max_chapters: int = BUNDLE_MAX_CHAPTERS,
    max_chars: int = BUNDLE_PACK_CHARS,
) -> list[list[int]]:
    """Greedy, order-preserving packing of meetings into bundles.

    ``sizes`` is one ``(chapter_count, prompt_chars)`` per meeting; the result lists meeting
    indices per bundle. A meeting over either bound alone is its own bundle.
    """
    bundles: list[list[int]] = []
    current: list[int] = []
    chapters = chars = 0
    for i, (n, c) in enumerate(sizes):
        if current and (chapters + n > max_chapters or chars + c > max_chars):
            bundles.append(current)
            current, chapters, chars = [], 0, 0
        current.append(i)
        chapters += n
        chars += c
    if current:
        bundles.append(current)
    return bundles


def ensure_contract(name: str = CONTRACT):
    from pydantic import BaseModel, ConfigDict, Field

    from citypods.compute.structured import register_response_model

    class Chapter(BaseModel):
        model_config = ConfigDict(extra="ignore")
        id: str
        short_title: str = Field(default="", max_length=200)
        standard_title: str = Field(default="", max_length=300)

    class Response(BaseModel):
        model_config = ConfigDict(extra="ignore")
        chapters: list[Chapter] = Field(default_factory=list, max_length=300)

    return register_response_model(name, Response)


def _grounded(term: str, source: set[str]) -> bool:
    if term in source:
        return True
    if term.isdigit() or len(term) < STEM_CHARS:
        return False
    return any(s[:STEM_CHARS] == term[:STEM_CHARS] for s in source if len(s) >= STEM_CHARS)


def _words(text: str) -> set[str]:
    """Every word of ``text``, normalised as ``_terms`` does, boilerplate words included."""
    out = set()
    # Strip trailing possessives before `_norm` drops apostrophes so short names ("Sam's" -> "sam")
    # match regardless of whether the source uses `'`, curly `’`, or plain "Sam".
    cleaned = re.sub(r"['’]s\b", "", text, flags=re.IGNORECASE)
    for w in _WORD.findall(_norm(cleaned).replace("-", " ")):
        w = re.sub(r"'s$", "", w.strip("'.-"))
        out.add(w.rstrip("s") if len(w) > 4 and not w.endswith("ss") else w)
    return out


_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9'&.-]*")

# Abbreviation <-> full word, both ways (review/62 §14.19). A title may shorten a word the agenda
# spells out ("Rd" for "Road") or spell out one the agenda shortens; either is the same fact.
_ABBREVIATIONS: dict[str, tuple[str, ...]] = {
    "st": ("street", "saint"),
    "rd": ("road",),
    "ave": ("avenue",),
    "av": ("avenue",),
    "blvd": ("boulevard",),
    "dr": ("drive", "doctor"),
    "ln": ("lane",),
    "hwy": ("highway",),
    "pkwy": ("parkway",),
    "fwy": ("freeway",),
    "expy": ("expressway",),
    "ct": ("court",),
    "pl": ("place",),
    "cir": ("circle",),
    "trl": ("trail",),
    "sq": ("square",),
    "ft": ("fort", "feet", "foot"),
    "mt": ("mount", "mountain"),
    "n": ("north",),
    "s": ("south",),
    "e": ("east",),
    "w": ("west",),
    "ne": ("northeast",),
    "nw": ("northwest",),
    "se": ("southeast",),
    "sw": ("southwest",),
    "corp": ("corporation",),
    "co": ("company", "county"),
    "inc": ("incorporated",),
    "ltd": ("limited",),
    "assn": ("association",),
    "dept": ("department",),
    "dist": ("district",),
    "div": ("division",),
    "govt": ("government",),
    "intl": ("international",),
    "natl": ("national",),
    "univ": ("university",),
    "mgmt": ("management",),
    "comm": ("commission", "committee"),
    "admin": ("administration", "administrative"),
    "no": ("number",),
    "num": ("number",),
    "ac": ("acre",),
    "sf": ("square",),
    "jan": ("january",),
    "feb": ("february",),
    "mar": ("march",),
    "apr": ("april",),
    "jun": ("june",),
    "jul": ("july",),
    "aug": ("august",),
    "sep": ("september",),
    "sept": ("september",),
    "oct": ("october",),
    "nov": ("november",),
    "dec": ("december",),
}
_EXPANSIONS: dict[str, set[str]] = {}
for _abbr, _fulls in _ABBREVIATIONS.items():
    for _full in _fulls:
        _EXPANSIONS.setdefault(_full, set()).add(_abbr)

# Words an acronym may skip or include ("Department of Transportation" -> DOT or DT).
_ACRONYM_GLUE = frozenset({"of", "and", "the", "for", "a", "an", "to", "in", "on", "at", "by"})

_NUMBER_WORDS = {
    w: n
    for n, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    w: 10 * n
    for n, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split())
    if w != "_"
}
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
    "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19, "twentieth": 20, "thirtieth": 30,
}  # fmt: skip


def _plain_words(text: str) -> list[str]:
    """``text``'s words in order, lower case, punctuation dropped ("E. Berry" -> e, berry)."""
    return re.findall(r"[a-z0-9]+", _norm(text).replace("&", " and "))


def _spelled_numbers(words: Sequence[str]) -> set[str]:
    """Digits for numbers the source writes as words ("thirty-six" -> 36, "first" -> 1)."""
    out: set[str] = set()
    skip = False
    for i, w in enumerate(words):
        if skip:  # the units word of a compound already counted ("six" in "thirty-six")
            skip = False
            continue
        if w in _TENS:
            nxt = words[i + 1] if i + 1 < len(words) else ""
            if nxt in _NUMBER_WORDS and 0 < _NUMBER_WORDS[nxt] < 10:
                out.add(str(_TENS[w] + _NUMBER_WORDS[nxt]))
                skip = True
            elif nxt in _ORDINALS and _ORDINALS[nxt] < 10:
                out.add(str(_TENS[w] + _ORDINALS[nxt]))
                skip = True
            else:
                out.add(str(_TENS[w]))
        elif w in _NUMBER_WORDS:
            out.add(str(_NUMBER_WORDS[w]))
        elif w in _ORDINALS:
            out.add(str(_ORDINALS[w]))
    return out


def _initials_match(letters: str, words: Sequence[str], start: int) -> bool:
    """Whether ``letters`` are the initials of the words from ``start``, glue words optional."""
    if not letters:
        return True
    if start >= len(words):
        return False
    word = words[start]
    if word[0] == letters[0] and _initials_match(letters[1:], words, start + 1):
        return True
    return word in _ACRONYM_GLUE and start > 0 and _initials_match(letters, words, start + 1)


def _acronym_in(letters: str, words: Sequence[str]) -> bool:
    """Whether some run of ``words`` (not starting on a glue word) has ``letters`` as initials."""
    letters = letters.lower()
    return len(letters) >= 2 and any(
        w[0] == letters[0] and w not in _ACRONYM_GLUE and _initials_match(letters, words, i)
        for i, w in enumerate(words)
    )


_PHRASE_ALIASES: dict[str, tuple[str, ...]] = {
    "txdot": ("texas department of transportation",),
}
_QUARTER_ORDINALS = {"1": "first", "2": "second", "3": "third", "4": "fourth"}


class _Source:
    """One grounding source, indexed for the abbreviation-aware checks (review/62 §14.19)."""

    def __init__(self, source: str) -> None:
        self.have = _words(source)
        self.plain = _plain_words(source)
        self.plain_set = set(self.plain)
        self.plain_text = " ".join(self.plain)
        self.digits = set(re.findall(r"\d+", source)) | _spelled_numbers(self.plain)
        # Acronyms the source itself uses, digits dropped ("FY2027" -> FY, "HHSC").
        self.acronyms = {
            re.sub(r"\d+", "", t)
            for t in re.findall(r"\b[A-Z][A-Z0-9&]{1,9}\b", source)
            if sum(c.isalpha() for c in t) >= 2
        }

    def has_alias(self, word: str) -> bool:
        """``word`` is an abbreviation of a source word, or the full form of a source one."""
        w = word.lower().rstrip(".")
        if any(full in self.plain_set for full in _ABBREVIATIONS.get(w, ())):
            return True
        if any(abbr in self.plain_set for abbr in _EXPANSIONS.get(w, ())):
            return True
        if any(phrase in self.plain_text for phrase in _PHRASE_ALIASES.get(w, ())):
            return True
        if w in _ORDINALS or w in _NUMBER_WORDS:
            n = _ORDINALS.get(w, _NUMBER_WORDS.get(w))
            return str(n) in self.digits
        return False

    def expands_acronym(self, token: str) -> bool:
        """An all-caps ``token`` ("PID") whose letters are a source phrase's initials."""
        letters = re.sub(r"[^A-Za-z]", "", token)
        return token.isupper() and 2 <= len(letters) <= 10 and _acronym_in(letters, self.plain)

    def spells_out_acronym(self, tokens: Sequence[str], i: int) -> bool:
        """``tokens[i]`` is part of a phrase whose initials are an acronym the source uses
        ("Fiscal Year" for "FY2027")."""
        words = [re.sub(r"[^a-z]", "", t.lower()) for t in tokens]
        for start in range(max(0, i - 5), i + 1):
            for end in range(i + 1, min(len(words), start + 8) + 1):
                run = [w for w in words[start:end] if w]
                if len(run) < 2 or run[0] in _ACRONYM_GLUE or run[-1] in _ACRONYM_GLUE:
                    continue
                phrase = " ".join(w for w in run if w not in _ACRONYM_GLUE)
                if any(
                    _initials_of_all(a.lower(), run) and _known_expansion(a, phrase)
                    for a in self.acronyms
                ):
                    return True
        return False


# Expansions a title may give for an acronym the source only abbreviates. Matching initials alone
# is no evidence ("Police Investigation Department" for PID), so only these standard local
# government meanings count. Glue words are dropped; plurals are matched by their stem.
_KNOWN_EXPANSIONS = {
    "ARPA": ("american rescue plan act",),
    "CDBG": ("community development block grant",),
    "CIP": ("capital improvement plan", "capital improvement program", "capital improvement"),
    "CO": ("certificate occupancy",),
    "COA": ("certificate appropriateness",),
    "EDC": ("economic development corporation",),
    "ETJ": ("extraterritorial jurisdiction",),
    "FY": ("fiscal year",),
    "HHW": ("household hazardous waste",),
    "HOA": ("homeowners association", "homeowner association"),
    "ILA": ("interlocal agreement",),
    "ISD": ("independent school district",),
    "MOU": ("memorandum understanding",),
    "MUD": ("municipal utility district",),
    "PD": ("planned development", "police department"),
    "PID": ("public improvement district",),
    "PUD": ("planned unit development",),
    "RFP": ("request proposal",),
    "RFQ": ("request qualification",),
    "ROW": ("right way",),
    "SUP": ("specific use permit", "special use permit"),
    "TIF": ("tax increment financing",),
    "TIRZ": ("tax increment reinvestment zone",),
    "ZBA": ("zoning board adjustment",),
}


def _known_expansion(acronym: str, phrase: str) -> bool:
    def stem(text: str) -> list[str]:
        return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in text.split()]

    key = re.sub(r"[^A-Z]", "", acronym.upper()).rstrip("S") or acronym.upper()
    return any(stem(phrase) == stem(x) for x in _KNOWN_EXPANSIONS.get(key, ()))


def _initials_of_all(letters: str, run: Sequence[str]) -> bool:
    """``letters`` are the initials of every non-glue word of ``run`` (glue words optional)."""
    content = [w for w in run if w not in _ACRONYM_GLUE]
    if len(content) == len(letters) and all(
        w[0] == c for w, c in zip(content, letters, strict=True)
    ):
        return True
    return len(run) == len(letters) and all(w[0] == c for w, c in zip(run, letters, strict=True))


# Words that make the capitalised word before them a place name ("Maple Street", "Oak Creek").
_PLACE_WORDS = frozenset(
    """street st road rd avenue ave boulevard blvd drive dr lane ln way court ct circle trail
    parkway pkwy highway hwy place plaza park creek lake ranch hill hills estates village crossing
    square center centre addition subdivision district""".split()
)


_CALENDAR_WORDS = frozenset(
    """january february march april may june july august september october november december
    monday tuesday wednesday thursday friday saturday sunday""".split()
)
_FIRST_GAP = re.compile(r"^\W*[\w'.&]+(\s+)[\w'&]")


def _opens_a_name(title: str, tokens: Sequence[str]) -> bool:
    """The title's first word starts a name: a place word or another capitalised word follows it
    directly ("Maple Street", "Willow Creek"; not "Minutes: June 17" or "Budget, FY2027")."""
    if len(tokens) < 2 or not _FIRST_GAP.match(title):
        return False
    nxt = tokens[1].strip("'.-&")
    if not nxt or nxt.lower() in _CALENDAR_WORDS:
        return False
    return nxt.lower() in _PLACE_WORDS or (nxt[0].isupper() and not nxt.isupper())


def is_title_case(title: str) -> bool:
    """Most content words are capitalised ("Waiver of Funding Application Policy"), so a capital
    letter says nothing about whether a word is a name."""
    words = [w for w in _TOKEN.findall(title.replace("-", " ")) if w.isalpha()]
    content = [w for w in words if w.lower() not in _FUNCTION_WORDS and not w.isupper()]
    return len(content) >= 3 and sum(w[0].isupper() for w in content) >= 0.75 * len(content)


def _in_place_name(tokens: Sequence[str], i: int) -> bool:
    """``tokens[i]`` is part of a run of capitalised words ending in a place word ("Crown Valley
    Boulevard", "Maple Street"), the place word itself included."""
    word = tokens[i].strip("'.-&")
    if i > 0 and word.lower() in _PLACE_WORDS:
        prev = tokens[i - 1].strip("'.-&")
        if prev and prev[0].isupper():
            return True
    for j in range(i, min(len(tokens), i + 4)):
        word = tokens[j].strip("'.-&")
        if not word:
            return False
        if j > i and word.lower() in _PLACE_WORDS:
            return True
        if not word[0].isupper():
            return False
    return False


def _year_span_end_grounded(
    title: str,
    token: str,
    token_span: tuple[int, int],
    digits: set[str],
) -> bool:
    """True when a two-digit range end ("25" in "2024-25") expands to a source 4-digit year."""
    if len(token) != 2 or not token.isdigit():
        return False
    tok_start, tok_end = token_span
    pattern = rf"(?<!\d)((?:19|20)\d{{2}})\s*[-/]\s*({re.escape(token)})(?!\d)"
    for match in re.finditer(pattern, title):
        m_start, m_end = match.span(2)
        if not (tok_start <= m_start and m_end <= tok_end):
            continue
        start_year = int(match.group(1))
        century = start_year // 100
        if int(token) < start_year % 100:
            century += 1
        if str(start_year) in digits and str(century * 100 + int(token)) in digits:
            return True
    return False


def _quarter_grounded(token: str, src: _Source) -> bool:
    """True when "Q1".."Q4" matches both quarter terminology and its quarter number in source."""
    match = re.fullmatch(r"Q([1-4])", token)
    if not match:
        return False
    q = match.group(1)
    has_quarter = "quarter" in src.plain_set or "quarterly" in src.plain_set
    return has_quarter and (q in src.digits or _QUARTER_ORDINALS[q] in src.plain_set)


def ungrounded_terms(title: str, source: str, *, title_case_lenient: bool = False) -> list[str]:
    """Facts in ``title`` that ``source`` does not support: numbers, and capitalised words (in a
    sentence-case title, names of people, places and projects). The first word is held to the
    source only when it opens a name ("Maple Street resurfacing"); a lone capitalised first word
    ("Rezoning ...") reads as sentence case. ``title_case_lenient`` is the shadow rule measured
    by :func:`grounding_shadow`, not applied to served titles.

    Plain descriptive words ("rezoning", "tribute") are the model's own wording and pass: the
    window fixes the item, so the remaining risk is an invented name or number.
    """
    src = _Source(source)
    have, digits = src.have, src.digits
    lenient = title_case_lenient and is_title_case(title)
    out = []
    token_matches = list(_TOKEN.finditer(title.replace("-", " ")))
    tokens = [m.group(0) for m in token_matches]
    for i, raw_match in enumerate(token_matches):
        raw = raw_match.group(0)
        token = re.sub(r"'s$", "", raw.strip("'.-&"))
        if not token or token.rstrip("s") in COMMON_ACRONYMS:
            continue
        numeric = any(c.isdigit() for c in token)
        if numeric:
            if _words(token) <= have:
                continue  # verbatim: "5th", "COA10-02"
            if _year_span_end_grounded(title, token, raw_match.span(), digits) or _quarter_grounded(
                token, src
            ):
                continue
            # "FY2026" or "2,246": every run of digits must be in the source.
            letters = re.sub(r"[\d,.]", "", token)
            if letters.lower() in {"st", "nd", "rd", "th"}:
                letters = ""
            if all(d in digits for d in re.findall(r"\d+", token)) and (
                not letters or letters in COMMON_ACRONYMS or _words(letters) <= have
            ):
                continue
            out.append(token)
            continue
        name_like = (
            token[0].isupper() and not token.isupper() and (i > 0 or _opens_a_name(title, tokens))
        )
        if name_like and lenient and not _in_place_name(tokens, i):
            # Shadow rule (review/62 §14.20): in a Title Case title a lone capitalised word is
            # read as a descriptive word; numbers, acronyms and street names are still checked.
            name_like = False
        acronym = token.isupper() and len(token) > 1 and token.isalpha()
        if not (numeric or name_like or acronym):
            continue
        if _words(token) <= have or all(_grounded(t, have) for t in _words(token)):
            continue
        if src.has_alias(token) or src.expands_acronym(token) or src.spells_out_acronym(tokens, i):
            continue
        out.append(token)
    return sorted(set(out))


# Function words an answer may add to a provider title it rewords.
_FUNCTION_WORDS = _ACRONYM_GLUE | {"with", "from", "or", "as", "into", "per", "vs", "via"}


def absent_ungrounded(title: str, source: str) -> list[str]:
    """Words of ``title`` that ``source`` (the provider title alone) lacks: with no agenda text,
    every word but a function word must come from it, generic ones included ("Public hearing"
    for "Addendum Item 16" is an invented subject)."""
    src = _Source(source)
    return sorted(
        t
        for t in _words(title)
        if t not in _FUNCTION_WORDS and not _grounded(t, src.have) and not src.has_alias(t)
    )


def section_heading(lines: Sequence[str], anchor: int, reach: int = 15) -> str:
    """The nearest unmarked heading line above the anchor ("CERTIFICATE OF APPROPRIATENESS")."""
    for i in range(anchor - 1, max(0, anchor - 1 - reach), -1):
        line = lines[i - 1].replace("\xa0", " ").strip()
        if line and not _LEADING_MARKER.match(line) and _caps_heading(line):
            return line
    return ""


def window_failures(
    cand: Mapping[str, Any] | None, window_text: str, provider_title: str
) -> list[str]:
    """Why this tier rejects one chapter's answer (empty: accepted). ``window_text`` is what the
    answer may draw on (``grounding_source`` adds the section heading).

    With no agenda text the provider title is the only source, so every distinctive word must
    come from it; with a window, only names and numbers are held to the source.
    """
    if cand is None:
        return ["missing"]
    short = (cand.get("short_title") or "").strip()
    standard = (cand.get("standard_title") or "").strip()
    failures = []
    if not short:
        failures.append("empty_title")
    if len(short) > SHORT_HARD:
        failures.append("short_overlong")
    if any(_CLIPPED_END.search(t) or t.count("(") != t.count(")") for t in (short, standard) if t):
        failures.append("clipped")
    source = f"{window_text}\n{clean_title(provider_title)}"
    folded = source.casefold()
    if any(w.casefold() not in folded for t in (short, standard) for w in _OUTCOME.findall(t)):
        failures.append("invented_outcome")
    absent = not window_text.replace(clean_title(provider_title), "").strip()
    check = absent_ungrounded if absent else ungrounded_terms
    if check(short, source) or check(standard, source):
        failures.append("ungrounded")
    return failures


SHADOW_EXCERPT_CHARS = 300


def grounding_shadow(
    cand: Mapping[str, Any], window_text: str, provider_title: str
) -> dict[str, Any] | None:
    """For an answer rejected only as ``ungrounded`` against an agenda window, what the shadow
    Title Case rule (review/62 §14.20) would decide, with what is needed to review it by hand.

    Recorded with the rejection; served titles never use it. None when it does not apply (other
    failures too, or no agenda window).
    """
    if window_failures(cand, window_text, provider_title) != ["ungrounded"]:
        return None
    if not window_text.replace(clean_title(provider_title), "").strip():
        return None  # no agenda text: the provider-title check, which the rule does not change
    source = f"{window_text}\n{clean_title(provider_title)}"
    short = (cand.get("short_title") or "").strip()
    standard = (cand.get("standard_title") or "").strip()
    terms = sorted({*ungrounded_terms(short, source), *ungrounded_terms(standard, source)})
    still = sorted(
        {
            *ungrounded_terms(short, source, title_case_lenient=True),
            *ungrounded_terms(standard, source, title_case_lenient=True),
        }
    )
    return {
        "provider_title": clean_title(provider_title),
        "short": short,
        "standard": standard,
        "terms": terms,
        "title_case_accepts": not still,
        "still_ungrounded": still,
        "source_excerpt": " ".join(window_text.split())[:SHADOW_EXCERPT_CHARS],
    }


def served_titles(cand: Mapping[str, Any]) -> dict[str, str]:
    """The titles this tier serves: the standard title falls back to the short one when it is
    empty or over the web page's limit (the short title has passed every check)."""
    short = cand["short_title"].strip()
    standard = (cand.get("standard_title") or "").strip()
    if not standard or len(standard) > STANDARD_FLAG:
        standard = short
    return {"short_title": short, "standard_title": standard}


def parse_window_answers(content: str) -> dict[str, dict]:
    """``{id: answer}`` from a window reply; raises when it is not the contract's JSON."""
    from citypods.compute.structured import parse_structured_json

    model = ensure_contract()
    parsed = model.model_validate(parse_structured_json(content, context="chapter window titles"))
    return {c.id: c.model_dump() for c in parsed.chapters}


__all__ = [
    "CONTRACT",
    "SHORT_HARD",
    "WINDOW_PROMPT",
    "WINDOW_PROMPT_VERSION",
    "build_messages",
    "chapter_windows",
    "ensure_contract",
    "item_window",
    "parse_window_answers",
    "served_titles",
    "ungrounded_terms",
    "window_failures",
    "window_text",
]
