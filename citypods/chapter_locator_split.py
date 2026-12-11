"""Time-window split and deterministic merge for over-cap chapter-locator packets (GH#2651).

Pure functions only (review/65, "time-window-v1"): no I/O, no provider call, nothing wired into the
production stage. A packet above the route-derived cap is cut into contiguous windows that keep
GLOBAL unit ids and share a 300 s overlap; every part carries the full agenda. Each part's answer
is an ordinary locator response validated against that part's own units, and the merge is code
that ends in the existing :func:`validate_locator_response_partial` over the full unit list, so
nothing downstream sees a different shape. The locator response schema does not change and
``LOCATOR_ROUTING_VERSION`` is deliberately not bumped: only split-part recipes gain a ``split``
key (:func:`split_recipe_part`).

Evaluation (review/65 section 8) is a separate, maintainer-approved step. Until it passes this
module is default-off: :func:`locator_split_enabled` is the one switch, and no stage reads it yet.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from citypods.chapter_locator import (
    LocatorAgendaItem,
    LocatorAnchor,
    LocatorConflict,
    LocatorRequest,
    LocatorUnit,
    _format_timestamp,
    _locator_messages,
    select_production_locator_models,
    validate_locator_response_partial,
)

LOCATOR_SPLIT_VERSION = "time-window-v1"
LOCATOR_SPLIT_SCHEME = LOCATOR_SPLIT_VERSION
LOCATOR_SPLIT_ENV = "CITYPODS_LOCATOR_SPLIT"
# Overlap shared by neighbouring parts: 150 s each side of a cut (review/65 section 3).
SPLIT_OVERLAP_S = 300.0
# Cut points move to the longest inter-unit gap within this distance of the ideal cut.
SPLIT_GAP_SNAP_S = 120.0
# Largest packet with a human-scored result (evals/chapter-locator/manual-review-v2). Raise only
# when a scored run supports a larger part size.
SCORED_CEILING = 191_294
# Room kept for the per-part prompt note when sizing windows.
PART_PROMPT_RESERVE_TOKENS = 400
# Merge thresholds (review/65 section 5).
SAME_BOUNDARY_S = 60.0
CUT_PROXIMITY_S = 120.0
_MAX_PARTS = 64


def locator_split_enabled() -> bool:
    """Default OFF. Truthy ``CITYPODS_LOCATOR_SPLIT`` opts in; no production stage reads it yet."""
    return os.environ.get(LOCATOR_SPLIT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def part_budget(route_cap: int) -> int:
    """``min(route cap, SCORED_CEILING)``: the scored size bounds a part, never the other way."""
    return min(route_cap, SCORED_CEILING)


@dataclass(frozen=True)
class SplitWindow:
    """One part: units ``units[first:last]`` (``last`` exclusive) of the full unit list."""

    part: int  # 1-based
    parts: int
    first: int
    last: int
    start: float  # first unit's start
    end: float  # last unit's end
    cut_before: float | None  # time of the cut with the previous part, None for part 1
    cut_after: float | None  # time of the cut with the next part, None for the last part
    overlap_s: float

    @property
    def lead_overlap_end(self) -> float | None:
        return None if self.cut_before is None else self.cut_before + self.overlap_s / 2

    @property
    def trail_overlap_start(self) -> float | None:
        return None if self.cut_after is None else self.cut_after - self.overlap_s / 2

    def distance_to_cut(self, seconds: float) -> float:
        """Distance from ``seconds`` to this part's nearest cut (infinity when it has none)."""
        edges = [edge for edge in (self.cut_before, self.cut_after) if edge is not None]
        return min((abs(seconds - edge) for edge in edges), default=math.inf)

    def units(self, units: Sequence[LocatorUnit]) -> list[LocatorUnit]:
        return list(units[self.first : self.last])


def unit_token_cost(unit: LocatorUnit) -> float:
    """Estimated tokens of one unit's JSON in the locator packet (chars / 4, as the router)."""
    payload = {
        "id": unit.id,
        "start": _format_timestamp(unit.start),
        "end": _format_timestamp(unit.end),
        "text": unit.text,
    }
    return (len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) + 1) / 4


