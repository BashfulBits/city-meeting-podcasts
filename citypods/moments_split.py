"""Chapter-boundary split, code merge, and merge calls for oversize moments packets.

Implements review/68 (``moments-window-v1``). Pure functions here only: no I/O, no provider
call. The producer in ``MomentsStage`` owns all I/O and submits the parts and the two merge
calls; unsplit packets never touch this module.

Design points (review/68 sections 3-7):

- Windows are packs of whole chapters by estimated size; a chapter alone above capacity is
  cut at whole segment boundaries. Neighbouring windows share an overlap in seconds.
- Summary points concatenate per chapter (the part whose window fully contains the chapter
  wins a duplicate; else higher confidence). Decisions concatenate and dedupe by
  (chapter, match start, match end), never by chapter alone: two distinct decisions in one
  chapter both survive (see :func:`merge_decisions` for why the design's literal key is
  wrong for the shipped ``normalize_decision_candidate`` rows). Pull quotes normalize exactly
  as the unsplit path does, then dedupe by normalized text + matched transcript region,
  keeping the highest quality score.
- The two judge fields are model calls, never code fallbacks: one call writes the final
  ``episode_summary``; one call ranks all deduplicated quote candidates (ids validated,
  invalid ranking raises). Scores from different part calls are never compared across parts.
- Recipes: split parts gain a ``split`` key; the merged result and each merge call get their
  own recipe. ``MOMENTS_PIPELINE_VERSION`` is bumped to "3" with the stored episode summary
  (GH#3272), so unsplit hashes change once and episodes re-extract gradually.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from citypods.compute.structured import (
    parse_structured_json,
    register_response_model,
    response_model,
)
from citypods.compute.token_count import count_text
from citypods.moments import (
    MOMENTS_DECISIONS_MAX,
    MOMENTS_OUTPUT_TOKEN_BUDGET,
    MOMENTS_PROMPT_VERSION,
    MOMENTS_SYSTEM_PROMPT,
    _moment_model_counted_cap,
    _norm,
    moment_main_models,
    transcript_region,
)

MOMENTS_SPLIT_VERSION = "moments-split-v1"
MOMENTS_SPLIT_SCHEME = MOMENTS_SPLIT_VERSION
MOMENTS_SPLIT_ENV = "CITYPODS_MOMENTS_SPLIT"
# Default overlap, seconds shared by neighbouring windows. A recipe parameter (section 3):
# the section 8 sweep tunes it; 60 s is the middle of the maintainer's 30-60 s first test.
DEFAULT_OVERLAP_S = 60.0
# Cut points inside one chapter snap to the longest inter-segment gap near the target cut
# (review/65 section 3 snap rule).
SPLIT_GAP_SNAP_S = 120.0
# Room kept for the per-part prompt note when sizing windows.
PART_PROMPT_RESERVE_TOKENS = 400
# Section 9 safety net: a part refused as unadmissible is halved at a segment boundary.
RE_SPLIT_MAX_DEPTH = 3
RE_SPLIT_MIN_SEGMENTS = 2
_MAX_PARTS = 64

SUMMARY_MERGE_CONTRACT = "moment-summary-merge"
RANKING_CONTRACT = "moment-quote-ranking"
SUMMARY_MERGE_PROMPT_VERSION = "v3"
RANKING_PROMPT_VERSION = "v1"
# Small fixed reservations for the two merge calls. The merge outputs are tiny by
# construction (one summary of at most 3,000 chars; one ranked id list of at most 64 ids),
# unlike the extraction call whose reservation reasoning lives with the output budget.
SUMMARY_MERGE_OUTPUT_BUDGET = 4_096
# One bounded retry for the summary merge when the answer fails validation (usually the
# 3,000-character limit, or a reply that is not JSON). Observed live 2026-12-15: 5 of 16 dev
# meetings failed the merge once; 2026-12-17: 8 of 12 on BeatAPI DeepSeek V4.1 (review/68).
SUMMARY_MERGE_RETRY_LIMIT = 1
# Mirrors the unsplit ``episode_summary`` limit (moments.py). A long meeting may legitimately run
# long, so a reply up to 3,000 characters is accepted and stored as written (GH#3272).
SUMMARY_MERGE_MAX_CHARS = 3_000
# What the model is shown (schema and prompt); a reply up to the max above is accepted.
SUMMARY_MERGE_ASK_CHARS = 1_200
SUMMARY_MERGE_RETRY_CHARS = 1_200
RANKING_MERGE_OUTPUT_BUDGET = 4_096


def moments_split_enabled() -> bool:
    """Default OFF. ``CITYPODS_MOMENTS_SPLIT=1`` opts in; anything else is off."""
    return os.environ.get(MOMENTS_SPLIT_ENV, "").strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }


def _tier_usable_limit(tier: Any, output_budget: int) -> int | None:
    """A tier's usable input limit, or ``None`` when it cannot take the output budget."""
    output_limit = getattr(tier, "output_limit", None)
    if isinstance(output_limit, (int, float)) and output_budget > output_limit:
        return None
    limit = getattr(tier, "limit", None)
    if not isinstance(limit, (int, float)) or limit <= 0:
        return None
    value = int(limit)
    if not bool(getattr(tier, "counted", False)):
        raw_cap = getattr(tier, "raw_cap", None)
        if isinstance(raw_cap, (int, float)) and raw_cap > 0:
            value = min(value, int(raw_cap))
    return value if value > 0 else None


