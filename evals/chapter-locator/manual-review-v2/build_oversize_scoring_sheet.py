#!/usr/bin/env python3
"""Write a hand-scoring sheet for the over-cap split run (review/65 section 15).

Reads ``run_oversize_split.py`` output and prints, for every emitted anchor: the agenda item, the
predicted start, the nearest provider-published chapter, and the transcript text at the anchor, so
a reviewer can mark each line true or false without opening the meeting.

    python evals/chapter-locator/manual-review-v2/build_oversize_scoring_sheet.py \
        --results evals/chapter-locator/results/2026-12-12-oversize-split \
        --cache-dir /tmp/recount-cache --out /tmp/scoring-sheet.md
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from citypods.chapter_locator import build_locator_units

TOLERANCE_S = 60.0


def clock(seconds: float) -> str:
    total = int(round(seconds))
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def words_file(cache_dir: Path, uid: str) -> Path | None:
    """The cached transcript for one meeting (the fetch names it ``<key>__<file>``)."""
    for path in sorted(cache_dir.glob(f"*__{uid}-*.words.json")):
        return path
    for path in sorted(cache_dir.glob(f"*__{uid}*.words.json")):
        return path
    return None


def unit_index(units: list[Any], unit_id: str) -> int | None:
    """List position of a unit id; ids are one-based, so ``u00001`` is position 0."""
    if not (unit_id.startswith("u") and unit_id[1:].isdigit()):
        return None
    position = int(unit_id[1:]) - 1
    if 0 <= position < len(units) and units[position].id == unit_id:
        return position
    return None


def nearby_text(units: list[Any], index: int, span: int = 1) -> str:
    low = max(0, index - span)
    high = min(len(units), index + span + 1)
    return " ".join(unit.text.strip() for unit in units[low:high])[:420]


def nearest_chapter(chapters: list[dict[str, Any]], start: float) -> tuple[float, str]:
    if not chapters:
        return float("inf"), ""
    best = min(chapters, key=lambda chapter: abs(chapter["start"] - start))
    return abs(best["start"] - start), f"{clock(best['start'])} {best['title']}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, default=Path("/tmp/recount-cache"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    lines = ["# Over-cap split run: hand-scoring sheet\n"]
    lines.append(
        "Mark each anchor. 'Marker' is the time the model predicts for that agenda item — this is "
        "the value under test. A line is TRUE when the item's discussion really starts within "
        f"{int(TOLERANCE_S)} s of the marker. 'Nearest chapter' is the provider's own chapter "
        "nearest in time, with its own separate time, for reference only: the provider may publish "
        "no chapter for an item, and the nearest chapter can belong to another item.\n\n"
        "An **agenda row** counts through the parsed agenda list, 1 to the item count. The printed "
        "agenda starts a new number series in each section, so its own numbers repeat and none of "
        "them is unique.\n"
    )
    run = read_json(args.results / "run.json")
    for meeting in run["meetings"]:
        uid = meeting["uid"]
        meta = read_json(args.results / uid / "meeting.json")
        chapters = meta.get("provider_chapters") or []
        path = words_file(args.cache_dir, uid)
        units = []
        if path is not None:
            units, _source = build_locator_units(words_data=path.read_bytes(), vtt_data=None)
        titles = {row["index"]: row["title"] for row in meta["agenda"]}
        lines.append(f"\n## {meta['title']} (`{uid}`)\n")
        lines.append(
            f"{meta['served_duration_seconds'] / 3600:.1f} h, {meta['agenda_item_count']} agenda "
            f"items, {meta['input_estimate_tokens']:,} estimated tokens "
            f"(part budget {meta['part_budget']:,}, route cap {meta['route_cap']:,}), "
            f"{len(chapters)} published chapters.\n"
        )
        arms = []
        merged_path = args.results / uid / "split" / "merged.json"
        if merged_path.exists():
            arms.append(("split", read_json(merged_path)["anchors"]))
        single_path = args.results / uid / "single" / "anchors.json"
        if single_path.exists():
            arms.append(("single", read_json(single_path)["anchors"]))
        for arm, anchors in arms:
            lines.append(f"\n### {arm}: {len(anchors)} anchors\n")
            if not anchors:
                continue
            lines.append(
                "| # | verdict | agenda row | marker (item start) | nearest chapter | gap "
                "| transcript |\n"
                "|---|---|---|---|---|---|---|"
            )
            for number, anchor in enumerate(anchors, start=1):
                distance, chapter = nearest_chapter(chapters, anchor["start_seconds"])
                index = unit_index(units, anchor.get("unit_id") or "")
                text = ""
                if index is not None and index < len(units):
                    text = nearby_text(units, index).replace("\n", " ").replace("|", "/")
                lines.append(
                    f"| {number} |  | row {anchor['agenda_item_index'] + 1} of "
                    f"{meta['agenda_item_count']} — "
                    f"{titles.get(anchor['agenda_item_index'], '?')} | "
                    f"{clock(anchor['start_seconds'])} | {chapter or 'none'} | "
                    f"{'' if distance == float('inf') else f'{distance:.0f} s'} | {text} |"
                )
            in_tolerance = sum(
                1
                for anchor in anchors
                if nearest_chapter(chapters, anchor["start_seconds"])[0] <= TOLERANCE_S
            )
            lines.append(
                f"\nAutomatic reference check: {in_tolerance} of {len(anchors)} anchors land on a "
                f"published chapter start (within {int(TOLERANCE_S)} s). This is not a score: a "
                "published chapter at that time may belong to a different agenda item.\n"
            )
        conflicts_path = args.results / uid / "split" / "merged.json"
        if conflicts_path.exists():
            conflicts = read_json(conflicts_path)["conflicts"]
            if conflicts:
                lines.append(f"\nSplit merge disagreements set aside: {len(conflicts)}\n")
                for conflict in conflicts:
                    lines.append(
                        f"- agenda row {conflict['agenda_item_index'] + 1} part {conflict['part']} "
                        f"{conflict['unit_id']} conf {conflict['confidence']:.2f} "
                        f"({conflict['reason']})"
                    )
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
