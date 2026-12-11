"""Per-meeting vocabulary for fresh ASR (faster-whisper ``hotwords``).

With ``condition_on_previous_text=False`` faster-whisper drops ``initial_prompt`` after the first
30 s window, so names and terms have to travel as ``hotwords``, which are re-sent with every window.
The string is the roster from the latest earlier minutes of the same body, then capitalized names
and terms from this meeting's agenda, within a token budget. It has no city, body or title header:
the title usually repeats the body, and that header raised errors (4.75% against 3.97%, review/67).

These inputs are deliberately **not** part of ``asr_spec_hash``: agendas and minutes often arrive
after a meeting was transcribed, and hashing them would mark finished transcripts stale and re-run
them forever. ``ASR_PIPELINE_VERSION`` covers changes to how the vocabulary is built.
"""

from __future__ import annotations

import gzip
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

#: faster-whisper truncates hotwords at 223 tokens; stay below so no term is ever cut mid-word.
MAX_HOTWORD_TOKENS = 200

# Webster's Second International (public domain), used only to tell names from ordinary words.
_WORDS_PATH = Path(__file__).parent / "assets" / "words_web2.txt.gz"

_COMMON = frozenset(
    """the a an and or of to in on for with at by from this that these those item items page agenda
    meeting minutes discussion action approve approval consider possible public regular special city
    council board commission committee staff report presentation update briefing call order adjourn
    adjournment citizen citizens communications general consent executive session texas section
    chapter code no yes any all be is are will may should if not new request requests district
    department office program services service plan planning development management budget fiscal
    year fund funds funding contract agreement amendment ordinance resolution hearing review
    recommendation recommendations discuss discussion and/or including related other future
    january february march april may june july august september october november december monday
    tuesday wednesday thursday friday saturday sunday room street suite floor building center
    avenue road drive boulevard lane hall chair vice member members mayor pro tem""".split()
)
_NOISE = frozenset({"docusign", "envelope", "pm", "am", "llc", "ii"})
_PHRASE_RE = re.compile(r"\b[A-Z][\w'\-]*(?:[ \t]+[A-Z][\w'\-]*)*")


@dataclass(frozen=True)
class AsrVocabulary:
    """The text a meeting's hotwords are built from. Picklable, so it crosses process backends."""

    roster: tuple[str, ...] = ()
    agenda_text: str = ""


@lru_cache(maxsize=1)
def _dictionary() -> tuple[frozenset[str], frozenset[str]]:
    """``(ordinary lowercase words, capitalized proper nouns)``."""
    with gzip.open(_WORDS_PATH, "rt", encoding="utf-8") as handle:
        words = [line.strip() for line in handle]
    return (
        frozenset(w for w in words if w[:1].islower()),
        frozenset(w for w in words if w[:1].isupper()),
    )


def agenda_terms(agenda: str) -> list[str]:
    """Capitalized phrases from *agenda* that look like names, places, organizations or acronyms,
    most frequent first. A word counts when it is neither an ordinary dictionary word nor used in
    lowercase elsewhere in the same document, or when it is a known proper noun."""
    common, proper = _dictionary()
    lower_words = set(re.findall(r"\b[a-z][a-z'\-]+\b", agenda))

    def name_like(token: str) -> bool:
        if token in proper:
            return True
        low = token.lower()
        if token.isupper() and len(token) <= 5:
            return low not in common
        forms = {low, low[:-1], low[:-2], low[:-3], low[:-2] + "e", low[:-3] + "e", low[:-3] + "y"}
        return not (forms & common) and low not in lower_words

    counts: dict[str, int] = {}
    for match in _PHRASE_RE.finditer(agenda):
        tokens = [t.strip("'-") for t in match.group(0).split()]
        tokens = [
            t
            for t in tokens
            if len(t) > 1
            and t.lower() not in _COMMON
            and t.lower() not in _NOISE
            and not any(ch.isdigit() for ch in t)
            and t.isascii()
        ]
        flags = [name_like(t) for t in tokens]
        if not any(flags):
            continue
        # Trim ordinary words off both ends, keeping the name-like span.
        tokens = tokens[flags.index(True) : len(flags) - flags[::-1].index(True)]
        if len(tokens) > 4:
            continue
        phrase = " ".join(t.title() if t.isupper() and len(t) > 5 else t for t in tokens)
        counts[phrase] = counts.get(phrase, 0) + 1
    return sorted(counts, key=lambda phrase: (-counts[phrase], phrase))


def build_hotwords(vocabulary: AsrVocabulary, count_tokens: Callable[[str], int]) -> str:
    """Hotword string for one meeting, at most :data:`MAX_HOTWORD_TOKENS` tokens."""
    text = ""
    names = list(dict.fromkeys(vocabulary.roster))
    if names:
        text += " " + ", ".join(names) + "."
    extra: list[str] = []
    seen = {name.lower() for name in names}
    for term in agenda_terms(vocabulary.agenda_text) if vocabulary.agenda_text else []:
        if term.lower() in seen or term.lower() in text.lower():
            continue
        if count_tokens(" " + text + " " + ", ".join([*extra, term]) + ".") > MAX_HOTWORD_TOKENS:
            break
        extra.append(term)
        seen.add(term.lower())
    if extra:
        text += " " + ", ".join(extra) + "."
    # An oversized roster alone: drop trailing words rather than let it be cut blind.
    while text and count_tokens(" " + text) > MAX_HOTWORD_TOKENS:
        text = text.rsplit(" ", 1)[0] if " " in text else ""
    return text.strip()


def roster_rows(records: Iterable[Mapping]) -> list[tuple[str, str, tuple[str, ...]]]:
    """``(body, published, member names)`` for every record that has a minutes roster."""
    rows = []
    for record in records:
        members = (record.get("minutes_roster") or {}).get("members") or []
        names = tuple(m["name"] for m in members if isinstance(m, Mapping) and m.get("name"))
        if names:
            rows.append((record.get("body") or "", record.get("published") or "", names))
    return rows


def prior_roster(
    rows: Iterable[tuple[str, str, tuple[str, ...]]], body: str | None, published: str
) -> tuple[str, ...]:
    """Member names from the latest minutes of *body* published before *published*. Only earlier
    meetings count: this meeting's own minutes do not exist yet when it is first transcribed."""
    earlier = [r for r in rows if r[0] == (body or "") and r[1] and r[1] < published]
    return max(earlier, key=lambda r: r[1])[2] if earlier else ()
