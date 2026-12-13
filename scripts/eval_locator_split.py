#!/usr/bin/env python
"""Offline evaluation harness for the locator time-window split (GH#2651, review/65 section 8).

NO provider call is made here, and none is authorised: running the arms against MiniMax needs the
maintainer's quota approval (about 60 to 72 calls). This module supplies what that run needs and
everything after it, all pure and unit-tested on synthetic data:

* ``arm_requests`` -- the request messages for arm U (unsplit), S2, S3 and S2-600 for one meeting,
  built with the production split functions (the calls the live run would send).
*     ``merge_arm_responses`` -- raw per-part response text to a merged result, or an invalid
    result when a part is missing or strictly invalid. Out-of-window unit ids are dropped
    from their part (tolerant parse) and an empty part is valid: no anchors never means a
    missing part.
* ``score`` / ``render_report`` -- joint recall at 60 s tolerance (one-to-one, item plus time),
  the seam subset, false anchors, validity, the paired meeting-cluster bootstrap against arm U,
  and the section 8 pass bar.

Frozen-data format (``--results``): ``{"gold": {meeting: {item_index: start_seconds}}, "arms":
{arm: {meeting: {"valid": bool, "anchors": {item: start}, "parts": [{"part": 1, "start": s,
"end": e, "anchors": {item: start}}], "cuts": [seconds]}}}}``. Score-only; offline.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from citypods.chapter_locator import (
    LocatorAgendaItem,
    LocatorUnit,
    _locator_messages,
)
from citypods.chapter_locator_split import (
    SplitWindow,
    build_double_coverage_part_messages,
    build_split_part_messages,
    merge_part_anchors,
    parse_part_anchors_tolerant,
    plan_double_coverage_windows,
    plan_fixed_windows,
)

TOLERANCE_S = 60.0
SEAM_S = 150.0
ARMS: dict[str, tuple[int, float]] = {  # arm -> (parts, overlap_s)
    "U": (1, 300.0),
    "S2": (2, 300.0),
    "S3": (3, 300.0),
    "S2-600": (2, 600.0),
    "S4": (4, 300.0),
    "S4-600": (4, 600.0),
    "D4": (4, 0.0),
}
DOUBLE_COVERAGE_ARMS = {"D4"}
# Pass bar (review/65 section 8).
MAX_POINT_DROP = 3.0
MAX_LOWER_DROP = 10.0
MIN_SEAM_RECALL = 80.0
MAX_SEAM_GAP = 10.0
MAX_FALSE_ANCHOR_EXCESS = 5.0


def arm_windows(units: Sequence[LocatorUnit], arm: str) -> list[SplitWindow]:
    parts, overlap = ARMS[arm]
    if arm in DOUBLE_COVERAGE_ARMS:
        return plan_double_coverage_windows(units, parts)
    return plan_fixed_windows(units, parts, overlap_s=overlap)


def arm_requests(
    agenda: Sequence[LocatorAgendaItem], units: Sequence[LocatorUnit], arm: str
) -> list[tuple[SplitWindow, tuple[dict[str, str], ...]]]:
    """The messages a live run would send for ``arm`` (nothing is sent)."""
    windows = arm_windows(units, arm)
    if len(windows) == 1:  # arm U: the plain baseline request, no part note
        return [(windows[0], _locator_messages(agenda, units))]
    if arm in DOUBLE_COVERAGE_ARMS:
        return [(w, build_double_coverage_part_messages(agenda, units, w)) for w in windows]
    return [(w, build_split_part_messages(agenda, units, w)) for w in windows]


@dataclass(frozen=True)
class ArmMeeting:
    valid: bool
    anchors: dict[int, float]
    parts: tuple[dict[str, Any], ...] = ()
    cuts: tuple[float, ...] = ()


def merge_arm_responses(
    agenda_count: int,
    units: Sequence[LocatorUnit],
    windows: Sequence[SplitWindow],
    responses: Sequence[str | None],
) -> ArmMeeting:
    """Validate each part against its own units (tolerantly), then merge.

    A part anchor that names a unit outside its window is dropped and the
    rest of the part stands; a part with no surviving anchors is valid and
    empty (a long chapter can fill a whole section, so no anchors is not a
    failure). Only a missing response or a strict error (bad schema,
    duplicate item, non-increasing times) makes the meeting invalid."""
    if len(responses) != len(windows):
        raise ValueError("one response (or None) per window")
    cuts = tuple(w.cut_after for w in windows if w.cut_after is not None)
    validated = []
    part_rows: list[dict[str, Any]] = []
    for window, text in zip(windows, responses, strict=True):
        if text is None:
            return ArmMeeting(False, {}, tuple(part_rows), cuts)
        try:
            result, dropped = parse_part_anchors_tolerant(
                text, agenda_item_count=agenda_count, units=window.units(units)
            )
        except ValueError:
            return ArmMeeting(False, {}, tuple(part_rows), cuts)
        validated.append((window, result.anchors))
        part_rows.append(
            {
                "part": window.part,
                "start": window.start,
                "end": window.end,
                "anchors": {a.agenda_item_index: a.unit.start for a in result.anchors},
                "dropped": [d["unit_id"] for d in dropped],
            }
        )
    if len(windows) == 1:
        anchors = {a.agenda_item_index: a.unit.start for a in validated[0][1]}
        return ArmMeeting(True, anchors, tuple(part_rows), cuts)
    try:
        merged = merge_part_anchors(validated, agenda_item_count=agenda_count, units=units)
    except ValueError:
        return ArmMeeting(False, {}, tuple(part_rows), cuts)
    anchors = {a.agenda_item_index: a.unit.start for a in merged.anchors}
    return ArmMeeting(True, anchors, tuple(part_rows), cuts)


def _matched(gold: Mapping[int, float], pred: Mapping[int, float]) -> set[int]:
    """Items whose predicted start is within tolerance of gold (item key makes it one-to-one)."""
    return {
        item
        for item, start in gold.items()
        if item in pred and abs(pred[item] - start) <= TOLERANCE_S
    }


def _pct(num: int, den: int) -> float | None:
    return None if den == 0 else 100.0 * num / den


def arm_stats(gold: Mapping[str, Mapping[int, float]], arm: Mapping[str, ArmMeeting]) -> dict:
    """Per-arm totals. Invalid meetings count as unknown, so their cases are misses (a lower
    bound), reported with the validity count."""
    cases = hits = seam_cases = seam_hits = 0
    false_anchors = part_anchors = wrong_item = matched_anchors = 0
    valid = 0
    for meeting, targets in gold.items():
        result = arm.get(meeting)
        cases += len(targets)
        if result is None or not result.valid:
            seam_cases += sum(1 for s in targets.values() if _near_cut(s, result))
            continue
        valid += 1
        hit = _matched(targets, result.anchors)
        hits += len(hit)
        for item, start in targets.items():
            if _near_cut(start, result):
                seam_cases += 1
                seam_hits += item in hit
        for part in result.parts:
            for item in part["anchors"]:
                part_anchors += 1
                gold_start = targets.get(item)
                if gold_start is not None and not part["start"] <= gold_start <= part["end"]:
                    false_anchors += 1
        for item, start in result.anchors.items():
            gold_start = targets.get(item)
            if gold_start is None or abs(gold_start - start) > TOLERANCE_S:
                wrong_item += 1
            matched_anchors += 1
    return {
        "meetings": len(gold),
        "valid_meetings": valid,
        "cases": cases,
        "hits": hits,
        "recall": _pct(hits, cases),
        "seam_cases": seam_cases,
        "seam_recall": _pct(seam_hits, seam_cases),
        "non_seam_recall": _pct(hits - seam_hits, cases - seam_cases),
        "false_anchors": false_anchors,
        "part_anchors": part_anchors,
        "false_anchor_rate": _pct(false_anchors, part_anchors),
        "wrong_anchor_rate": _pct(wrong_item, matched_anchors),
    }


def _near_cut(start: float, result: ArmMeeting | None) -> bool:
    return result is not None and any(abs(start - cut) <= SEAM_S for cut in result.cuts)


def paired_bootstrap(
    gold: Mapping[str, Mapping[int, float]],
    split: Mapping[str, ArmMeeting],
    base: Mapping[str, ArmMeeting],
    *,
    draws: int = 2000,
    seed: int = 20261129,
) -> dict[str, float | None]:
    """Joint recall difference (split minus unsplit, percentage points), resampling meetings."""
    rows = []
    for meeting, targets in gold.items():
        s, b = split.get(meeting), base.get(meeting)
        rows.append(
            (
                len(targets),
                len(_matched(targets, s.anchors)) if s and s.valid else 0,
                len(_matched(targets, b.anchors)) if b and b.valid else 0,
            )
        )
    total = sum(r[0] for r in rows)
    if not rows or total == 0:
        return {"diff": None, "low": None, "high": None}
    point = 100.0 * (sum(r[1] for r in rows) - sum(r[2] for r in rows)) / total
    rng = random.Random(seed)
    diffs = []
    for _ in range(draws):
        sample = [rows[rng.randrange(len(rows))] for _ in rows]
        n = sum(r[0] for r in sample)
        if n:
            diffs.append(100.0 * (sum(r[1] for r in sample) - sum(r[2] for r in sample)) / n)
    diffs.sort()
    return {
        "diff": point,
        "low": diffs[int(0.025 * (len(diffs) - 1))],
        "high": diffs[int(0.975 * (len(diffs) - 1))],
    }


def pass_bar(arm: str, stats: Mapping, base: Mapping, boot: Mapping) -> dict[str, bool | None]:
    """The four measurable criteria (5, the human spot check, is not computable here)."""

    def le(value, limit):
        return None if value is None else value <= limit

    seam, non_seam = stats["seam_recall"], stats["non_seam_recall"]
    far = stats["false_anchor_rate"]
    return {
        "1_validity_all": stats["valid_meetings"] == stats["meetings"],
        "2_non_inferior": (
            None
            if boot["diff"] is None
            else boot["diff"] >= -MAX_POINT_DROP and boot["low"] >= -MAX_LOWER_DROP
        ),
        "3_seam": (
            None
            if seam is None
            else seam >= MIN_SEAM_RECALL and (non_seam is None or non_seam - seam <= MAX_SEAM_GAP)
        ),
        "4_false_anchor": (
            None
            if far is None or base["wrong_anchor_rate"] is None
            else far - base["wrong_anchor_rate"] <= MAX_FALSE_ANCHOR_EXCESS
        ),
    }


def score(data: Mapping[str, Any]) -> dict[str, Any]:
    gold = {m: {int(i): float(s) for i, s in t.items()} for m, t in data["gold"].items()}
    arms = {
        name: {
            m: ArmMeeting(
                bool(r["valid"]),
                {int(i): float(s) for i, s in (r.get("anchors") or {}).items()},
                tuple(
                    {
                        **p,
                        "anchors": {int(i): float(s) for i, s in p["anchors"].items()},
                    }
                    for p in r.get("parts") or ()
                ),
                tuple(float(c) for c in r.get("cuts") or ()),
            )
            for m, r in meetings.items()
        }
        for name, meetings in data["arms"].items()
    }
    if "U" not in arms:
        raise ValueError("arm U (unsplit baseline) is required")
    out: dict[str, Any] = {"arms": {}}
    base_stats = arm_stats(gold, arms["U"])
    for name, meetings in arms.items():
        stats = arm_stats(gold, meetings)
        entry: dict[str, Any] = {"stats": stats}
        if name != "U":
            boot = paired_bootstrap(gold, meetings, arms["U"])
            entry["vs_U"] = boot
            entry["pass_bar"] = pass_bar(name, stats, base_stats, boot)
        out["arms"][name] = entry
    return out


def render_report(result: Mapping[str, Any]) -> str:
    lines = [
        "# Locator split evaluation (review/65 section 8)",
        "",
        "Scored offline from frozen results. Criterion 5 (human spot check on real over-cap "
        "packets) is not computed here.",
        "",
    ]
    for name, entry in result["arms"].items():
        s = entry["stats"]
        fmt = lambda v: "n/a" if v is None else f"{v:.1f}"  # noqa: E731
        lines.append(
            f"- {name}: valid {s['valid_meetings']}/{s['meetings']}, recall {fmt(s['recall'])}% "
            f"({s['hits']}/{s['cases']}), seam {fmt(s['seam_recall'])}% of {s['seam_cases']}, "
            f"false-anchor {fmt(s['false_anchor_rate'])}%, "
            f"wrong-anchor {fmt(s['wrong_anchor_rate'])}%"
        )
        if "vs_U" in entry:
            b = entry["vs_U"]
            lines.append(
                f"  - vs U: {fmt(b['diff'])} pts (95% {fmt(b['low'])} to {fmt(b['high'])}); "
                f"pass bar {entry['pass_bar']}"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--results", type=Path, required=True, help="frozen results JSON")
    parser.add_argument("--write", type=Path)
    args = parser.parse_args(argv)
    result = score(json.loads(args.results.read_text(encoding="utf-8")))
    report = render_report(result)
    if args.write:
        args.write.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