def part_budget_tokens(
    main_models: Sequence[str] | None = None,
    *,
    output_budget: int = MOMENTS_OUTPUT_TOKEN_BUDGET,
    reserve_tokens: int = PART_PROMPT_RESERVE_TOKENS,
    tiers: Sequence[Any] = (),
) -> int | None:
    """Split-part target: the smaller usable primary ceiling, minus the prompt-note reserve.

    Live tiers come from :func:`citypods.moments.moments_pack_preflight` and are already on the
    Worker's active admission basis. For each primary model, its usable ceiling is its largest
    usable route; the split part targets the smallest such primary ceiling so every part fits
    either primary route. Routes whose output limit is below ``output_budget`` are ignored.
    Without live tiers, static counted caps are the fallback. ``None`` when no primary route
    can take the output budget.
    """
    models = tuple(main_models) if main_models is not None else moment_main_models()
    if tiers:
        per_model: dict[str, int] = {}
        model_set = set(models)
        for tier in tiers:
            tier_model = str(getattr(tier, "model", "") or "")
            if not tier_model or tier_model not in model_set:
                continue
            limit = _tier_usable_limit(tier, output_budget)
            if limit is None:
                continue
            per_model[tier_model] = max(per_model.get(tier_model, 0), limit)
        if not per_model:
            return None
        target = min(per_model.values())
    else:
        caps: list[int] = []
        for model in models:
            cap = _moment_model_counted_cap(model, output_budget)
            if cap is not None:
                caps.append(cap)
        if not caps:
            return None
        target = min(caps)
    budget = target - reserve_tokens
    return budget if budget > 0 else None


@dataclass(frozen=True)
class MomentWindow:
    """One split part: owned chapters, seen segments, and the cut times.

    ``first``/``last`` are the chapters this part owns (for a sub-chapter segment
    window, the chapters its segment range overlaps). ``seg_first``/``seg_last``
    include overlap segments shared with a neighbour; the owned segment range
    is the part's own slice.
    """

    part: int  # 1-based
    parts: int
    first: int  # first owned chapter index
    last: int  # owned chapter index past the end
    seg_first: int
    seg_last: int
    start: float  # first owned segment's start
    end: float  # last owned segment's end
    cut_before: float | None  # time of the cut with the previous part
    cut_after: float | None  # time of the cut with the next part
    overlap_s: float
    depth: int = 0  # section 9 re-split depth


def _segment_spans(segments: Sequence[Mapping[str, Any]]) -> list[tuple[float, float]]:
    spans: list[tuple[float, float]] = []
    for row in segments:
        start = row.get("start")
        end = row.get("end", start)
        start_f = float(start) if isinstance(start, int | float) else 0.0
        end_f = float(end) if isinstance(end, int | float) else start_f
        spans.append((start_f, max(end_f, start_f)))
    return spans


