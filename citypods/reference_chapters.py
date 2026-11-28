"""Conservative, offline reference-only provider chapter title candidates."""

from __future__ import annotations

import html
import re

from citypods.chapter_titles import _outline_marker_at, _outline_reference_in_source

# Separators and reference characters do not overlap, keeping matching linear.
_REFERENCE = r"(?:[a-z]{1,2}[-–]?\d+[a-z0-9.\-–]*|\d+[a-z0-9.\-–]*|[ivxlcdm]{1,6}|[a-z])"
_REFERENCE_CHAPTER_RE = re.compile(
    rf"^\s*items?\s*#?\s*(?P<refs>{_REFERENCE}"
    rf"(?:(?:\s*[,&]\s*|\s+(?:and|to|-|–)\s+){_REFERENCE})*)"
    r"\s*(?:\(part \d+ of \d+\))?\s*$",
    re.IGNORECASE,
)


def reference_match(title: str) -> re.Match[str] | None:
    """Match the entire HTML-unescaped title, never its descriptive prefix."""
    return _REFERENCE_CHAPTER_RE.fullmatch(html.unescape(title.replace("\\u0026", "&")))


def resolve_reference_title(title: str, agenda_text: str) -> str | None:
    """Return a readable candidate only when every reference identifies one readable line.

    A range or multipart chapter is left unresolved: it cannot safely be represented by one line.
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
        text = re.sub(r"^\s*\(?[^\s.):]+\s*[.):]\s*", "", candidates[0]).strip()
        if not text or len(text) > 120 or text.isupper():
            return None
        resolved.append(text)
    return f"{html.unescape(title).strip()} · {'; '.join(resolved)}"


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
