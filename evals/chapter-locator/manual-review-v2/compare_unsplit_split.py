#!/usr/bin/env python3
"""Compare the unsplit arm with the split arms on the frozen sweep (review/65 section 13.14).

Offline only: reads ``frozen-results.json`` and prints three things.

1. **Claim density.** Anchors per hour of transcript *seen*. A part sees only its own
   window, so a split run sends the same text more than once (overlap, double coverage).
   Dividing part anchors by the windows' total duration shows whether a part claims more
   starts per minute than the single call, or the same.
2. **Item-level diff against the unsplit arm (U).** For every agenda item, is the split
   anchor in the same place as the unsplit anchor, at a different place, or absent? Each
   case is scored against gold, so the count separates a false anchor the split created
   from one the single call had too.
3. **Which false anchors the split changed.** For every false merged anchor, how many
   parts claimed the item (one = a lone claim, more = a merge decision), and whether the
   unsplit arm claimed the same item at the same spot.

Usage::

    python evals/chapter-locator/manual-review-v2/compare_unsplit_split.py \
        --results evals/chapter-locator/results/2026-12-12-locator-split-eval
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

TOLERANCE_S = 60.0
SAME_SPOT_S = 60.0


def _score(gold: dict[int, float], item: int, start: float | None) -> str:
    if start is None:
        return "absent"
    target = gold.get(item)
    if target is not None and abs(target - start) <= TOLERANCE_S:
        return "right"
    return "wrong"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--split-arms", nargs="+", default=["D4", "S4"])
    parser.add_argument("--unsplit", default="U")
    args = parser.parse_args()

    frozen = json.loads((args.results / "frozen-results.json").read_text())
    arms: dict[str, dict[str, Any]] = frozen["arms"]
    gold: dict[str, dict[int, float]] = {
        uid: {int(k): float(v) for k, v in items.items()} for uid, items in frozen["gold"].items()
    }
    uids = sorted(gold)
    out: list[str] = []

    # ------------------------------------------------------------------ density
    out.append("=== Claim density: part anchors per hour of transcript seen ===")
    out.append("  coverage = sum of part durations / meeting duration")
    out.append(f"  {'arm':<5} {'parts':>6} {'anchors':>8} {'coverage':>9} {'per hour seen':>14}")
    for arm in [args.unsplit, *args.split_arms]:
        parts = anchors = 0
        covered = seen = 0.0
        for uid in uids:
            row = arms.get(arm, {}).get(uid)
            if not row:
                continue
            for part in row.get("parts", []):
                parts += 1
                anchors += len(part.get("anchors", {}))
                covered += max(0.0, float(part["end"]) - float(part["start"]))
            seen += max(0.0, float(row["parts"][-1]["end"]) - float(row["parts"][0]["start"]))
        per_hour = anchors / (covered / 3600.0) if covered else 0.0
        out.append(
            f"  {arm:<5} {parts:>6} {anchors:>8} {covered / seen if seen else 0:>8.2f}x "
            f"{per_hour:>13.1f}"
        )

    # ------------------------------------------------------ item-level diff vs U
    out.append("\n=== Item-level diff against the unsplit arm, scored against gold ===")
    out.append(f"  {'arm':<5} {'both same':>10} {'moved':>12} {'added':>12} {'dropped':>10}")
    out.append("  (right/wrong counts; 'moved' = other spot than the unsplit arm)")
    for arm in args.split_arms:
        same = moved = added = dropped = 0
        same_ok = moved_ok = added_ok = 0
        moved_fixed = 0
        for uid in uids:
            g = gold[uid]
            unsplit = {int(k): float(v) for k, v in arms[args.unsplit][uid]["anchors"].items()}
            split = {int(k): float(v) for k, v in arms[arm][uid]["anchors"].items()}
            for item in sorted(set(unsplit) | set(split)):
                u_start = unsplit.get(item)
                s_start = split.get(item)
                if u_start is not None and s_start is not None:
                    if abs(u_start - s_start) <= SAME_SPOT_S:
                        same += 1
                        same_ok += _score(g, item, s_start) == "right"
                    else:
                        moved += 1
                        moved_ok += _score(g, item, s_start) == "right"
                        moved_fixed += (
                            _score(g, item, u_start) == "wrong"
                            and _score(g, item, s_start) == "right"
                        )
                elif s_start is not None:
                    added += 1
                    added_ok += _score(g, item, s_start) == "right"
                else:
                    dropped += 1
        out.append(
            f"  {arm:<5} {same - same_ok:>4}/{same_ok:<5} {moved - moved_ok:>5}/{moved_ok:<6} "
            f"{added - added_ok:>5}/{added_ok:<6} {'':>7}{dropped:>6}   "
            f"(moved to the right spot: {moved_fixed})"
        )
        out.append(
            f"        new wrong anchors from the split: {moved - moved_ok + added - added_ok}; "
            f"moved to the right spot: {moved_fixed}; "
            f"wrong and unchanged: {same - same_ok}"
        )

    # --------------------------------------------- what the split did to a wrong anchor
    out.append("\n=== False merged anchors: claim count and the unsplit arm's verdict ===")
    for arm in args.split_arms:
        rows: dict[str, int] = {}
        for uid in uids:
            g = gold[uid]
            unsplit = {int(k): float(v) for k, v in arms[args.unsplit][uid]["anchors"].items()}
            row = arms[arm][uid]
            claims: dict[int, list[float]] = {}
            for part in row.get("parts", []):
                for item, start in part.get("anchors", {}).items():
                    claims.setdefault(int(item), []).append(float(start))
            for item, start in row["anchors"].items():
                item = int(item)
                start = float(start)
                if _score(g, item, start) == "right":
                    continue
                starts = claims.get(item, [])
                spread = max(starts) - min(starts) if len(starts) > 1 else 0.0
                if len(starts) <= 1:
                    shape = "one part claimed"
                elif spread <= SAME_SPOT_S:
                    shape = "two parts, same spot"
                else:
                    shape = "two parts, far apart"
                u_start = unsplit.get(item)
                if u_start is None:
                    shared = "unsplit had no anchor"
                elif abs(u_start - start) <= SAME_SPOT_S:
                    shared = "same spot as unsplit"
                else:
                    shared = "other spot than unsplit"
                key = f"{shape} | {shared}"
                rows[key] = rows.get(key, 0) + 1
        total = sum(rows.values())
        out.append(f"\n  {arm}: {total} wrong merged anchors")
        for key in sorted(rows, key=lambda k: -rows[k]):
            out.append(f"    {key:<48} {rows[key]:>3}")

    print("\n".join(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