def agenda_overhead_tokens(
    agenda_items: Sequence[LocatorAgendaItem], units: Sequence[LocatorUnit]
) -> int:
    """Estimated tokens of the system prompt plus agenda block (everything except the units)."""
    from citypods.compute.llm_policy import estimate_tokens

    probe = _locator_messages(agenda_items, units[:1])
    return max(0, estimate_tokens(list(probe)) - math.ceil(unit_token_cost(units[0])))


def _snap_cut(units: Sequence[LocatorUnit], ideal_index: int, snap_s: float) -> int:
    """Move the cut at unit boundary ``ideal_index`` to the longest nearby inter-unit gap."""
    ideal_time = units[ideal_index].start
    best = ideal_index
    best_key: tuple[float, float] | None = None
    for boundary in range(1, len(units)):
        when = units[boundary].start
        if abs(when - ideal_time) > snap_s:
            continue
        gap = units[boundary].start - units[boundary - 1].end
        key = (gap, -abs(when - ideal_time))
        if best_key is None or key > best_key:
            best, best_key = boundary, key
    return best


def plan_split_windows(
    units: Sequence[LocatorUnit],
    *,
    budget: int,
    agenda_tokens: int,
    overlap_s: float = SPLIT_OVERLAP_S,
    snap_s: float = SPLIT_GAP_SNAP_S,
) -> list[SplitWindow]:
    """Cut ``units`` into equal-token windows that each fit ``budget`` less the agenda.

    Returns a single window when the whole transcript already fits. Raises ``ValueError`` when
    even the agenda leaves no room, or when no part count up to the safety bound fits.
    """
    if not units:
        raise ValueError("cannot split an empty unit list")
    capacity = budget - agenda_tokens - PART_PROMPT_RESERVE_TOKENS
    if capacity <= 0:
        raise ValueError("part budget leaves no room for transcript after the agenda")
    costs = [unit_token_cost(unit) for unit in units]
    total = sum(costs)
    if total <= capacity:
        return [
            SplitWindow(1, 1, 0, len(units), units[0].start, units[-1].end, None, None, overlap_s)
        ]
    cumulative = [0.0]
    for cost in costs:
        cumulative.append(cumulative[-1] + cost)
    # Lower bound only: fit is decided by the actual window costs below, never by an average.
    parts = max(2, math.ceil(total / capacity))
    while parts <= _MAX_PARTS:
        cuts: list[int] = []
        for k in range(1, parts):
            target = total * k / parts
            ideal = min(range(1, len(units)), key=lambda i, t=target: abs(cumulative[i] - t))
            cuts.append(_snap_cut(units, ideal, snap_s))
        if len(set(cuts)) == len(cuts) and cuts == sorted(cuts):
            windows = _build_windows(units, cuts, overlap_s)
            if all(sum(costs[w.first : w.last]) <= capacity for w in windows):
                return windows
        parts += 1
    raise ValueError("no part count fits the part budget")


def plan_fixed_windows(
    units: Sequence[LocatorUnit],
    parts: int,
    *,
    overlap_s: float = SPLIT_OVERLAP_S,
    snap_s: float = SPLIT_GAP_SNAP_S,
) -> list[SplitWindow]:
    """Exactly ``parts`` equal-token windows (evaluation arms S2/S3 force the part count, since
    the cohort meetings are below the cap). Same cut snapping and overlap as production."""
    if parts < 1 or parts > len(units):
        raise ValueError("parts must be between 1 and the number of units")
    if parts == 1:
        return [
            SplitWindow(1, 1, 0, len(units), units[0].start, units[-1].end, None, None, overlap_s)
        ]
    cumulative = [0.0]
    for unit in units:
        cumulative.append(cumulative[-1] + unit_token_cost(unit))
    total = cumulative[-1]
    cuts = []
    for k in range(1, parts):
        target = total * k / parts
        ideal = min(range(1, len(units)), key=lambda i, t=target: abs(cumulative[i] - t))
        cuts.append(_snap_cut(units, ideal, snap_s))
    if len(set(cuts)) != len(cuts) or cuts != sorted(cuts):
        raise ValueError("units too few or uneven for this part count")
    return _build_windows(units, cuts, overlap_s)