def _segment_cost(row: Mapping[str, Any]) -> int:
    return max(1, len(str(row.get("text") or "")) // 4 + 1)


def _segment_cost_counted(row: Mapping[str, Any], model: str) -> int:
    """Tokenizer count for one segment (review/69 section 7); chars/4 only when uncountable."""
    counted = count_text(model, str(row.get("text") or ""))
    if counted is None:
        return _segment_cost(row)
    return max(1, counted)


def _chapter_bounds(
    chapters: Sequence[Mapping[str, Any]], spans: Sequence[tuple[float, float]]
) -> list[tuple[int, int]]:
    """Segment index range ``[first, last)`` per chapter, by start time.

    A chapter's range starts at the first segment whose start is at or after the chapter
    start (segments before the first chapter belong to chapter 0) and runs to the next
    chapter's first segment.
    """
    if not spans:
        return [(0, 0)] * len(chapters)
    firsts: list[int] = []
    any_started = False
    for row in chapters:
        start = row.get("start")
        if isinstance(start, int | float):
            any_started = True
            firsts.append(
                next(
                    (i for i, (seg_start, _end) in enumerate(spans) if seg_start >= float(start)),
                    len(spans),
                )
            )
        else:
            firsts.append(len(spans))
    if any_started and firsts:
        firsts[0] = 0
    bounds: list[tuple[int, int]] = []
    for index, first in enumerate(firsts):
        last = firsts[index + 1] if index + 1 < len(firsts) else len(spans)
        bounds.append((first, max(last, first)))
    return bounds


def chapter_segment_bounds(
    chapters: Sequence[Mapping[str, Any]], segments: Sequence[Mapping[str, Any]]
) -> list[tuple[int, int]]:
    """Segment index range per chapter (see :func:`_chapter_bounds`)."""
    return _chapter_bounds(chapters, _segment_spans(segments))


def _snap_segment_cut(spans: Sequence[tuple[float, float]], ideal: int, snap_s: float) -> int:
    """Move a segment cut to the longest nearby inter-segment silence gap."""
    if not spans or ideal <= 0 or ideal >= len(spans):
        return ideal
    ideal_time = spans[ideal][0]
    best = ideal
    best_key: tuple[float, float] | None = None
    for boundary in range(1, len(spans)):
        when = spans[boundary][0]
        if abs(when - ideal_time) > snap_s:
            continue
        gap = spans[boundary][0] - spans[boundary - 1][1]
        key = (gap, -abs(when - ideal_time))
        if best_key is None or key > best_key:
            best, best_key = boundary, key
    return best


def _overlap_seg_range(
    spans: Sequence[tuple[float, float]],
    seg_first: int,
    seg_last: int,
    *,
    before_s: float,
    after_s: float,
) -> tuple[int, int]:
    """Widen ``[seg_first, seg_last)`` by up to ``before_s``/``after_s`` seconds of neighbours."""
    first = seg_first
    if before_s > 0 and first > 0:
        start_time = spans[seg_first][0]
        while first > 0 and spans[first - 1][1] >= start_time - before_s:
            first -= 1
    last = seg_last
    if after_s > 0 and last < len(spans):
        end_time = spans[seg_last - 1][1] if seg_last > seg_first else spans[seg_first][0]
        while last < len(spans) and spans[last][0] <= end_time + after_s:
            last += 1
    return first, last


def _make_windows(
    owned: list[tuple[int, int, int, int]], spans: Sequence[tuple[float, float]]
) -> list[MomentWindow]:
    windows: list[MomentWindow] = []
    for index, (cf, cl, sf, sl) in enumerate(owned):
        start = spans[sf][0] if sf < len(spans) else (spans[-1][1] if spans else 0.0)
        end = spans[sl - 1][1] if sl > sf and sl <= len(spans) else start
        windows.append(
            MomentWindow(
                part=index + 1,
                parts=len(owned),
                first=cf,
                last=cl,
                seg_first=sf,
                seg_last=sl,
                start=start,
                end=end,
                cut_before=start if index > 0 else None,
                cut_after=spans[sl][0] if index + 1 < len(owned) and sl < len(spans) else None,
                overlap_s=0.0,
            )
        )
    return windows


def _with_overlap(
    windows: list[MomentWindow], spans: Sequence[tuple[float, float]], overlap_s: float
) -> list[MomentWindow]:
    if overlap_s <= 0 or len(windows) < 2:
        return windows
    half = overlap_s / 2
    result: list[MomentWindow] = []
    for index, window in enumerate(windows):
        before = half if index > 0 else 0.0
        after = half if index + 1 < len(windows) else 0.0
        seg_first, seg_last = _overlap_seg_range(
            spans, window.seg_first, window.seg_last, before_s=before, after_s=after
        )
        result.append(
            MomentWindow(
                part=window.part,
                parts=window.parts,
                first=window.first,
                last=window.last,
                seg_first=seg_first,
                seg_last=seg_last,
                start=window.start,
                end=window.end,
                cut_before=window.cut_before,
                cut_after=window.cut_after,
                overlap_s=overlap_s,
                depth=window.depth,
            )
        )
    return result


def plan_moment_windows(
    chapters: Sequence[Mapping[str, Any]],
    segments: Sequence[Mapping[str, Any]],
    *,
    budget: int,
    overhead_tokens: int,
    overlap_s: float = DEFAULT_OVERLAP_S,
    snap_s: float = SPLIT_GAP_SNAP_S,
    fixed_parts: int | None = None,
    cost_model: str | None = None,
) -> list[MomentWindow]:
    """Cut chapters/segments into windows that fit ``budget`` less per-part overhead.

    Whole chapters are packed greedily up to capacity; a single chapter above capacity is
    cut at whole segment boundaries (snapped to the longest nearby silence gap) by packing
    the whole transcript into capacity-sized segment chunks. Neighbouring windows share
    ``overlap_s`` seconds; every owned segment sits in exactly one window.

    ``fixed_parts`` forces an exact part count at chapter boundaries (evaluation arms only,
    mirroring review/65). Raises ``ValueError`` when the budget leaves no room or no part
    count fits.
    """
    if not segments:
        raise ValueError("cannot split an episode with no transcript segments")
    capacity = budget - overhead_tokens
    if capacity <= 0:
        raise ValueError("part budget leaves no room for transcript after fixed overhead")
    spans = _segment_spans(segments)
    if cost_model:
        costs = [_segment_cost_counted(segments[i], cost_model) for i in range(len(segments))]
    else:
        costs = [_segment_cost(segments[i]) for i in range(len(segments))]
    if not chapters:
        # Chapterless episodes have no chapter boundaries to pack; split at transcript segments.
        if sum(costs) <= capacity:
            return _finalize([(0, 0, 0, len(segments))], spans, overlap_s)
        return _segment_chunk_windows(
            (), (), costs, spans, capacity=capacity, overlap_s=overlap_s, snap_s=snap_s
        )
    bounds = _chapter_bounds(chapters, spans)
    chapter_costs = [sum(costs[first:last]) for first, last in bounds]
    total = sum(chapter_costs)

    if fixed_parts is not None:
        groups = _fixed_chapter_groups(chapter_costs, fixed_parts)
        owned = [(cf, cl, bounds[cf][0], bounds[cl - 1][1]) for cf, cl in groups]
        return _finalize(owned, spans, overlap_s)

    if total <= capacity:
        return _finalize([(0, len(chapters), 0, len(segments))], spans, overlap_s)

    if max(chapter_costs, default=0) <= capacity:
        groups = _greedy_chapter_groups(chapter_costs, capacity)
        owned = [(cf, cl, bounds[cf][0], bounds[cl - 1][1]) for cf, cl in groups]
        return _finalize(owned, spans, overlap_s)

    # One chapter alone exceeds capacity: pack segments into capacity-sized chunks.
    return _segment_chunk_windows(
        chapters, bounds, costs, spans, capacity=capacity, overlap_s=overlap_s, snap_s=snap_s
    )


def _finalize(
    owned: list[tuple[int, int, int, int]],
    spans: Sequence[tuple[float, float]],
    overlap_s: float,
) -> list[MomentWindow]:
    return _with_overlap(_make_windows(owned, spans), spans, overlap_s)


def _greedy_chapter_groups(costs: Sequence[int], capacity: int) -> list[tuple[int, int]]:
    groups: list[tuple[int, int]] = []
    start = 0
    running = 0
    for index, cost in enumerate(costs):
        if index > start and running + cost > capacity:
            groups.append((start, index))
            start = index
            running = 0
        running += cost
    groups.append((start, len(costs)))
    return groups


def _fixed_chapter_groups(costs: Sequence[int], parts: int) -> list[tuple[int, int]]:
    if parts < 1 or parts > len(costs):
        raise ValueError("fixed part count must be between 1 and the chapter count")
    if parts == 1:
        return [(0, len(costs))]
    cumulative = [0]
    for cost in costs:
        cumulative.append(cumulative[-1] + cost)
    total = cumulative[-1]
    cuts: list[int] = []
    for k in range(1, parts):
        target = total * k / parts
        ideal = min(range(1, len(costs)), key=lambda i, t=target: abs(cumulative[i] - t))
        cuts.append(ideal)
    if len(set(cuts)) != len(cuts) or cuts != sorted(cuts):
        raise ValueError("chapters too few or uneven for this part count")
    edges = [0, *cuts, len(costs)]
    return [(edges[i], edges[i + 1]) for i in range(len(edges) - 1)]


def _segment_chunk_windows(
    chapters: Sequence[Mapping[str, Any]],
    bounds: Sequence[tuple[int, int]],
    costs: Sequence[int],
    spans: Sequence[tuple[float, float]],
    *,
    capacity: int,
    overlap_s: float,
    snap_s: float,
) -> list[MomentWindow]:
    cumulative = [0]
    for cost in costs:
        cumulative.append(cumulative[-1] + cost)
    total = cumulative[-1]
    parts = max(2, math.ceil(total / capacity))
    while parts <= _MAX_PARTS:
        ideal_cuts = [
            min(
                range(1, len(costs)),
                key=lambda i, t=total * k / parts: abs(cumulative[i] - t),
            )
            for k in range(1, parts)
        ]
        snapped_cuts = [_snap_segment_cut(spans, ideal, snap_s) for ideal in ideal_cuts]
        for cuts in (snapped_cuts, ideal_cuts):
            if len(set(cuts)) == len(cuts) and cuts == sorted(cuts):
                edges = [0, *cuts, len(costs)]
                if all(sum(costs[a:b]) <= capacity for a, b in zip(edges, edges[1:], strict=False)):
                    owned: list[tuple[int, int, int, int]] = []
                    for a, b in zip(edges, edges[1:], strict=False):
                        overlapping = [
                            idx for idx, (bf, bl) in enumerate(bounds) if bf < b and bl > a
                        ]
                        cf = overlapping[0] if overlapping else 0
                        cl = (overlapping[-1] + 1) if overlapping else len(chapters)
                        owned.append((cf, cl, a, b))
                    return _finalize(owned, spans, overlap_s)
        parts += 1
    raise ValueError("no part count fits the part budget")


def split_part_note(window: MomentWindow, chapter_ids: Sequence[str]) -> str:
    """The one prompt addition for split parts (review/68 section 4)."""
    if chapter_ids:
        scope = f"covering chapters {', '.join(chapter_ids)} of the meeting"
    else:
        scope = "covering the transcript shown of the meeting"
    return (
        f" This transcript is part {window.part} of {window.parts}, {scope}. "
        "Return summary points only for the chapters shown. "
        "Return pull quotes and decisions only from the transcript shown."
    )


def build_split_part_messages(
    window: MomentWindow,
    *,
    chapter_rows: Sequence[Mapping[str, Any]],
    transcript_text: str,
    agenda_text: str,
    system_prompt: str = MOMENTS_SYSTEM_PROMPT,
) -> list[dict[str, Any]]:
    """Messages for one part: unchanged system prompt plus the part note, scope payload."""
    owned = [dict(row) for row in chapter_rows[window.first : window.last]]
    ids = [str(row.get("chapter_id") or "") for row in owned]
    return [
        {"role": "system", "content": system_prompt + split_part_note(window, ids)},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "scope": "moments",
                    "chapters": owned,
                    "transcript": transcript_text,
                    "agenda_text": agenda_text,
                },
                ensure_ascii=False,
            ),
        },
    ]


