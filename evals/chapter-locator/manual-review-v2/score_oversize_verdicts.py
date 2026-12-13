#!/usr/bin/env python3
"""Score the hand verdicts of the over-cap split run (review/65 section 15).

Reads ``verdicts.json`` from the review page and the anchors of
``run_oversize_split.py``, then reports, per arm and per meeting:

- how many anchors are scored, true, false and unsure;
- the correct share (true / judged) and the wrong share (false / judged);
- for the false anchors, how near the nearest published chapter start they sit, which separates
  "right time, wrong item" from "wrong time";
- which agenda items both arms anchor, and how the two verdicts compare there;
- how many of the items a reviewer confirmed with a true anchor each arm actually anchors
  (coverage), which the precision shares cannot show.

The page writes keys of the form ``<uid>:<arm>:<item>:<unit_id>``, where ``item`` is the
zero-based position in the parsed agenda list. This report names such a position an **agenda row**
and prints it one-based: the printed agenda starts a new number series in each section, so its own
numbers repeat and none of them is unique. A meeting without a single arm (the packet was over the
route cap) is reported as split only.

    python evals/chapter-locator/manual-review-v2/score_oversize_verdicts.py \
        --results evals/chapter-locator/results/2026-12-12-oversize-split
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

TOLERANCE_S = 60.0
VERDICTS = ("true", "false", "unsure")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def clock(seconds: float) -> str:
    total = int(round(seconds))
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def nearest_chapter(chapters: list[dict[str, Any]], start: float) -> float:
    if not chapters:
        return float("inf")
    return min(abs(chapter["start"] - start) for chapter in chapters)


def arm_file(results: Path, uid: str, arm: str) -> Path:
    return results / uid / ("split/merged.json" if arm == "split" else "single/anchors.json")


def count(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [row for row in rows if row["verdict"] in VERDICTS]
    judged = [row for row in scored if row["verdict"] != "unsure"]
    right = sum(1 for row in judged if row["verdict"] == "true")
    wrong = sum(1 for row in judged if row["verdict"] == "false")
    near = sum(1 for row in judged if row["verdict"] == "false" and row["distance"] <= TOLERANCE_S)
    far = sum(1 for row in judged if row["verdict"] == "false" and row["distance"] > TOLERANCE_S)
    return {
        "anchors": len(rows),
        "scored": len(scored),
        "unscored": len(rows) - len(scored),
        "right": right,
        "wrong": wrong,
        "unsure": len(scored) - len(judged),
        "near": near,
        "far": far,
        "correct_share": None if not judged else round(100.0 * right / len(judged), 1),
        "wrong_share": None if not judged else round(100.0 * wrong / len(judged), 1),
    }


def share(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def confirmed_times(per_arm: dict[str, list[dict[str, Any]]]) -> dict[int, list[float]]:
    """Agenda items a reviewer marked true, with the time of every anchor they marked true."""
    times: dict[int, list[float]] = {}
    for rows in per_arm.values():
        for row in rows:
            if row["verdict"] == "true":
                times.setdefault(row["item"], []).append(row["start"])
    return times


def coverage(rows: list[dict[str, Any]], times: dict[int, list[float]]) -> tuple[int, int]:
    """How many confirmed items an arm anchors within the tolerance, and how many are confirmed."""
    by_item: dict[int, list[float]] = {}
    for row in rows:
        by_item.setdefault(row["item"], []).append(row["start"])
    got = 0
    for item, starts in times.items():
        if any(
            abs(start - known) <= TOLERANCE_S for start in by_item.get(item, []) for known in starts
        ):
            got += 1
    return got, len(times)


def contradictions(times: dict[int, list[float]]) -> list[int]:
    """Items with two true anchors so far apart that both cannot sit in one tolerance window."""
    return sorted(
        item for item, starts in times.items() if max(starts) - min(starts) > 2 * TOLERANCE_S
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--verdicts", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    verdicts_path = args.verdicts or (args.results / "verdicts.json")
    verdicts = read_json(verdicts_path) if verdicts_path.exists() else {}
    run = read_json(args.results / "run.json")

    lines = ["# Over-cap split run: hand score\n"]
    lines.append(f"Verdicts: `{verdicts_path.name}`, {len(verdicts)} keys.\n")

    totals: dict[str, list[dict[str, Any]]] = {"split": [], "single": []}
    for meeting in run["meetings"]:
        uid = meeting["uid"]
        meta = read_json(args.results / uid / "meeting.json")
        chapters = meta.get("provider_chapters") or []
        labels = {row["index"]: row["title"] for row in meta.get("agenda") or []}
        lines.append(f"\n## {meta['title']} (`{uid}`)\n")
        lines.append(
            f"{float(meta['served_duration_seconds']) / 3600:.1f} h, "
            f"{meta['agenda_item_count']} agenda items, {len(chapters)} published chapters.\n"
        )
        per_arm: dict[str, list[dict[str, Any]]] = {}
        for arm in ("split", "single"):
            path = arm_file(args.results, uid, arm)
            if not path.exists():
                continue
            rows = []
            for anchor in read_json(path)["anchors"]:
                key = f"{uid}:{arm}:{anchor['agenda_item_index']}:{anchor['unit_id']}"
                rows.append(
                    {
                        "key": key,
                        "item": anchor["agenda_item_index"],
                        "start": anchor["start_seconds"],
                        "verdict": verdicts.get(key),
                        "distance": nearest_chapter(chapters, anchor["start_seconds"]),
                    }
                )
            per_arm[arm] = rows
            totals[arm].extend(rows)
            stats = count(rows)
            lines.append(
                f"- **{arm}**: {stats['scored']}/{stats['anchors']} scored, "
                f"{stats['right']} true, {stats['wrong']} false, {stats['unsure']} unsure, "
                f"{stats['unscored']} unscored. Correct {share(stats['correct_share'])}, "
                f"wrong {share(stats['wrong_share'])}."
            )
            if stats["wrong"]:
                lines.append(
                    f"  False anchors: {stats['near']} within {int(TOLERANCE_S)} s of a published "
                    f"chapter start (right time, wrong or unpublished item), {stats['far']} far "
                    "from every chapter (wrong time)."
                )
        if "split" in per_arm and "single" in per_arm:
            split_items = {row["item"]: row for row in per_arm["split"]}
            single_items = {row["item"]: row for row in per_arm["single"]}
            common = sorted(set(split_items) & set(single_items))
            if common:
                lines.append(
                    f"\nAgenda rows both arms anchor ({len(common)}): "
                    + ", ".join(f"{item + 1}" for item in common)
                    + "."
                )
                agree = [
                    item
                    for item in common
                    if split_items[item]["verdict"] in VERDICTS
                    and split_items[item]["verdict"] == single_items[item]["verdict"]
                ]
                lines.append(
                    f"Same verdict on {len(agree)} of them "
                    f"({sum(1 for item in agree if split_items[item]['verdict'] == 'true')} true)."
                )
            split_only = sorted(set(split_items) - set(single_items))
            single_only = sorted(set(single_items) - set(split_items))
            lines.append(
                "\nOnly the split anchors rows: "
                + (", ".join(f"{item + 1}" for item in split_only) or "none")
                + "."
            )
            lines.append(
                "Only the single call anchors rows: "
                + (", ".join(f"{item + 1}" for item in single_only) or "none")
                + "."
            )
        times = confirmed_times(per_arm)
        if times:
            lines.append(
                f"\nCoverage: {len(times)} items carry a hand-true anchor. "
                f"An arm covers one when it anchors within {int(TOLERANCE_S)} s of that time."
            )
            for arm in ("split", "single"):
                if arm not in per_arm:
                    continue
                got, total = coverage(per_arm[arm], times)
                part = round(100.0 * got / total, 1) if total else None
                lines.append(f"- {arm}: {got} of {total} ({share(part)})")
            bad = contradictions(times)
            if bad:
                for item in bad:
                    shown = ", ".join(
                        f"{arm} {clock(row['start'])}"
                        for arm, rows in per_arm.items()
                        for row in rows
                        if row["item"] == item and row["verdict"] == "true"
                    )
                    title = labels.get(item, "?")
                    lines.append(
                        f"- agenda row {item + 1} ({title[:70]}) is marked true at two times more "
                        f"than {int(2 * TOLERANCE_S)} s apart ({shown}); only one can be the start"
                    )

    lines.append("\n## Totals\n")
    lines.append("| arm | anchors | scored | true | false | unsure | correct | wrong |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for arm, rows in totals.items():
        if not rows:
            continue
        stats = count(rows)
        lines.append(
            f"| {arm} | {stats['anchors']} | {stats['scored']} | {stats['right']} | "
            f"{stats['wrong']} | {stats['unsure']} | {share(stats['correct_share'])} | "
            f"{share(stats['wrong_share'])} |"
        )
    split_stats = count(totals["split"])
    if split_stats["scored"] < split_stats["anchors"]:
        lines.append(
            f"\n{split_stats['unscored']} of {split_stats['anchors']} split anchors are unscored, "
            "so these shares can still move."
        )
    lines.append(
        "\nThe shares above are precision over the anchors an arm emitted. The coverage lines "
        "count the other way: of the items a reviewer confirmed, how many the arm anchors at all."
    )

    text = "\n".join(lines) + "\n"
    out = args.out or (args.results / "summary.md")
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