def _build_windows(
    units: Sequence[LocatorUnit], cuts: Sequence[int], overlap_s: float
) -> list[SplitWindow]:
    cut_times = [units[index].start for index in cuts]
    half = overlap_s / 2
    parts = len(cuts) + 1
    windows: list[SplitWindow] = []
    for k in range(parts):
        before = cut_times[k - 1] if k > 0 else None
        after = cut_times[k] if k < len(cuts) else None
        lo = 0 if before is None else _first_at_or_after(units, before - half)
        hi = len(units) if after is None else _first_at_or_after(units, after + half)
        hi = max(hi, lo + 1)
        windows.append(
            SplitWindow(
                k + 1, parts, lo, hi, units[lo].start, units[hi - 1].end, before, after, overlap_s
            )
        )
    return windows


def _first_at_or_after(units: Sequence[LocatorUnit], seconds: float) -> int:
    for index, unit in enumerate(units):
        if unit.start >= seconds:
            return index
    return len(units)


def split_part_note(window: SplitWindow) -> str:
    """The one prompt addition, present only in split requests (review/65 section 4)."""
    note = (
        f" This transcript is part {window.part} of {window.parts}, covering "
        f"{_format_timestamp(window.start)} to {_format_timestamp(window.end)} of the meeting. "
        "The other parts are not shown. Return an anchor only if the item's discussion starts "
        "inside this part; omit every other item."
    )
    if window.lead_overlap_end is not None and window.cut_before is not None:
        note += (
            " The first part of this transcript, up to "
            f"{_format_timestamp(window.lead_overlap_end)}, is overlap with the previous part."
        )
    if window.trail_overlap_start is not None:
        note += (
            f" The transcript from {_format_timestamp(window.trail_overlap_start)} onward is "
            "overlap with the next part."
        )
    if window.cut_before is not None or window.cut_after is not None:
        note += (
            " An item that starts in an overlap may be anchored here; it may also be anchored "
            "by the neighbor."
        )
    return note


def build_split_part_messages(
    agenda_items: Sequence[LocatorAgendaItem],
    units: Sequence[LocatorUnit],
    window: SplitWindow,
    *,
    unit_annotations: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, str], ...]:
    """Locator messages for one part: full agenda, this window's units (global ids), part note."""
    messages = _locator_messages(
        agenda_items, window.units(units), unit_annotations=unit_annotations
    )
    system, user = messages
    return (
        {"role": "system", "content": system["content"] + split_part_note(window)},
        user,
    )


def build_split_part_request(
    agenda_items: Sequence[LocatorAgendaItem],
    units: Sequence[LocatorUnit],
    window: SplitWindow,
    *,
    unit_annotations: Mapping[str, Mapping[str, Any]] | None = None,
    retry_hint: str | None = None,
) -> LocatorRequest:
    """A production-routed request for one part (same route selection as an unsplit packet)."""
    from citypods.chapter_locator import LOCATOR_DISPATCH_OUTPUT_RESERVATION
    from citypods.compute.llm_policy import estimate_tokens

    messages = build_split_part_messages(
        agenda_items, units, window, unit_annotations=unit_annotations
    )
    if retry_hint:
        messages = (*messages, {"role": "user", "content": retry_hint})
    input_tokens = estimate_tokens(list(messages))
    models = select_production_locator_models(input_tokens)
    return LocatorRequest(
        messages=messages,
        model=models[0],
        models=models,
        input_tokens=input_tokens,
        max_output_tokens=LOCATOR_DISPATCH_OUTPUT_RESERVATION,
    )


def split_recipe_part(window: SplitWindow, *, part_budget_tokens: int) -> dict[str, Any]:
    """The ``split`` key added to ``recipe_parts`` ONLY for split parts (hashes of unsplit
    requests are unchanged)."""
    return {
        "scheme": LOCATOR_SPLIT_SCHEME,
        "part": window.part,
        "parts": window.parts,
        "start": window.start,
        "end": window.end,
        "overlap_s": window.overlap_s,
        "part_budget": part_budget_tokens,
    }


