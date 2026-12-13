#!/usr/bin/env python3
"""Where a split run loses anchors, and why its false anchors are false (review/65 section 17).

Offline only: reads the saved parts of a ``run_oversize_split.py`` run, prints four tables.

1. **Per part.** Window, confirmed agenda rows inside it, split anchors inside it, and the reply
   (completion tokens, seconds, error). A part that answered with a near-empty reply is marked.
2. **Densest block.** The longest chain of confirmed starts whose consecutive gaps stay under
   ``--block-gap``, with the rows the split anchors inside it. A 60 s window cannot separate the
   anchors of such a chain, so precision there says little about the split.
3. **False anchors.** For each hand-false anchor: the nearest published chapter and its gap, the
   confirmed start of its own row, and any confirmed start of another row inside the tolerance.
4. **Causes.** One line per false anchor naming the class the three numbers suggest.

Confirmed starts are the hand-true anchors of every arm. Row numbers are one-based agenda rows
(review/65 §13.16: the printed agenda numbering restarts in each section).

    python evals/chapter-locator/manual-review-v2/analyze_oversize_parts.py \\
        --results evals/chapter-locator/results/2026-12-12-oversize-split
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

TOLERANCE_S = 60.0
ARMS = (("split", "split/merged.json"), ("single", "single/anchors.json"))


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def clock(seconds: float) -> str:
    total = int(round(seconds))
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def load_arm(results: Path, uid: str, rel: str, verdicts: dict[str, str], arm: str) -> list[dict]:
    path = results / uid / rel
    if not path.exists():
        return []
    rows = []
    for anchor in read_json(path)["anchors"]:
        key = f"{uid}:{arm}:{anchor['agenda_item_index']}:{anchor['unit_id']}"
        rows.append(
            {
                "item": anchor["agenda_item_index"],
                "start": float(anchor["start_seconds"]),
                "unit": anchor["unit_id"],
                "quote": anchor.get("transition_quote") or "",
                "verdict": verdicts.get(key),
            }
        )
    return rows


def confirmed(per_arm: dict[str, list[dict]]) -> dict[int, float]:
    """First time each agenda row carries a hand-true anchor."""
    times: dict[int, float] = {}
    for rows in per_arm.values():
        for row in rows:
            if row["verdict"] == "true":
                times[row["item"]] = min(times.get(row["item"], row["start"]), row["start"])
    return times


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--tolerance", type=float, default=TOLERANCE_S)
    parser.add_argument("--block-gap", type=float, default=70.0)
    args = parser.parse_args()

    verdicts = read_json(args.results / "verdicts.json")
    run = read_json(args.results / "run.json")
    for meeting in run["meetings"]:
        uid = meeting["uid"]
        meta = read_json(args.results / uid / "meeting.json")
        windows = read_json(args.results / uid / "split/windows.json")
        chapters = sorted(meta.get("provider_chapters") or [], key=lambda c: c["start"])
        per_arm = {arm: load_arm(args.results, uid, rel, verdicts, arm) for arm, rel in ARMS}
        starts = confirmed(per_arm)
        split = per_arm["split"]
        print(f"\n## {meta['title']} (`{uid}`), {meta['agenda_item_count']} agenda rows")
        print(f"confirmed rows: {len(starts)}, split anchors: {len(split)}\n")

        print("| part | window | confirmed rows inside | split anchors | reply |")
        print("|---|---|---|---|---|")
        for window in windows:
            low = window["start"] if window["cut_before"] is None else window["cut_before"]
            high = window["end"] if window["cut_after"] is None else window["cut_after"]
            inside = [row for row, at in starts.items() if low <= at < high]
            mine = [row for row in split if low <= row["start"] < high]
            part = read_json(args.results / uid / f"split/part-{window['part']}.json")
            usage = part.get("usage") or {}
            tokens = usage.get("completion_tokens")
            note = f"{tokens} completion tokens, {part['elapsed_seconds']:.1f} s"
            if part.get("error"):
                note += f", error: {part['error']}"
            elif not part["anchors"] and isinstance(tokens, int) and tokens <= 10:
                note += " — near-empty reply accepted"
            print(
                f"| {window['part']} | {clock(low)}–{clock(high)} "
                f"({(high - low) / 3600:.1f} h) | {len(inside)} | {len(mine)} | {note} |"
            )

        ordered = sorted(starts.items(), key=lambda pair: pair[1])
        best: list[tuple[int, float]] = []
        chain: list[tuple[int, float]] = []
        for row, at in ordered:
            if chain and at - chain[-1][1] > args.block_gap:
                chain = []
            chain.append((row, at))
            if len(chain) > len(best):
                best = list(chain)
        if best:
            anchored = [row for row, _ in best if row in {row["item"] for row in split}]
            print(
                f"\nDensest block: {len(best)} confirmed rows from {clock(best[0][1])} to "
                f"{clock(best[-1][1])} ({(best[-1][1] - best[0][1]):.0f} s, gaps "
                f"≤ {args.block_gap:.0f} s) — rows {[row + 1 for row, _ in best]}."
            )
            print(
                f"The split anchors {len(anchored)} of them"
                + (f" ({[row + 1 for row in anchored]})." if anchored else ".")
            )

        print("\nFalse anchors:")
        causes: list[str] = []
        for arm, rows in per_arm.items():
            for row in rows:
                if row["verdict"] != "false":
                    continue
                item, at = row["item"], row["start"]
                near = min(chapters, key=lambda c: abs(c["start"] - at), default=None)
                own = starts.get(item)
                others = [
                    (other, when)
                    for other, when in starts.items()
                    if other != item and abs(when - at) <= args.tolerance
                ]
                parts = [f"{arm} row {item + 1} at {clock(at)} ({row['unit']})"]
                if near is not None:
                    parts.append(
                        f"nearest chapter {clock(near['start'])} "
                        f"({near['start'] - at:+.1f} s) “{near['title'][:40]}”"
                    )
                parts.append(
                    f"own confirmed start {clock(own)} ({at - own:+.1f} s)"
                    if own is not None
                    else "own row has no confirmed start"
                )
                for other, when in others:
                    parts.append(
                        f"within {args.tolerance:.0f} s of row {other + 1} at {clock(when)}"
                    )
                print("- " + "; ".join(parts))
                if own is not None and abs(at - own) <= args.tolerance:
                    causes.append(f"{arm} row {item + 1}: inside its own window")
                elif any(abs(when - at) <= args.tolerance for _, when in others):
                    causes.append(f"{arm} row {item + 1}: inside another row's window")
                else:
                    causes.append(f"{arm} row {item + 1}: outside every confirmed window")
        if causes:
            print("\nCauses:\n" + "\n".join(f"- {cause}" for cause in causes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
