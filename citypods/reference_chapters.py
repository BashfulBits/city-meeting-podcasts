"""Conservative, offline reference-only provider chapter title candidates."""

from __future__ import annotations

import html
import re

from citypods.chapter_titles import (
    _outline_marker,
    _outline_marker_at,
    _outline_reference_in_source,
)

# Separators and reference characters do not overlap, keeping matching linear.
_REFERENCE = r"(?:[a-z]{1,2}[-–]?\d+[a-z0-9.\-–]*|\d+[a-z0-9.\-–]*|[ivxlcdm]{1,6}|[a-z])"
_REFERENCE_CHAPTER_RE = re.compile(
    rf"^\s*items?\s*#?\s*(?P<refs>{_REFERENCE}"
    rf"(?:(?:\s*[,&]\s*|\s+(?:and|to|-|–)\s+){_REFERENCE})*)"
    r"\s*(?:\(part \d+ of \d+\))?\s*$",
    re.IGNORECASE,
)


# A display title longer than this is shortened at a clause or word boundary, never mid-word.
_MAX_TITLE = 140
_MIN_CLAUSE = 20
_MAX_CONTINUATION_LINES = 8
_CLAUSE_BREAK = re.compile(r"\s+[-–—]\s+|;\s+|:\s+(?=\S)")


def _entry_text(lines: list[str], index: int) -> str:
    """The agenda entry at `lines[index]`, including its wrapped continuation lines.

    PDF agendas wrap long entries over several physical lines; the entry ends at the next outline
    marker, a blank line (page breaks leave one), or an all-caps section heading.
    """
    parts = [re.sub(r"^\s*\(?[^\s.):]+\s*[.):]\s*", "", lines[index])]
    for line in lines[index + 1 : index + 1 + _MAX_CONTINUATION_LINES]:
        if not line.strip() or _outline_marker(line) is not None or line.strip().isupper():
            break
        parts.append(line)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def _display_title(text: str, budget: int = _MAX_TITLE) -> str:
    """A complete-reading title: the whole entry if it fits, else its first clause, else a word cut.

    Only the last resort adds an ellipsis, so a title never silently stops mid-phrase.
    """
    if len(text) <= budget:
        return text
    clause = _CLAUSE_BREAK.search(text)
    if clause and _MIN_CLAUSE <= clause.start() <= budget:
        return text[: clause.start()].rstrip(" ,;:")
    cut = text[:budget].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    return f"{cut}…"


def reference_match(title: str) -> re.Match[str] | None:
    """Match the entire HTML-unescaped title, never its descriptive prefix."""
    return _REFERENCE_CHAPTER_RE.fullmatch(html.unescape(title.replace("\\u0026", "&")))


def resolve_reference_title(title: str, agenda_text: str) -> str | None:
    """Return a readable candidate only when every reference identifies one readable line.

    A range is left unresolved: it cannot safely be represented by one line.
    Unique structural matches are candidates, not independently verified correct matches.
    """
    match = reference_match(title)
    if not match:
        return None
    refs = match["refs"]
    if re.search(r"[-–]|\bto\b", refs, re.I):
        return None
    references = re.split(r"\s*(?:,|&|\band\b)\s*", refs, flags=re.I)
    lines = agenda_text.splitlines()
    resolved = []
    for ref in references:
        compact = re.fullmatch(r"(\d{1,3})([a-z])", ref, re.I)
        outline = f"{compact[1]}.{compact[2]}" if compact else ref
        marker = compact[2] if compact else ref
        candidates = []
        for i, line in enumerate(lines):
            if not _outline_marker_at(line, marker):
                continue
            # Compound alphanumeric identifiers such as R1 are direct markers, not outlines.
            direct = bool(re.fullmatch(r"[a-z]+\d+", ref, re.I))
            if not direct and not _outline_reference_in_source(
                outline, lines, line_start=i + 1, line_end=i + 1
            ):
                continue
            candidates.append(line)
        if len(candidates) != 1:
            return None
        # A numbered header above an explicit agenda heading is not an agenda item.
        candidate_index = lines.index(candidates[0])
        if any(re.fullmatch(r"\s*agenda\s*", line, re.I) for line in lines[candidate_index + 1 :]):
            return None
        first_line = re.sub(r"^\s*\(?[^\s.):]+\s*[.):]\s*", "", candidates[0]).strip()
        if not first_line or len(first_line) > 120 or first_line.isupper():
            return None
        text = _entry_text(lines, candidate_index)
        resolved.append(_display_title(text, max(40, _MAX_TITLE // len(references))))
    return f"{html.unescape(title.replace(chr(92) + 'u0026', '&')).strip()} · {'; '.join(resolved)}"


def build_reference_overlays(ep, agenda_text: str) -> dict[str, str]:
    """Build a separately stored candidate map keyed by untouched provider chapter identity."""
    from citypods.chapters import episode_served_chapters
    from citypods.tags import chapter_id

    overlays = {}
    for index, chapter in enumerate(episode_served_chapters(ep, with_source_index=True)):
        candidate = resolve_reference_title(str(chapter.get("title") or ""), agenda_text)
        if candidate:
            overlays[chapter_id(ep, chapter, index)] = candidate
    return overlays