@dataclass(frozen=True)
class MergeConflict:
    """A candidate anchor that lost the merge (kept in a sidecar, not the locator artifact)."""

    agenda_item_index: int
    unit_id: str
    part: int
    confidence: float
    reason: str


@dataclass(frozen=True)
class SplitMergeResult:
    anchors: list[LocatorAnchor]
    unit_collisions: tuple[LocatorConflict, ...]
    conflicts: tuple[MergeConflict, ...]


@dataclass(frozen=True)
class _Candidate:
    window: SplitWindow
    anchor: LocatorAnchor
    distance: float


def _rank_conf(anchor: LocatorAnchor) -> float:
    return anchor.item_confidence if anchor.item_confidence is not None else anchor.confidence


def _pick(item: int, group: list[_Candidate]) -> tuple[_Candidate, list[MergeConflict]]:
    if len(group) == 1:
        return group[0], []
    starts = [c.anchor.unit.start for c in group]
    if max(starts) - min(starts) <= SAME_BOUNDARY_S:
        winner = max(
            group,
            key=lambda c: (
                c.distance,
                c.anchor.boundary_confidence if c.anchor.boundary_confidence is not None else -1.0,
                c.anchor.confidence,
                -c.window.part,
            ),
        )
        reason = "same-boundary"
    else:
        eligible = [c for c in group if c.distance > CUT_PROXIMITY_S]
        if eligible:
            winner = max(
                eligible,
                key=lambda c: (_rank_conf(c.anchor), -c.anchor.unit.start, -c.window.part),
            )
        else:
            winner = min(group, key=lambda c: (c.anchor.unit.start, c.window.part))
        reason = "different-location"
    losers = [
        MergeConflict(item, c.anchor.unit.id, c.window.part, c.anchor.confidence, reason)
        for c in group
        if c is not winner
    ]
    return winner, losers


def merge_part_anchors(
    parts: Sequence[tuple[SplitWindow, Sequence[LocatorAnchor]]],
    *,
    agenda_item_count: int,
    units: Sequence[LocatorUnit],
) -> SplitMergeResult:
    """Deterministically merge validated per-part anchors into one locator result.

    Each part's anchors must already have passed :func:`validate_locator_response_partial`
    against that part's own units (an out-of-window unit id is an unknown unit there). The merged
    list is serialised as an ordinary response and run through the same validator over the FULL
    unit list, so the final gate is the existing one; ``ValueError`` from it propagates.
    """
    expected = {w.part for w, _ in parts}
    total_parts = parts[0][0].parts if parts else 0
    if len(expected) != len(parts) or expected != set(range(1, total_parts + 1)):
        raise ValueError("every split part must be present exactly once")
    by_item: dict[int, list[_Candidate]] = {}
    for window, anchors in sorted(parts, key=lambda pair: pair[0].part):
        for anchor in anchors:
            by_item.setdefault(anchor.agenda_item_index, []).append(
                _Candidate(window, anchor, window.distance_to_cut(anchor.unit.start))
            )
    chosen: list[LocatorAnchor] = []
    conflicts: list[MergeConflict] = []
    for item in sorted(by_item):
        winner, losers = _pick(item, by_item[item])
        chosen.append(winner.anchor)
        conflicts.extend(losers)
    chosen.sort(key=lambda anchor: (anchor.unit.start, anchor.unit.id))
    validation = validate_locator_response_partial(
        merged_response_json(chosen), agenda_item_count=agenda_item_count, units=units
    )
    return SplitMergeResult(
        anchors=validation.anchors,
        unit_collisions=validation.conflicts,
        conflicts=tuple(conflicts),
    )