def split_recipe_part(
    window: MomentWindow, *, part_budget_tokens: int, counted: bool = False
) -> dict[str, Any]:
    """The ``split`` key added to a part recipe ONLY for split parts.

    Unsplit hashes are unchanged, mirroring review/65 ``split_recipe_part``.
    """
    return {
        "scheme": MOMENTS_SPLIT_SCHEME,
        "part": window.part,
        "parts": window.parts,
        "start": window.start,
        "end": window.end,
        "overlap_s": window.overlap_s,
        "part_budget": part_budget_tokens,
        "budget_unit": "counted" if counted else "chars4",
    }


def split_part_recipe_hash(
    *,
    base_payload: Mapping[str, Any],
    window: MomentWindow,
    part_budget_tokens: int,
    counted: bool = False,
) -> str:
    payload = {
        **dict(base_payload),
        "split": split_recipe_part(window, part_budget_tokens=part_budget_tokens, counted=counted),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()[:24]


def merge_recipe_hash(
    *,
    part_hashes: Sequence[str],
    kind: str,
    prompt_version: str,
    models: Sequence[str] = (),
) -> str:
    """Recipe for the merged result or one merge call (section 7): part hashes + kind."""
    payload = {
        "scheme": MOMENTS_SPLIT_SCHEME,
        "kind": kind,
        "prompt_version": prompt_version,
        "parts": list(part_hashes),
        "models": list(models),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()[:24]


# ---------------------------------------------------------------------------
# Code merge of part answers (section 5). Deterministic fields only; the two
# judge fields (final summary, quote ranking) are model calls whose results the
# caller passes in. Invalid ranking input fails loudly, never silently falls back.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PartAnswer:
    """One part's validated payload plus the rows the stage normalized from it."""

    window: MomentWindow
    payload: Mapping[str, Any]
    summary_points: tuple[Mapping[str, Any], ...] = ()
    pull_quotes: tuple[Mapping[str, Any], ...] = ()
    decisions: tuple[Mapping[str, Any], ...] = ()
    recipe_hash: str = ""
    model: str = ""


def part_summary_points(
    payload: Mapping[str, Any],
    *,
    owned_ids: Collection[str],
    model: str,
) -> tuple[dict[str, Any], ...]:
    """Summary points from one part payload, stamped with that part's producing model.

    Each part can land on a different route, so ``provider_model`` records the model that
    actually wrote the point (and ``prompt_version`` the extraction prompt). The merge step
    preserves these fields instead of overwriting them with the summary-merge model.
    """
    by_chapter = {
        str(row.get("chapter_id")): row
        for row in payload.get("summary_points", [])
        if isinstance(row, dict)
    }
    return tuple(
        {
            "chapter_id": row["chapter_id"],
            "text": row["text"],
            "confidence": row.get("confidence", 0.0),
            "source_kind": "llm",
            "provider_model": model,
            "prompt_version": MOMENTS_PROMPT_VERSION,
        }
        for row in by_chapter.values()
        if str(row.get("chapter_id")) in owned_ids
    )


def merge_summary_points(
    parts: Sequence[PartAnswer],
    *,
    chapter_order: Sequence[str],
    chapter_segment_bounds: Sequence[tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    """Union per chapter; a duplicate keeps the part that fully contains the chapter."""
    order = {chapter_id: index for index, chapter_id in enumerate(chapter_order)}
    chosen: dict[str, tuple[dict[str, Any], bool]] = {}
    for part in parts:
        window = part.window
        for row in part.summary_points:
            chapter_id = str(row.get("chapter_id") or "")
            if not chapter_id or chapter_id not in order:
                continue
            fully = _window_fully_contains(window, chapter_id, order, chapter_segment_bounds)
            existing = chosen.get(chapter_id)
            if existing is None:
                chosen[chapter_id] = (dict(row), fully)
            elif fully and not existing[1]:
                chosen[chapter_id] = (dict(row), True)
            elif fully == existing[1] and float(row.get("confidence") or 0.0) > float(
                existing[0].get("confidence") or 0.0
            ):
                chosen[chapter_id] = (dict(row), fully)
    return [row for _cid, (row, _fully) in sorted(chosen.items(), key=lambda item: order[item[0]])]


def _window_fully_contains(
    window: MomentWindow,
    chapter_id: str,
    order: Mapping[str, int],
    bounds: Sequence[tuple[int, int]] | None,
) -> bool:
    """True when the window's seen segments cover the chapter's whole segment range.

    Without bounds (unit callers) this falls back to chapter-index ownership: a window
    owns the chapter index range. With bounds, a sub-chapter segment window that holds
    only part of the chapter does not count as fully containing it, so the whole-chapter
    part wins the duplicate (section 5).
    """
    index = order.get(chapter_id)
    if index is None:
        return False
    if bounds is None or index >= len(bounds):
        return window.first <= index < window.last
    seg_first, seg_last = bounds[index]
    return window.seg_first <= seg_first and window.seg_last >= seg_last


def _quote_region_key(
    candidate: Mapping[str, Any], segments: Sequence[Mapping[str, Any]]
) -> tuple[str, float, float]:
    quote = str(candidate.get("quote") or "")
    region = transcript_region(quote, segments) if segments else None
    if region is None:
        start = float(candidate.get("quote_start") or candidate.get("start") or 0.0)
        end = float(candidate.get("quote_end") or candidate.get("end") or start)
        region = (start, end)
    return (_norm(quote), round(region[0], 3), round(region[1], 3))


def dedupe_pull_quotes(
    candidates: Sequence[Mapping[str, Any]],
    segments: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Dedupe by normalized text + matched transcript region; keep highest quality score."""
    best: dict[tuple[str, float, float], dict[str, Any]] = {}
    for candidate in candidates:
        row = dict(candidate)
        key = _quote_region_key(row, segments)
        existing = best.get(key)
        if existing is None or float(row.get("quality_score") or 0.0) > float(
            existing.get("quality_score") or 0.0
        ):
            best[key] = row
    return sorted(
        best.values(), key=lambda row: float(row.get("quality_score") or 0.0), reverse=True
    )


def _decision_region_key(
    decision: Mapping[str, Any], segments: Sequence[Mapping[str, Any]]
) -> tuple[str, float, float]:
    region = transcript_region(str(decision.get("quote") or ""), segments) if segments else None
    if region is None:
        start = float(decision.get("start") or 0.0)
        end = float(decision.get("end") or start)
        region = (start, end)
    return (str(decision.get("chapter_id") or ""), round(region[0], 3), round(region[1], 3))


def merge_decisions(
    parts: Sequence[PartAnswer],
    segments: Sequence[Mapping[str, Any]],
    *,
    cap: int = MOMENTS_DECISIONS_MAX,
) -> list[dict[str, Any]]:
    """Concatenate decisions, collapse by (chapter, matched region), cap by confidence.

    The region is the honest identity: decision rows carry no other. Two decisions with
    distinct regions both survive. Decisions that share a chapter and region (one vote the
    model described twice, or one vote that decided several things) collapse into one row, the
    highest-confidence one; every other distinct explanation is kept on it as
    ``also_explanations`` so nothing the model said about that vote is lost (GH#3272).
    """
    groups: dict[tuple[str, float, float], list[dict[str, Any]]] = {}
    for part in parts:
        for decision in part.decisions:
            row = dict(decision)
            groups.setdefault(_decision_region_key(row, segments), []).append(row)
    rows: list[dict[str, Any]] = []
    for group in groups.values():
        group.sort(key=lambda row: float(row.get("confidence") or 0.0), reverse=True)
        primary = dict(group[0])
        seen = {_norm_text(str(primary.get("explanation") or ""))}
        also: list[str] = []
        for other in group[1:]:
            text = str(other.get("explanation") or "").strip()
            key = _norm_text(text)
            if text and key not in seen:
                seen.add(key)
                also.append(text)
        if also:
            primary["also_explanations"] = also
        rows.append(primary)
    rows.sort(key=lambda row: float(row.get("confidence") or 0.0), reverse=True)
    return rows[:cap]


def _norm_text(value: str) -> str:
    return " ".join(value.casefold().split())


def validate_ranking(
    ranked_ids: Sequence[str],
    candidates: Sequence[Mapping[str, Any]],
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Validate a ranking-call answer; return the top ``limit`` rows in ranked order.

    Every id must exist, be unique, and map to a normalized quote. Any violation raises
    ``ValueError``: the merge fails, never falls back to per-part scores.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        cid = str(candidate.get("candidate_id") or "")
        if cid:
            by_id[cid] = dict(candidate)
    seen: set[str] = set()
    selected: list[dict[str, Any]] = []
    for raw in ranked_ids:
        cid = str(raw or "")
        if not cid or cid in seen:
            raise ValueError(f"ranking returned duplicate or empty candidate id: {cid!r}")
        seen.add(cid)
        row = by_id.get(cid)
        if row is None:
            raise ValueError(f"ranking returned unknown candidate id: {cid!r}")
        if not str(row.get("quote") or "").strip():
            raise ValueError(f"ranking candidate has no quote text: {cid!r}")
        selected.append(row)
    return selected[:limit]


def apply_ranking(
    ranked_ids: Sequence[str],
    candidates: Sequence[Mapping[str, Any]],
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Code-side ranking application: strict validation, then the first ``limit`` rows."""
    return validate_ranking(ranked_ids, candidates, limit=limit)


# ---------------------------------------------------------------------------
# The two merge calls (section 5): prompts and contracts. Both are ordinary
# r6-moments lane jobs; the contracts are registered locally (structured.py),
# so no Worker change is needed. The stage submits them and validates strictly.
# ---------------------------------------------------------------------------


def ensure_merge_contracts() -> None:
    """Register the two merge-call response contracts lazily and idempotently."""
    for name, builder in (
        (SUMMARY_MERGE_CONTRACT, _summary_merge_model),
        (RANKING_CONTRACT, _ranking_model),
    ):
        try:
            response_model(name)
            continue
        except ValueError:
            pass
        register_response_model(name, builder())


def _summary_merge_model():
    from pydantic import BaseModel, ConfigDict, Field

    class SummaryMergeResponse(BaseModel):
        model_config = ConfigDict(extra="forbid")
        summary_text: str = Field(
            min_length=1,
            max_length=SUMMARY_MERGE_MAX_CHARS,
            json_schema_extra={"maxLength": SUMMARY_MERGE_ASK_CHARS},
        )

    return SummaryMergeResponse


def _ranking_model():
    from pydantic import BaseModel, ConfigDict, Field

    class RankingResponse(BaseModel):
        model_config = ConfigDict(extra="forbid")
        ranked_quote_ids: list[str] = Field(default_factory=list, max_length=64)

    return RankingResponse


SUMMARY_MERGE_SYSTEM_PROMPT = (
    "You write the single final summary of one civic meeting from its per-part summaries. "
    "Use only what the part summaries state. Cover every chapter topic once, in meeting "
    "order. Be neutral and plain. Do not invent votes, decisions, names, times, or outcomes. "
    "Do not repeat a topic. Keep the summary under 1,200 characters. "
    'Reply with only a JSON object {"summary_text": "..."}.'
)

RANKING_SYSTEM_PROMPT = (
    "You rank candidate pull quotes from one civic meeting and select the final set. "
    "A strong pull quote stands alone, says something substantive about a public decision, "
    "is clear and memorable, and reflects the range of voices. Return candidate ids in "
    "quality order, best first, at most 10. Use only ids from the candidate list. "
    "Do not invent quotes or ids."
)


def build_summary_merge_messages(
    *,
    part_summaries: Sequence[Mapping[str, Any]],
    agenda_text: str,
) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": SUMMARY_MERGE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "scope": "moments-summary-merge",
                    "part_summaries": [
                        {
                            "chapter_id": row.get("chapter_id"),
                            "text": row.get("text"),
                            "confidence": row.get("confidence"),
                        }
                        for row in part_summaries
                    ],
                    "agenda_text": agenda_text[:80_000],
                },
                ensure_ascii=False,
            ),
        },
    ]


def build_summary_merge_retry_messages(
    messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """The same summary-merge messages with a stricter length note on the system prompt."""
    note = (
        " Your previous answer was rejected. Reply with only a JSON object "
        '{"summary_text": "..."} whose text is one plain paragraph of at most '
        f"{SUMMARY_MERGE_RETRY_CHARS} characters."
    )
    rows = [dict(row) for row in messages]
    for row in rows:
        if row.get("role") == "system":
            row["content"] = str(row.get("content") or "") + note
            break
    return rows


def build_ranking_messages(candidates: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows = [
        {
            "candidate_id": str(row.get("candidate_id") or ""),
            "chapter_id": row.get("chapter_id"),
            "quote": str(row.get("quote") or ""),
            "why": str(row.get("why") or ""),
            "start": row.get("start"),
            "end": row.get("end"),
        }
        for row in candidates
    ]
    return [
        {"role": "system", "content": RANKING_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                {"scope": "moments-quote-ranking", "candidates": rows}, ensure_ascii=False
            ),
        },
    ]


def merge_call_payload(output: Mapping[str, Any], contract: str) -> dict[str, Any]:
    """Validate one merge-call worker output against its contract; raise on any bad shape."""
    if not isinstance(output, Mapping):
        raise ValueError("merge result is not an object")
    choices = output.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("merge result did not contain choices")
    message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
    content = message.get("content") if isinstance(message, Mapping) else None
    if not isinstance(content, str):
        raise ValueError("merge result did not contain JSON content")
    parsed = parse_structured_json(content, context="merge result")
    ensure_merge_contracts()
    model = response_model(contract)
    return model.model_validate(parsed).model_dump()


def resplit_window(
    window: MomentWindow,
    segments: Sequence[Mapping[str, Any]],
    *,
    max_depth: int = RE_SPLIT_MAX_DEPTH,
) -> tuple[MomentWindow, MomentWindow] | None:
    """Halve one refused part at a segment boundary (section 9), or ``None`` at the floor."""
    if window.depth >= max_depth:
        return None
    first, last = window.seg_first, window.seg_last
    if last - first < RE_SPLIT_MIN_SEGMENTS * 2:
        return None
    spans = _segment_spans(segments)
    mid = first + (last - first) // 2
    snapped = _snap_segment_cut(spans, mid, SPLIT_GAP_SNAP_S)
    if snapped <= first or snapped >= last:
        snapped = mid
    left = MomentWindow(
        part=window.part,
        parts=window.parts,
        first=window.first,
        last=window.last,
        seg_first=first,
        seg_last=snapped,
        start=spans[first][0],
        end=spans[snapped - 1][1],
        cut_before=window.cut_before,
        cut_after=spans[snapped][0] if snapped < len(spans) else None,
        overlap_s=window.overlap_s,
        depth=window.depth + 1,
    )
    right = MomentWindow(
        part=window.part,
        parts=window.parts,
        first=window.first,
        last=window.last,
        seg_first=snapped,
        seg_last=last,
        start=spans[snapped][0],
        end=spans[last - 1][1],
        cut_before=spans[snapped][0],
        cut_after=window.cut_after,
        overlap_s=window.overlap_s,
        depth=window.depth + 1,
    )
    return left, right


__all__ = [
    "DEFAULT_OVERLAP_S",
    "MOMENTS_SPLIT_ENV",
    "MOMENTS_SPLIT_SCHEME",
    "MOMENTS_SPLIT_VERSION",
    "PART_PROMPT_RESERVE_TOKENS",
    "RANKING_CONTRACT",
    "RANKING_MERGE_OUTPUT_BUDGET",
    "RANKING_PROMPT_VERSION",
    "RANKING_SYSTEM_PROMPT",
    "RE_SPLIT_MAX_DEPTH",
    "RE_SPLIT_MIN_SEGMENTS",
    "SPLIT_GAP_SNAP_S",
    "SUMMARY_MERGE_CONTRACT",
    "SUMMARY_MERGE_OUTPUT_BUDGET",
    "SUMMARY_MERGE_PROMPT_VERSION",
    "SUMMARY_MERGE_SYSTEM_PROMPT",
    "MomentWindow",
    "PartAnswer",
    "apply_ranking",
    "chapter_segment_bounds",
    "build_ranking_messages",
    "build_split_part_messages",
    "SUMMARY_MERGE_RETRY_LIMIT",
    "build_summary_merge_messages",
    "build_summary_merge_retry_messages",
    "dedupe_pull_quotes",
    "ensure_merge_contracts",
    "merge_call_payload",
    "merge_decisions",
    "merge_recipe_hash",
    "merge_summary_points",
    "moments_split_enabled",
    "part_budget_tokens",
    "plan_moment_windows",
    "resplit_window",
    "split_part_note",
    "split_part_recipe_hash",
    "split_recipe_part",
    "validate_ranking",
]
