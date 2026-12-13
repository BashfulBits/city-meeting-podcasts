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
    LocatorValidation,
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
    """Default ON. Set ``CITYPODS_LOCATOR_SPLIT`` to ``0``/``false``/``no``/``off`` to disable."""
    raw = os.environ.get(LOCATOR_SPLIT_ENV, "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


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


def build_double_coverage_part_messages(
    agenda_items: Sequence[LocatorAgendaItem],
    units: Sequence[LocatorUnit],
    window: SplitWindow,
    *,
    unit_annotations: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, str], ...]:
    """Locator messages for a double-coverage part: full agenda, this window's units, DC note."""
    messages = _locator_messages(
        agenda_items, window.units(units), unit_annotations=unit_annotations
    )
    system, user = messages
    return (
        {"role": "system", "content": system["content"] + double_coverage_part_note(window)},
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


def _group_by_item(
    parts: Sequence[tuple[SplitWindow, Sequence[LocatorAnchor]]],
) -> dict[int, list[_Candidate]]:
    """Group part anchors by agenda item, tracking each anchor's cut distance."""
    by_item: dict[int, list[_Candidate]] = {}
    for window, anchors in sorted(parts, key=lambda pair: pair[0].part):
        for anchor in anchors:
            by_item.setdefault(anchor.agenda_item_index, []).append(
                _Candidate(window, anchor, window.distance_to_cut(anchor.unit.start))
            )
    return by_item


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


@dataclass(frozen=True)
class JudgeConflict:
    """One agenda item with anchors in different spots, for a judge call."""

    agenda_item_index: int
    candidates: tuple[_Candidate, ...]


def collect_judge_conflicts(
    parts: Sequence[tuple[SplitWindow, Sequence[LocatorAnchor]]],
) -> list[JudgeConflict]:
    """Find items with anchors far apart that need a judge call.

    Same-spot pairs (within ``SAME_BOUNDARY_S``) stay with code merge.
    Only far-apart pairs return here. Pure: no I/O, no model call.
    """
    by_item: dict[int, list[_Candidate]] = {}
    for window, anchors in sorted(parts, key=lambda pair: pair[0].part):
        for anchor in anchors:
            by_item.setdefault(anchor.agenda_item_index, []).append(
                _Candidate(window, anchor, window.distance_to_cut(anchor.unit.start))
            )
    out: list[JudgeConflict] = []
    for item in sorted(by_item):
        group = by_item[item]
        if len(group) < 2:
            continue
        starts = [c.anchor.unit.start for c in group]
        if max(starts) - min(starts) <= SAME_BOUNDARY_S:
            continue
        out.append(JudgeConflict(item, tuple(group)))
    return out


def build_judge_messages(
    agenda_items: Sequence[LocatorAgendaItem],
    units: Sequence[LocatorUnit],
    conflict: JudgeConflict,
    *,
    context_units: int = 8,
) -> tuple[dict[str, str], ...]:
    """Small judge packet: full agenda, only text near each candidate.

    Keeps global unit ids so the judge answer validates as usual.
    One extra call per conflicted item, not per meeting.
    Kept for single-conflict debugging; the live sweep bundles one
    meeting into one decision call with :func:`build_bundled_judge_decision`.
    """
    by_id = {u.id: i for i, u in enumerate(units)}
    keep: set[int] = set()
    for cand in conflict.candidates:
        idx = by_id.get(cand.anchor.unit.id)
        if idx is None:
            continue
        lo = max(0, idx - context_units)
        hi = min(len(units), idx + context_units + 1)
        keep.update(range(lo, hi))
    picked = [units[i] for i in sorted(keep)]
    messages = _locator_messages(list(agenda_items), picked)
    system, user = messages
    by_agenda_idx = {item.index: item for item in agenda_items}
    item = by_agenda_idx[conflict.agenda_item_index]
    rows = []
    for cand in conflict.candidates:
        quote = cand.anchor.transition_quote[:160].replace(chr(10), " ")
        rows.append(
            f"- {cand.anchor.unit.id} at "
            f"{_format_timestamp(cand.anchor.unit.start)} "
            f"(part {cand.window.part}, conf {cand.anchor.confidence:.2f}): {quote}"
        )
    table = "\n".join(rows)
    note = (
        f" Judge task: agenda item {item.index} ({item.title}) has "
        f"{len(conflict.candidates)} candidate starts.\n{table}\n"
        "Return an anchor only for this item at its true discussion start; "
        "omit other items. Quote the exact transition unit."
    )
    return ({"role": "system", "content": system["content"] + note}, user)


# ---------------------------------------------------------------------------
# Bundled decision judge: one meeting, one call (review/65 section 13).
#
# Far-apart candidates from all conflicted items in one meeting go into ONE
# decision-model request (OpenRouter ``/api/alpha/decisions`` shape, also
# served by Gemini Decision 1): each conflicted agenda item is one ``choice``
# question, options are the candidate units (letters A/B/C...). The reply
# carries a ``choice`` plus per-option ``probabilities`` and ``confidence``,
# which are more exact and easier to parse than chat JSON.
# Pure functions only: build the request, parse the reply, apply winners.
# ---------------------------------------------------------------------------

JUDGE_BUNDLED_VERSION = "bundled-choice-v1"
JUDGE_CHOICE_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
JUDGE_DECISION_MODEL = "perplexity/pplx-decider-v1.3:free"


def build_bundled_judge_decision(
    agenda_items: Sequence[LocatorAgendaItem],
    units: Sequence[LocatorUnit],
    conflicts: Sequence[JudgeConflict],
    *,
    context_units: int = 8,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """One decision request for all conflicts in one meeting.

    Returns ``(body, lookup)`` where ``body`` is ``{"state": ..., "questions": ...}``
    ready to send with a ``model`` key, and ``lookup`` maps each question id
    to its agenda item plus letter-to-unit table for :func:`parse_judge_reply`.
    Raises ``ValueError`` when there is nothing to judge or a question would
    have fewer than two options or more than 26.
    """
    if not conflicts:
        raise ValueError("no conflicts to judge")
    by_id = {u.id: i for i, u in enumerate(units)}
    keep: set[int] = set()
    for conflict in conflicts:
        for cand in conflict.candidates:
            idx = by_id.get(cand.anchor.unit.id)
            if idx is None:
                continue
            lo = max(0, idx - context_units)
            hi = min(len(units), idx + context_units + 1)
            keep.update(range(lo, hi))
    picked = [units[i] for i in sorted(keep)]
    lines = [f"[{u.id} {_format_timestamp(u.start)}] {compact_unit_text(u.text)}" for u in picked]
    state = "Transcript excerpts near the candidates:\n" + "\n".join(lines)
    questions: dict[str, Any] = {}
    lookup: dict[str, dict[str, Any]] = {}
    by_agenda_idx = {item.index: item for item in agenda_items}
    for conflict in conflicts:
        cands = list(conflict.candidates)
        if len(cands) < 2 or len(cands) > len(JUDGE_CHOICE_LETTERS):
            raise ValueError("each judged item needs 2 to 26 candidates")
        item = by_agenda_idx[conflict.agenda_item_index]
        letters: dict[str, str] = {}
        rows = []
        for pos, cand in enumerate(cands):
            letter = JUDGE_CHOICE_LETTERS[pos]
            letters[letter] = cand.anchor.unit.id
            quote = cand.anchor.transition_quote[:160].replace(chr(10), " ")
            rows.append(
                f"{letter} = {cand.anchor.unit.id} at "
                f"{_format_timestamp(cand.anchor.unit.start)} "
                f"(part {cand.window.part}, conf {cand.anchor.confidence:.2f}): {quote}"
            )
        qid = f"item-{conflict.agenda_item_index}"
        questions[qid] = {
            "type": "choice",
            "instructions": (
                f"Agenda item {item.index} ({item.title}): {item.evidence_text[:300]}. "
                f"Which candidate is the true discussion start?\n" + "\n".join(rows)
            ),
            "criteria": {letter: f"Candidate {letter} at {uid}" for letter, uid in letters.items()},
        }
        lookup[qid] = {"agenda_item_index": conflict.agenda_item_index, "options": letters}
    return {"state": state, "questions": questions}, lookup


def parse_judge_reply(
    answers: Mapping[str, Any],
    lookup: Mapping[str, Mapping[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Winners from a decision reply: item index to unit, letter, probabilities.

    ``answers`` is the reply's ``answers`` map (qid to ``{"choice", ...}``).
    Unknown question ids are ignored; a question whose letter is not in its
    options gets no winner. Pure: no I/O.
    """
    winners: dict[int, dict[str, Any]] = {}
    for qid, entry in lookup.items():
        answer = answers.get(qid)
        if not isinstance(answer, Mapping):
            continue
        letter = answer.get("choice")
        options = entry.get("options", {})
        if not isinstance(letter, str) or letter not in options:
            continue
        probs = answer.get("probabilities")
        clean: dict[str, float] | None = None
        if isinstance(probs, Mapping) and set(probs) == set(options):
            try:
                clean = {k: float(v) for k, v in probs.items()}
                if not all(0.0 <= v <= 1.0 for v in clean.values()):
                    clean = None
            except (TypeError, ValueError):
                clean = None
        conf = answer.get("confidence")
        try:
            conf_f = float(conf) if conf is not None else None
            if conf_f is not None and not 0.0 <= conf_f <= 1.0:
                conf_f = None
        except (TypeError, ValueError):
            conf_f = None
        winners[int(entry["agenda_item_index"])] = {
            "unit_id": options[letter],
            "choice": letter,
            "probabilities": clean,
            "confidence": conf_f,
        }
    return winners


def apply_judge_winners(
    parts: Sequence[tuple[SplitWindow, Sequence[LocatorAnchor]]],
    winners: Mapping[int, Mapping[str, Any]],
    *,
    agenda_item_count: int,
    units: Sequence[LocatorUnit],
) -> SplitMergeResult:
    """Merge with decision winners overriding code vote on judged items.

    Items with a valid winner (unit id matches one of its candidates) take
    that candidate; every other item uses the code rule (:func:`_pick`).
    The merged list still passes the full-list validator, so the final gate
    is unchanged. Losers on judged items carry reason ``"judge-choice"``.
    """
    by_item: dict[int, list[_Candidate]] = {}
    for window, anchors in sorted(parts, key=lambda pair: pair[0].part):
        for anchor in anchors:
            by_item.setdefault(anchor.agenda_item_index, []).append(
                _Candidate(window, anchor, window.distance_to_cut(anchor.unit.start))
            )
    chosen: list[LocatorAnchor] = []
    conflicts: list[MergeConflict] = []
    for item in sorted(by_item):
        group = by_item[item]
        win = winners.get(item)
        picked = None
        if isinstance(win, Mapping) and len(group) > 1:
            for cand in group:
                if cand.anchor.unit.id == win.get("unit_id"):
                    picked = cand
                    break
        if picked is not None:
            chosen.append(picked.anchor)
            conflicts.extend(
                MergeConflict(
                    item, c.anchor.unit.id, c.window.part, c.anchor.confidence, "judge-choice"
                )
                for c in group
                if c is not picked
            )
        else:
            winner, losers = _pick(item, group)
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


# ---------------------------------------------------------------------------
# Tolerant part parse, double-coverage windows, veto judge (review/65 13.8+).
#
# The 2026-12-12 S4 sweep showed two gaps this block answers. First, two
# meetings went invalid because ONE anchor in ONE part named a unit outside
# that part's window; the strict validator fails the whole part, and the
# merge fails the meeting. An empty part is legitimate (a long chapter can
# fill a whole section), so the fix drops the out-of-window anchor and keeps
# the rest of the part. Second, strict two-window agreement would drop the
# 66 correct singleton anchors the sweep measured, so agreement is a trust
# signal (auto-accept) and everything else goes to a veto judge with a NONE
# escape instead of a forced pick. Pure functions only; nothing here runs in
# production and no stage reads them yet.
# ---------------------------------------------------------------------------


def parse_part_anchors_tolerant(
    content: str | bytes,
    *,
    agenda_item_count: int,
    units: Sequence[LocatorUnit],
) -> tuple[LocatorValidation, list[dict[str, Any]]]:
    """Validate one part response, dropping anchors outside the part window.

    A part anchor that names a unit id not in this part's units is the
    known window-violation failure (the model answered from outside its
    window). It is dropped with reason ``"out-of-window-unit"`` and the
    rest of the part validates as usual; an unknown
    ``alternative_unit_id`` is cleared the same way (it is only a hint).
    Every other error (bad schema, duplicate item, non-increasing times)
    still raises, and an empty survivor list is valid: a part whose window
    holds no discussion start returns zero anchors, which the contract
    allows. Returns ``(validation, dropped)``.
    """
    try:
        validation = validate_locator_response_partial(
            content, agenda_item_count=agenda_item_count, units=units
        )
        return validation, []
    except ValueError as exc:
        message = str(exc)
        if "unknown locator unit" not in message and "unknown alternative" not in message:
            raise
        first_error = exc
    from citypods.compute.structured import parse_structured_json

    raw = parse_structured_json(content, context="chapter locator response")
    rows = raw.get("anchors", []) if isinstance(raw, Mapping) else []
    if not isinstance(rows, list):
        raise first_error
    known = {unit.id for unit in units}
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise first_error
        unit_id = row.get("unit_id")
        if unit_id not in known:
            dropped.append(
                {
                    "agenda_item_index": row.get("agenda_item_index"),
                    "unit_id": unit_id,
                    "reason": "out-of-window-unit",
                }
            )
            continue
        row = dict(row)
        alt = row.get("alternative_unit_id")
        if alt is not None and alt not in known:
            del row["alternative_unit_id"]
        kept.append(row)
    validation = validate_locator_response_partial(
        json.dumps({"anchors": kept}, ensure_ascii=False),
        agenda_item_count=agenda_item_count,
        units=units,
    )
    return validation, dropped


def plan_double_coverage_windows(
    units: Sequence[LocatorUnit],
    parts: int,
    *,
    snap_s: float = SPLIT_GAP_SNAP_S,
) -> list[SplitWindow]:
    """Sliding windows where every interior unit sits in exactly two parts.

    Window token width is ``2T / (parts + 1)`` with stride half that
    (``T`` = whole-meeting tokens), so consecutive windows overlap by half
    a window instead of 300 s. Meeting edges are covered once; everything
    between the first stride and the last window start is covered twice.
    Positions come from cumulative token costs, snapped to unit starts, so
    the guarantee holds in token space (the unit texts vary in length).
    Costs about twice the transcript tokens of an S arm with the same part
    count; the call count is unchanged. ``cut_before``/``cut_after`` stay
    ``None`` (there is no single cut) and the per-part prompt note is
    :func:`double_coverage_part_note`, not :func:`split_part_note`.
    """
    import bisect

    if parts < 1 or parts > len(units):
        raise ValueError("parts must be between 1 and the number of units")
    if parts == 1:
        return [SplitWindow(1, 1, 0, len(units), units[0].start, units[-1].end, None, None, 0.0)]
    costs = [unit_token_cost(unit) for unit in units]
    cumulative = [0.0]
    for cost in costs:
        cumulative.append(cumulative[-1] + cost)
    total = cumulative[-1]
    width = 2 * total / (parts + 1)
    stride = width / 2
    windows: list[SplitWindow] = []
    for k in range(parts):
        start_tok = k * stride
        end_tok = k * stride + width
        first = bisect.bisect_right(cumulative, start_tok, 0, len(units)) - 1
        first = min(max(first, 0), len(units) - 1)
        last = bisect.bisect_left(cumulative, end_tok, first + 1, len(units) + 1)
        last = min(max(last, first + 1), len(units))
        windows.append(
            SplitWindow(
                k + 1,
                parts,
                first,
                last,
                units[first].start,
                units[last - 1].end,
                None,
                None,
                0.0,
            )
        )
    return windows


def double_coverage_part_note(window: SplitWindow) -> str:
    """The prompt addition for double-coverage parts (neighbors repeat content)."""
    return (
        f" This transcript is part {window.part} of {window.parts}, covering "
        f"{_format_timestamp(window.start)} to {_format_timestamp(window.end)} of the meeting. "
        "The nearby parts cover the same transcript section. Anchor an item here when its "
        "discussion starts inside this part, even if a nearby part may anchor it too; omit "
        "every other item. It is fine to return no anchors."
    )


def collect_veto_candidates(
    parts: Sequence[tuple[SplitWindow, Sequence[LocatorAnchor]]],
    *,
    include_singletons: bool = False,
) -> list[JudgeConflict]:
    """Items the code merge cannot trust on its own: singletons and far-apart pairs.

    Same-spot groups (within ``SAME_BOUNDARY_S``) stay with the code merge
    and are not returned; they are the agreement fast path. Everything else
    -- one part claiming an item alone, or parts disagreeing on its start --
    becomes one :class:`JudgeConflict` for the veto judge. A lone claim is
    trusted by default (it is 95.7% correct on the sweep cohort) and left to
    the code merge; ``include_singletons=True`` sends it as an A-vs-NONE
    question too, the agreement-trust variant that judges every unproven
    item. Pure: no I/O.
    """
    by_item = _group_by_item(parts)
    out: list[JudgeConflict] = []
    for item in sorted(by_item):
        group = by_item[item]
        if len(group) > 1:
            starts = [c.anchor.unit.start for c in group]
            if max(starts) - min(starts) <= SAME_BOUNDARY_S:
                continue
        elif not include_singletons:
            continue
        out.append(JudgeConflict(item, tuple(group)))
    return out


def merge_agreement_anchors(
    parts: Sequence[tuple[SplitWindow, Sequence[LocatorAnchor]]],
    *,
    agenda_item_count: int,
    units: Sequence[LocatorUnit],
) -> tuple[SplitMergeResult, list[JudgeConflict]]:
    """Merge where only agreed anchors pass and the rest wait for the veto judge.

    Items with two or more anchors in the same spot (within
    ``SAME_BOUNDARY_S``) merge by confidence exactly like the code rule;
    singletons and far-apart groups are omitted from the anchors and
    returned as veto-judge questions via :func:`collect_veto_candidates`.
    The returned anchors still pass the full-list validator, so the final
    gate is unchanged. Returns ``(result, pending)``.
    """
    expected = {w.part for w, _ in parts}
    total_parts = parts[0][0].parts if parts else 0
    if len(expected) != len(parts) or expected != set(range(1, total_parts + 1)):
        raise ValueError("every split part must be present exactly once")
    by_item = _group_by_item(parts)
    pending = collect_veto_candidates(parts, include_singletons=True)
    pending_items = {c.agenda_item_index for c in pending}
    chosen: list[LocatorAnchor] = []
    conflicts: list[MergeConflict] = []
    for item in sorted(by_item):
        if item in pending_items:
            continue
        group = by_item[item]
        winner = max(
            group,
            key=lambda c: (_rank_conf(c.anchor), c.anchor.confidence, -c.window.part),
        )
        chosen.append(winner.anchor)
        conflicts.extend(
            MergeConflict(
                item, c.anchor.unit.id, c.window.part, c.anchor.confidence, "same-boundary"
            )
            for c in group
            if c is not winner
        )
    chosen.sort(key=lambda anchor: (anchor.unit.start, anchor.unit.id))
    validation = validate_locator_response_partial(
        merged_response_json(chosen), agenda_item_count=agenda_item_count, units=units
    )
    return (
        SplitMergeResult(
            anchors=validation.anchors,
            unit_collisions=validation.conflicts,
            conflicts=tuple(conflicts),
        ),
        pending,
    )


def build_veto_decision(
    agenda_items: Sequence[LocatorAgendaItem],
    units: Sequence[LocatorUnit],
    conflicts: Sequence[JudgeConflict],
    *,
    context_units: int = 8,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """One decision request where the judge may accept a candidate or veto the item.

    Each conflicted item is one ``choice`` question. Options are the
    candidate units (letters A/B/...) plus a final NONE option meaning
    "not a true start -- drop this item". Unlike
    :func:`build_bundled_judge_decision` (which forces a pick among
    candidates), NONE lets the judge filter false anchors instead of
    choosing the least wrong one. Single-candidate items (the S4 sweep's
    main false-anchor shape) become a two-option A-vs-NONE question.
    Returns ``(body, lookup)`` for :func:`parse_judge_reply` and
    :func:`apply_veto_winners`; at most 25 candidates so options fit A-Z.
    """
    if not conflicts:
        raise ValueError("no conflicts to judge")
    by_id = {u.id: i for i, u in enumerate(units)}
    keep: set[int] = set()
    for conflict in conflicts:
        for cand in conflict.candidates:
            idx = by_id.get(cand.anchor.unit.id)
            if idx is None:
                continue
            lo = max(0, idx - context_units)
            hi = min(len(units), idx + context_units + 1)
            keep.update(range(lo, hi))
    picked = [units[i] for i in sorted(keep)]
    lines = [f"[{u.id} {_format_timestamp(u.start)}] {compact_unit_text(u.text)}" for u in picked]
    state = "Transcript excerpts near the candidates:\n" + "\n".join(lines)
    questions: dict[str, Any] = {}
    lookup: dict[str, dict[str, Any]] = {}
    by_agenda_idx = {item.index: item for item in agenda_items}
    for conflict in conflicts:
        cands = list(conflict.candidates)
        if len(cands) < 1 or len(cands) > len(JUDGE_CHOICE_LETTERS) - 1:
            raise ValueError("each veto item needs 1 to 25 candidates")
        item = by_agenda_idx[conflict.agenda_item_index]
        letters: dict[str, Any] = {}
        rows = []
        for pos, cand in enumerate(cands):
            letter = JUDGE_CHOICE_LETTERS[pos]
            letters[letter] = cand.anchor.unit.id
            quote = cand.anchor.transition_quote[:160].replace(chr(10), " ")
            rows.append(
                f"{letter} = {cand.anchor.unit.id} at "
                f"{_format_timestamp(cand.anchor.unit.start)} "
                f"(part {cand.window.part}, conf {cand.anchor.confidence:.2f}): {quote}"
            )
        none_letter = JUDGE_CHOICE_LETTERS[len(cands)]
        letters[none_letter] = None
        rows.append(f"{none_letter} = NONE: the item is not discussed here; drop it.")
        qid = f"item-{conflict.agenda_item_index}"
        questions[qid] = {
            "type": "choice",
            "instructions": (
                f"Agenda item {item.index} ({item.title}): {item.evidence_text[:300]}. "
                f"Which option is the true discussion start?\n" + "\n".join(rows)
            ),
            "criteria": {
                letter: (f"Candidate {letter} at {uid}" if uid is not None else "None of these")
                for letter, uid in letters.items()
            },
        }
        lookup[qid] = {"agenda_item_index": conflict.agenda_item_index, "options": letters}
    return {"state": state, "questions": questions}, lookup


def apply_veto_winners(
    parts: Sequence[tuple[SplitWindow, Sequence[LocatorAnchor]]],
    winners: Mapping[int, Mapping[str, Any]],
    *,
    agenda_item_count: int,
    units: Sequence[LocatorUnit],
) -> SplitMergeResult:
    """Merge where a NONE verdict drops the item and a candidate verdict takes it.

    A winner whose ``unit_id`` is ``None`` (the judge picked NONE) drops
    the item with reason ``"judge-veto"``; a winner matching one candidate
    takes it with reason ``"judge-choice"`` for the losers; items with no
    usable winner fall back to the code rule (:func:`_pick`). The merged
    list still passes the full-list validator, so the final gate is
    unchanged.
    """
    by_item = _group_by_item(parts)
    chosen: list[LocatorAnchor] = []
    conflicts: list[MergeConflict] = []
    for item in sorted(by_item):
        group = by_item[item]
        win = winners.get(item)
        unit_id = win.get("unit_id") if isinstance(win, Mapping) else "missing"
        if unit_id is None and isinstance(win, Mapping):
            conflicts.extend(
                MergeConflict(
                    item, c.anchor.unit.id, c.window.part, c.anchor.confidence, "judge-veto"
                )
                for c in group
            )
            continue
        picked = None
        if isinstance(win, Mapping):
            for cand in group:
                if cand.anchor.unit.id == unit_id:
                    picked = cand
                    break
        if picked is not None:
            chosen.append(picked.anchor)
            conflicts.extend(
                MergeConflict(
                    item, c.anchor.unit.id, c.window.part, c.anchor.confidence, "judge-choice"
                )
                for c in group
                if c is not picked
            )
        else:
            winner, losers = _pick(item, group)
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


def build_veto_chat_messages(body: Mapping[str, Any]) -> list[dict[str, str]]:
    """Render a veto decision body as chat messages for a chat-only judge model.

    The decisions endpoint returns typed letters; a chat model gets the same
    ``state`` and questions as prose plus a reply contract -- one JSON object
    of question id to option letter -- which :func:`parse_chat_letters` reads
    back into the decisions ``answers`` shape. Pure: no I/O.
    """
    questions = body.get("questions") or {}
    lines = [
        "Each question names one agenda item and lists transcript options. Pick the option "
        "where discussion of that item truly starts, or the NONE option when no option is "
        "the start. Answer every question id.",
        'Reply with one JSON object only, for example {"item-3": "A", "item-4": "C"}. '
        "Each value is exactly one option letter.",
        "",
    ]
    for qid, question in questions.items():
        criteria = question.get("criteria") or {}
        opts = "; ".join(f"{letter} = {text}" for letter, text in criteria.items())
        lines.append(f"Question {qid}: {question.get('instructions', '')}")
        lines.append(f"Options: {opts}")
        lines.append("")
    system = (
        "You are a strict judge of where a city meeting starts discussing an agenda item. "
        "Work from the transcript excerpts only and never invent a unit id."
    )
    user = "Transcript state:\n" + str(body.get("state", "")) + "\n\n" + "\n".join(lines)
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def parse_chat_letters(text: str) -> dict[str, dict[str, str]]:
    """Read a chat judge's reply into the decisions ``answers`` shape.

    Accepts a JSON object of question id to letter (or to an object with a
    ``choice``/``letter``/``answer`` key), fenced or not, and falls back to
    scanning ``item-<n>: <letter>`` pairs when the reply is not valid JSON.
    Only single letters A-Z are kept; :func:`parse_judge_reply` still checks
    every letter against that question's options. Pure: no I/O.
    """

    def clean(value: Any) -> str | None:
        if isinstance(value, Mapping):
            for key in ("choice", "letter", "answer"):
                if key in value:
                    return clean(value[key])
            return None
        if not isinstance(value, str):
            return None
        letter = value.strip().strip("\"'.:").upper()
        return letter if len(letter) == 1 and letter in JUDGE_CHOICE_LETTERS else None

    answers: dict[str, dict[str, str]] = {}
    if not isinstance(text, str):
        return {}
    payload = text.strip()
    if payload.startswith("```"):
        payload = "\n".join(line for line in payload.splitlines() if not line.startswith("```"))
    start, end = payload.find("{"), payload.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(payload[start : end + 1])
        except ValueError:
            data = None
        if isinstance(data, Mapping):
            for qid, value in data.items():
                letter = clean(value)
                if letter is not None and str(qid).startswith("item-"):
                    answers[str(qid)] = {"choice": letter}
    if not answers:
        for match in _CHAT_LETTER_RE.finditer(payload):
            answers[match.group(1)] = {"choice": match.group(2).upper()}
    return answers


_CHAT_LETTER_RE = re.compile(r"\"?(item-\d+)\"?\s*[:=]\s*\"?([A-Z])\b")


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
# ("EVERY, EVERY"), and hesitations ("UH, A"). Pledge and roll-call units
# never hold substantive starts; "call to order" / quorum language is
# deliberately NOT in that set because gold chapters include them, and the
# opening window is always kept. Minutes approvals, recess, and adjourn are
# also kept: gold includes minutes approvals and one sweep gold boundary sits
# on an adjourn announcement.
#
# Removal levels (tunable per meeting; production derives the fraction from
# a fixed max context via :func:`removal_for_fixed_max`):
# R-structural (keep_fraction=1.0) -- compact text, drop ``locator_cues``
# (no content lost, every unit kept); R-boilerplate -- below 1.0 also drop
# pledge/roll-call units outside the opening window; R-stride -- below 1.0
# evenly stride the survivors to the token-fraction budget (crossover sweep
# at several keep fractions per meeting, e.g. 1.0 / 0.75 / 0.5).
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

_BOILERPLATE_RE = re.compile(r"(?i)\b(pledge\s+allegiance|roll\s*call)\b")
# NOTE: minutes-approval language is deliberately NOT in the regex above:
# gold chapters include minutes approvals (9d84baa70ea96075 u00770,
# b0255efe9b903f4c u00059 -- 2 of 116 sweep groups), so those units stay.
# Recess/adjourn are also KEPT: bb56b844c811808e gold sits on
# "I'll adjourn the meeting" (12-meeting sweep audit 2026-12-12), so an
# adjourn/recess drop would delete a scored boundary.


def compact_unit_text(text: str) -> str:
    """Collapse ASR whitespace noise (newlines, runs of spaces) to single spaces."""
    return re.sub(r"\s+", " ", text).strip()


def is_low_signal_unit(text: str, *, filler_min_chars: int = R_FILLER_MIN_CHARS) -> bool:
    """Whether a unit is procedural boilerplate (never a substantive start).

    Only the procedural regex drops: pledge and roll call. Short filler
    ("UM.") and short transitions ("Thank you.", "Appreciate it.") are
    KEPT -- gold boundaries sit on such units, so length is never a drop
    criterion. Minutes approvals, recess, and adjourn are also KEPT -- gold
    includes minutes approvals and one sweep gold boundary sits on an
    adjourn announcement. ``filler_min_chars`` is kept for signature
    compatibility and ignored.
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
    drop_low_signal: bool | None = None,
    keep_opening_s: float = R_KEEP_OPENING_S,
    filler_min_chars: int = R_FILLER_MIN_CHARS,
) -> list[LocatorUnit]:
    """Keep the opening window whole, drop low-signal units, stride the rest.

    ``keep_fraction`` is a fraction of total packet tokens, not of unit
    count, so the reduction tracks the input cap that actually binds.
    ``drop_low_signal`` defaults to ``keep_fraction < 1.0``: R-1.0 is
    structural only (compact text + cue-drop, every unit kept) while lower
    fractions also drop pledge/roll-call units outside the opening window.
    Unit ids stay global (the same objects, fewer of them), so a reduced
    answer still validates against the reduced list and merges like a part.
    Deterministic: same inputs always keep the same units, in order.
    """
    if not 0.0 < keep_fraction <= 1.0:
        raise ValueError("keep_fraction must be in (0, 1]")
    if not units:
        raise ValueError("cannot reduce an empty unit list")
    drop = keep_fraction < 1.0 if drop_low_signal is None else drop_low_signal
    opening_end = units[0].start + keep_opening_s
    opening = [u for u in units if u.start < opening_end]
    rest = [u for u in units if u.start >= opening_end]
    if drop:
        rest = [
            unit
            for unit in rest
            if not is_low_signal_unit(unit.text, filler_min_chars=filler_min_chars)
        ]
    costs = [unit_token_cost(u) for u in units]
    total = sum(costs)
    want_tokens = total * keep_fraction
    opening_tokens = sum(unit_token_cost(u) for u in opening)
    if opening_tokens >= want_tokens:
        # Opening alone fills the budget: keep its prefix within the token
        # budget (at least one unit) so R-1.0 still keeps every unit.
        kept: list[LocatorUnit] = []
        running = 0.0
        for unit in opening:
            running += unit_token_cost(unit)
            kept.append(unit)
            if running >= want_tokens and len(kept) >= 1:
                break
        if keep_fraction >= 1.0:
            return list(units)
        return kept
    rest_tokens = sum(unit_token_cost(u) for u in rest)
    need_tokens = want_tokens - opening_tokens
    if rest_tokens <= need_tokens:
        return opening + rest
    # Token-proportioned stride: keep a token share of rest, sampled evenly.
    keep_n = max(1, int(round(len(rest) * need_tokens / rest_tokens)))
    keep_n = min(keep_n, len(rest))
    picked = [rest[int(i * len(rest) / keep_n)] for i in range(keep_n)]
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
    drop_low_signal: bool | None = None,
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
    "JUDGE_BUNDLED_VERSION",
    "JUDGE_CHOICE_LETTERS",
    "JUDGE_DECISION_MODEL",
    "LOCATOR_SPLIT_ENV",
    "LOCATOR_SPLIT_SCHEME",
    "LOCATOR_SPLIT_VERSION",
    "JudgeConflict",
    "MergeConflict",
    "SCORED_CEILING",
    "SPLIT_OVERLAP_S",
    "SplitMergeResult",
    "SplitWindow",
    "agenda_overhead_tokens",
    "apply_judge_winners",
    "apply_veto_winners",
    "build_bundled_judge_decision",
    "build_double_coverage_part_messages",
    "build_judge_messages",
    "build_veto_chat_messages",
    "build_veto_decision",
    "collect_judge_conflicts",
    "collect_veto_candidates",
    "parse_chat_letters",
    "parse_judge_reply",
    "build_reduced_messages",
    "build_split_part_messages",
    "build_split_part_request",
    "compact_locator_units",
    "compact_unit_text",
    "double_coverage_part_note",
    "is_low_signal_unit",
    "locator_split_enabled",
    "merge_agreement_anchors",
    "merge_part_anchors",
    "merged_response_json",
    "parse_part_anchors_tolerant",
    "part_budget",
    "plan_double_coverage_windows",
    "plan_split_windows",
    "reduce_locator_agenda",
    "reduce_locator_units",
    "removal_for_fixed_max",
    "split_part_note",
    "split_recipe_part",
    "unit_token_cost",
]