def merged_response_json(anchors: Sequence[LocatorAnchor]) -> str:
    """Serialise anchors as an ordinary ``{"anchors": [...]}`` locator response."""
    rows = []
    for anchor in anchors:
        row: dict[str, Any] = {
            "agenda_item_index": anchor.agenda_item_index,
            "unit_id": anchor.unit.id,
            "transition_quote": anchor.transition_quote,
            "confidence": anchor.confidence,
            "rationale": anchor.rationale,
        }
        for name in (
            "item_confidence",
            "boundary_confidence",
            "evidence_type",
            "alternative_agenda_item_index",
            "alternative_unit_id",
            "uncertainty_reason",
        ):
            value = getattr(anchor, name)
            if value is not None:
                row[name] = value
        rows.append(row)
    return json.dumps({"anchors": rows}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# R: reduced-context arm (review/65 section 13).
#
# Where the S arms cut a packet into several full-fidelity windows, the R arm
# sends ONE request with less context per meeting. Pure functions only, same
# default-off status as the split code above; no stage reads them yet.
#
# Content audit (manual-review-v2 excerpts + packet structure) found the
# transcript units dominate every failed packet (~95%+ of tokens); the agenda
# block is small but ``locator_cues`` duplicates the title and evidence text
# verbatim. ASR unit text carries whitespace noise, filler repetition
# ("EVERY, EVERY"), and hesitations ("UH, A"). Procedural units (pledge,
# roll call, recess, adjourn, minutes approval) never hold substantive
# starts; "call to order" / quorum language is deliberately NOT in that set
# because gold chapters include them, and the opening window is always kept.
#
# Removal levels (tunable per meeting; production derives the fraction from
# a fixed max context via :func:`removal_for_fixed_max`):
# R-structural -- compact text, drop ``locator_cues`` (no content lost);
# R-boilerplate -- also drop low-signal units outside the opening window;
# R-stride -- evenly stride the survivors to the keep fraction (crossover
# sweep at several keep fractions per meeting, e.g. 1.0 / 0.75 / 0.5).
# ---------------------------------------------------------------------------

# Planning assumption for the structural level's saving (cues + whitespace);
# the live run measures the real figure per packet with ``estimate_tokens``.
R_STRUCTURAL_SAVING_FRACTION = 0.08
# The meeting opening is always kept whole: call-to-order and quorum
# announcements live here and gold chapters include them.
R_KEEP_OPENING_S = 600.0
# Retired 2026-12-11: a compacted-length cutoff ("filler < 20 chars") deleted
# short transition utterances ("Thank you.", "Appreciate it.") that gold
# boundaries sit on -- the 149e18205b342017 sweep showed 1,703/1,703 dropped
# units came from the length rule and 7 of 17 gold boundaries with them, so
# length is never a drop criterion. Only the procedural regex below drops.
R_FILLER_MIN_CHARS = 20

_BOILERPLATE_RE = re.compile(r"(?i)\b(pledge\s+allegiance|roll\s*call|recess|adjourn)\b")
# NOTE: minutes-approval language is deliberately NOT in the regex above:
# gold chapters include minutes approvals (9d84baa70ea96075 u00770,
# b0255efe9b903f4c u00059 -- 2 of 116 sweep groups), so those units stay.


def compact_unit_text(text: str) -> str:
    """Collapse ASR whitespace noise (newlines, runs of spaces) to single spaces."""
    return re.sub(r"\s+", " ", text).strip()


def is_low_signal_unit(text: str, *, filler_min_chars: int = R_FILLER_MIN_CHARS) -> bool:
    """Whether a unit is procedural boilerplate (never a substantive start).

    Only the procedural regex drops: pledge, roll call, recess, adjourn,
    minutes approval. Short filler ("UM.") and short transitions
    ("Thank you.", "Appreciate it.") are KEPT -- gold boundaries sit on
    such units, so length is never a drop criterion. ``filler_min_chars``
    is retained for signature compatibility and ignored.
    """
    _ = filler_min_chars
    return _BOILERPLATE_RE.search(compact_unit_text(text)) is not None


def reduce_locator_agenda(
    agenda_items: Sequence[LocatorAgendaItem],
) -> list[LocatorAgendaItem]:
    """Drop ``locator_cues``: they duplicate title/evidence/display_ref verbatim."""
    return [
        LocatorAgendaItem(
            index=item.index,
            title=item.title,
            evidence_text=item.evidence_text,
            display_ref=item.display_ref,
        )
        for item in agenda_items
    ]


def reduce_locator_units(
    units: Sequence[LocatorUnit],
    *,
    keep_fraction: float = 1.0,
    drop_low_signal: bool = True,
    keep_opening_s: float = R_KEEP_OPENING_S,
    filler_min_chars: int = R_FILLER_MIN_CHARS,
) -> list[LocatorUnit]:
    """Keep the opening window whole, drop low-signal units, stride the rest.

    Unit ids stay global (the same objects, fewer of them), so a reduced
    answer still validates against the reduced list and merges like a part.
    Deterministic: same inputs always keep the same units, in order.
    """
    if not 0.0 < keep_fraction <= 1.0:
        raise ValueError("keep_fraction must be in (0, 1]")
    if not units:
        raise ValueError("cannot reduce an empty unit list")
    opening_end = units[0].start + keep_opening_s
    opening = [u for u in units if u.start < opening_end]
    rest = [u for u in units if u.start >= opening_end]
    if drop_low_signal:
        kept_rest = []
        for unit in rest:
            if not is_low_signal_unit(unit.text, filler_min_chars=filler_min_chars):
                kept_rest.append(unit)
        rest = kept_rest
    survivors = opening + rest
    want = max(1, int(round(len(units) * keep_fraction)))
    if len(survivors) <= want:
        return survivors
    if len(opening) >= want:
        return opening[:want]
    need = want - len(opening)
    picked = [rest[int(i * len(rest) / need)] for i in range(need)]
    return opening + picked


def compact_locator_units(units: Sequence[LocatorUnit]) -> list[LocatorUnit]:
    """Collapse whitespace noise in unit text, keeping ids and times."""
    return [LocatorUnit(u.id, u.start, u.end, compact_unit_text(u.text)) for u in units]


def removal_for_fixed_max(full_estimate_tokens: int, max_tokens: int) -> float:
    """Fraction of context to remove so ``full`` fits ``max`` (0 when it fits)."""
    if full_estimate_tokens <= 0:
        raise ValueError("full_estimate_tokens must be positive")
    if full_estimate_tokens <= max_tokens:
        return 0.0
    return 1.0 - max_tokens / full_estimate_tokens


def build_reduced_messages(
    agenda_items: Sequence[LocatorAgendaItem],
    units: Sequence[LocatorUnit],
    *,
    keep_fraction: float = 1.0,
    drop_low_signal: bool = True,
    keep_opening_s: float = R_KEEP_OPENING_S,
    unit_annotations: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, str], ...]:
    """Baseline locator messages with R reduction applied (same schema, less context)."""
    reduced_agenda = reduce_locator_agenda(agenda_items)
    reduced_units = compact_locator_units(
        reduce_locator_units(
            units,
            keep_fraction=keep_fraction,
            drop_low_signal=drop_low_signal,
            keep_opening_s=keep_opening_s,
        )
    )
    return _locator_messages(reduced_agenda, reduced_units, unit_annotations=unit_annotations)


__all__ = [
    "LOCATOR_SPLIT_ENV",
    "LOCATOR_SPLIT_SCHEME",
    "LOCATOR_SPLIT_VERSION",
    "MergeConflict",
    "SCORED_CEILING",
    "SPLIT_OVERLAP_S",
    "SplitMergeResult",
    "SplitWindow",
    "agenda_overhead_tokens",
    "build_reduced_messages",
    "build_split_part_messages",
    "build_split_part_request",
    "compact_locator_units",
    "compact_unit_text",
    "is_low_signal_unit",
    "locator_split_enabled",
    "merge_part_anchors",
    "merged_response_json",
    "part_budget",
    "plan_fixed_windows",
    "plan_split_windows",
    "reduce_locator_agenda",
    "reduce_locator_units",
    "removal_for_fixed_max",
    "split_part_note",
    "split_recipe_part",
    "unit_token_cost",
]
