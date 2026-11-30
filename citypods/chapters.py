"""Canonical chapter accessors."""

from __future__ import annotations

import math

from citypods.models import Episode
from citypods.timeline import is_identity_timeline, remap


def episode_served_chapters(ep: Episode, *, with_source_index: bool = False) -> list[dict]:
    """Served-time chapter view for an episode.

    When ``source_chapters`` is present, it is the canonical raw input and the served-time chapter
    list is derived from it plus the current timeline. Synthetic served-only chapter producers leave
    ``source_chapters`` empty and fall back to the stored ``ep.chapters`` list.

    Provider chapter starts that fall in a removed source span are snapped to the next kept served
    boundary. The served list's position therefore no longer necessarily lines up with its source
    position. Passing ``with_source_index=True`` stamps each surviving chapter with its true source
    position under ``source_index``, for callers (``chapter_id()``) that must look up the untouched
    source chapter rather than assume position == position. Off by default so unrelated consumers
    keep their existing dict shape.
    """
    if not ep.source_chapters:
        return [dict(ch) for ch in ep.chapters]

    # Identity test only — hashing the EDL here would serialize the whole segment list for every
    # episode (the render path calls this per record; see timeline.is_identity_timeline).
    if ep.timeline is None or is_identity_timeline(ep.timeline, ep.sources):
        return [dict(ch) for ch in ep.source_chapters]

    source_ids = {
        seg.source_id
        for seg in ep.timeline.segments
        if seg.kind == "source" and seg.source_id is not None
    }
    if len(source_ids) != 1:
        return [dict(ch) for ch in ep.chapters]

    items = (
        [dict(ch, source_index=i) for i, ch in enumerate(ep.source_chapters)]
        if with_source_index
        else [dict(ch) for ch in ep.source_chapters]
    )
    return remap(
        ep.timeline,
        items,
        source_id=next(iter(source_ids)),
        snap_cut_starts=True,
    )


def episode_public_chapters(
    ep: Episode,
    *,
    include_generated: bool = False,
    with_source_index: bool = False,
    include_reference_overlays: bool = False,
) -> list[dict]:
    """Return the publication view without replacing canonical provider chapters.

    Generated chapters are an additive fallback for episodes that have no provider markers.  This
    keeps the canonical provider block authoritative while allowing a reversible served-time
    overlay for otherwise unchaptered episodes.  Generated starts are already in served time and
    therefore are not passed through the provider timeline remapper.
    """
    canonical = episode_served_chapters(
        ep, with_source_index=with_source_index or include_reference_overlays
    )
    if canonical and include_reference_overlays:
        from citypods.provider_chapter_titles import current_state, served_title
        from citypods.tags import chapter_id

        titles_state = current_state(ep)
        for index, chapter in enumerate(canonical):
            cid = chapter_id(ep, chapter, index)
            # review/62: a validated agenda-grounded title wins over the deterministic #1855
            # reference overlay; either way the provider title stays in `_provider_title`.
            overlay = served_title(titles_state, cid) or (ep.reference_chapter_overlays.get(cid))
            if isinstance(overlay, str) and overlay:
                chapter["_provider_title"] = chapter.get("title")
                chapter["title"] = overlay
            if not with_source_index:
                chapter.pop("source_index", None)
    if canonical or not include_generated:
        return canonical
    generated: list[dict] = []
    for index, chapter in enumerate(ep.generated_chapters or []):
        if not isinstance(chapter, dict):
            continue
        raw_start = chapter.get("start")
        # Python booleans subclass int (isinstance(True, int) is True). Reject booleans explicitly.
        if isinstance(raw_start, bool) or raw_start is None:
            continue
        try:
            start = float(raw_start)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start) or start < 0.0:
            continue
        item = dict(chapter)
        item["start"] = start
        if with_source_index:
            item.setdefault("generated_index", index)
        generated.append(item)
    return sorted(generated, key=lambda ch: ch["start"])
