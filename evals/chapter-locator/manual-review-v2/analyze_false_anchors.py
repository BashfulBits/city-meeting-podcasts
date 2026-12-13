#!/usr/bin/env python3
"""Anchor-level analysis of a frozen split sweep (review/65 section 13 follow-up).

Offline only: no provider call, no writes. Three outputs:

1. **Strict agreement.** ``merge_agreement_anchors`` keeps only items that two nearby parts
   report at (nearly) the same spot; this script drops the pending items instead of judging
   them and scores the result. That answers "what if only anchors both overlapping segments
   reported are accepted?".
2. **Disagreement rules.** For every item that parts put in different places, which choice
   (code rule, earliest, latest, highest confidence) matches gold. Gold is an item's FIRST
   discussion (``build_gold``), so the earliest candidate is a principled rule to test.
3. **False-anchor profile.** Every part anchor and every merged anchor is labelled true
   (same item, within ``TOLERANCE_S`` of gold) or false, then printed as one table per
   feature so false anchors can be compared with true ones.

Usage::

    python evals/chapter-locator/manual-review-v2/analyze_false_anchors.py \
        --results evals/chapter-locator/results/2026-12-12-locator-split-eval --arms D4 S4
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from citypods.chapter_locator import (  # noqa: E402
    LocatorAgendaItem,
    LocatorUnit,
    validate_locator_response_partial,
)
from citypods.chapter_locator_split import (  # noqa: E402
    SAME_BOUNDARY_S,
    _group_by_item,
    _pick,
    _rank_conf,
    merge_agreement_anchors,
    merged_response_json,
    parse_part_anchors_tolerant,
)
from scripts import eval_locator_split as ev  # noqa: E402

PROCEDURAL_RE = re.compile(
    r"^(call to order|roll call|pledge|invocation|approve the minutes|minutes|"
    r"consent agenda|public comment|public communication|adjourn|recess|closed session|"
    r"presentations?|announcements?|future agenda|items? of interest)",
    re.IGNORECASE,
)
STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "will",
    "shall",
    "are",
    "was",
    "were",
    "have",
    "has",
    "not",
    "all",
    "any",
    "our",
    "its",
    "his",
    "her",
    "their",
    "upon",
    "into",
    "over",
    "under",
    "about",
    "item",
    "items",
    "city",
    "council",
    "board",
    "meeting",
    "agenda",
    "discussion",
    "consider",
    "approve",
    "approval",
    "request",
    "staff",
    "report",
}


def _load_harness() -> Any:
    spec = importlib.util.spec_from_file_location("rma", HERE / "run_model_arm.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load run_model_arm.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["rma"] = module
    spec.loader.exec_module(module)
    return module


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9$]+", text.lower()))


def _content_tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3 and w not in STOPWORDS}


def _pct(num: int, den: int) -> str:
    return "n/a" if den == 0 else f"{100.0 * num / den:5.1f}%"


def _pct_value(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1f}%"


def _table(title: str, rows: dict[str, tuple[int, int]]) -> list[str]:
    out = [f"\n{title}"]
    out.append(f"  {'bucket':<26} {'n':>4} {'false':>5} {'rate':>7}")
    for bucket in sorted(rows, key=lambda b: -rows[b][0]):
        n, bad = rows[bucket]
        out.append(f"  {bucket:<26} {n:>4} {bad:>5} {_pct(bad, n):>7}")
    total = sum(n for n, _ in rows.values())
    bad = sum(b for _, b in rows.values())
    out.append(f"  {'ALL':<26} {total:>4} {bad:>5} {_pct(bad, total):>7}")
    return out


def _bucket(value: float | None, edges: list[tuple[float, float, str]]) -> str:
    if value is None:
        return "none"
    for low, high, label in edges:
        if low <= value < high:
            return label
    return "none"


def _rows(mine: list[dict[str, Any]], key: Any) -> dict[str, tuple[int, int]]:
    rows: dict[str, tuple[int, int]] = {}
    for rec in mine:
        bucket = key(rec)
        n, bad = rows.get(bucket, (0, 0))
        rows[bucket] = (n + 1, bad + int(rec["false"]))
    return rows


def part_anchors(
    results: Path, arm: str, uid: str, units: list[LocatorUnit], windows: list[Any]
) -> list[tuple[Any, list[Any]]] | None:
    parts = []
    for window in windows:
        path = results / "parts" / arm / uid / f"part-{window.part}.json"
        if not path.exists():
            return None
        content = json.loads(path.read_text()).get("content")
        if not content:
            return None
        try:
            parsed, _ = parse_part_anchors_tolerant(
                content, agenda_item_count=10_000, units=window.units(units)
            )
        except ValueError:
            return None
        parts.append((window, parsed.anchors))
    return parts


def _meeting(anchors: list[Any], parts: list[tuple[Any, list[Any]]]) -> ev.ArmMeeting:
    part_rows = tuple(
        {
            "part": w.part,
            "start": w.start,
            "end": w.end,
            "anchors": {a.agenda_item_index: a.unit.start for a in anchors},
        }
        for w, anchors in parts
    )
    cuts = tuple(w.cut_after for w, _ in parts if w.cut_after is not None)
    return ev.ArmMeeting(
        True, {a.agenda_item_index: a.unit.start for a in anchors}, part_rows, cuts
    )


def merge_with_rule(
    parts: list[tuple[Any, list[Any]]],
    *,
    rule: str,
    agenda_item_count: int,
    units: list[LocatorUnit],
) -> list[Any] | None:
    """Merge with ``rule`` for far-apart groups; same-spot groups use the code rule."""
    by_item = _group_by_item(parts)
    chosen = []
    for item in sorted(by_item):
        group = by_item[item]
        starts = [c.anchor.unit.start for c in group]
        if len(group) > 1 and max(starts) - min(starts) > SAME_BOUNDARY_S:
            if rule == "earliest":
                winner = min(group, key=lambda c: (c.anchor.unit.start, c.window.part))
            elif rule == "latest":
                winner = max(group, key=lambda c: (c.anchor.unit.start, -c.window.part))
            elif rule == "maxconf":
                winner = max(group, key=lambda c: (_rank_conf(c.anchor), -c.anchor.unit.start))
            else:
                winner, _ = _pick(item, group)
        else:
            winner, _ = _pick(item, group)
        chosen.append(winner.anchor)
    chosen.sort(key=lambda a: (a.unit.start, a.unit.id))
    try:
        valid = validate_locator_response_partial(
            merged_response_json(chosen), agenda_item_count=agenda_item_count, units=units
        )
    except ValueError:
        return None
    return list(valid.anchors)


def _chapter_starts() -> dict[str, set[float]]:
    """Every published chapter start per meeting (suggested and human truth), for a
    contrast with gold: a wrong anchor on one of these is a label mismatch, not an
    invented time."""
    packet = json.loads((HERE / "packet.json").read_text())
    scores = json.loads((HERE / "scores.json").read_text())
    starts: dict[str, set[float]] = {}
    for case in packet["cases"]:
        uid = str(case["source_episode_key"])
        label = scores.get(case["case_id"]) or {}
        bucket = starts.setdefault(uid, set())
        for value in (case.get("chapter_start_seconds"), label.get("truth_start_seconds")):
            if value is not None:
                bucket.add(float(value))
    return starts


def _drop_close(anchors: dict[str, dict[int, float]], gap: float) -> dict[str, dict[int, float]]:
    out: dict[str, dict[int, float]] = {}
    for uid, meeting in anchors.items():
        kept: dict[int, float] = {}
        for item, start in sorted(meeting.items(), key=lambda kv: kv[1]):
            if any(abs(start - other) < gap for other in kept.values()):
                continue
            kept[item] = start
        out[uid] = kept
    return out


def _drop_inversions(
    anchors: dict[str, dict[int, float]],
) -> dict[str, dict[int, float]]:
    out: dict[str, dict[int, float]] = {}
    for uid, meeting in anchors.items():
        kept: dict[int, float] = {}
        last = -1
        for item, start in sorted(meeting.items(), key=lambda kv: kv[1]):
            if item <= last:
                continue
            kept[item] = start
            last = item
        out[uid] = kept
    return out


def _drop_procedural(
    anchors: dict[str, dict[int, float]], titles: dict[str, dict[int, str]]
) -> dict[str, dict[int, float]]:
    return {
        uid: {
            item: start
            for item, start in meeting.items()
            if not PROCEDURAL_RE.search(titles.get(uid, {}).get(item, ""))
        }
        for uid, meeting in anchors.items()
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--arms", nargs="+", default=["D4", "S4"])
    parser.add_argument("--verbose", action="store_true", help="list every false anchor")
    args = parser.parse_args()

    frozen = json.loads((args.results / "frozen-results.json").read_text())
    gold: dict[str, dict[int, float]] = {
        uid: {int(k): float(v) for k, v in items.items()} for uid, items in frozen["gold"].items()
    }
    rma = _load_harness()
    rows = rma.manifest_rows(set(gold))
    lines: list[str] = []

    records: list[dict[str, Any]] = []
    merged_records: list[dict[str, Any]] = []
    titles: dict[str, dict[int, str]] = {}
    chapter_starts = _chapter_starts()
    strict: dict[str, dict[str, ev.ArmMeeting]] = {arm: {} for arm in args.arms}
    rules: dict[str, dict[str, ev.ArmMeeting]] = {
        f"{arm}-{rule}": {} for arm in args.arms for rule in ("earliest", "latest", "maxconf")
    }
    rule_choices: list[dict[str, Any]] = []

    for uid in sorted(gold):
        row = rows[uid]
        agenda: list[LocatorAgendaItem] = rma._agenda_items(
            row, next(iter(row["generated_agenda"]))
        )
        _, _, _, units = rma._artifact_bytes(None, row, cache_dir=rma.CACHE)
        if not units:
            lines.append(f"SKIP {uid}: no cached transcript")
            continue
        by_id = {u.id: u for u in units}
        index_of = {u.id: i for i, u in enumerate(units)}
        end = units[-1].end
        targets = gold[uid]
        titles[uid] = {item.index: item.title for item in agenda}
        for arm in args.arms:
            windows = ev.arm_windows(units, arm)
            parts = part_anchors(args.results, arm, uid, units, windows)
            if parts is None:
                lines.append(f"SKIP {arm} {uid}: part response missing or invalid")
                continue
            merged, _pending = merge_agreement_anchors(
                parts, agenda_item_count=len(agenda), units=units
            )
            strict[arm][uid] = _meeting(merged.anchors, parts)
            frozen_arm = frozen["arms"].get(arm, {}).get(uid, {})
            frozen_anchors = frozen_arm.get("anchors", {})
            by_item = _group_by_item(parts)
            for item, group in by_item.items():
                target = targets.get(item)
                starts = [c.anchor.unit.start for c in group]
                if len(group) > 1 and max(starts) - min(starts) > SAME_BOUNDARY_S:
                    picks = {
                        "code": _pick(item, group)[0],
                        "earliest": min(group, key=lambda c: (c.anchor.unit.start, c.window.part)),
                        "latest": max(group, key=lambda c: (c.anchor.unit.start, -c.window.part)),
                        "maxconf": max(
                            group, key=lambda c: (_rank_conf(c.anchor), -c.anchor.unit.start)
                        ),
                    }
                    rule_choices.append(
                        {
                            "uid": uid,
                            "arm": arm,
                            "item": item,
                            "candidates": len(group),
                            "gold": target,
                            "spread": max(starts) - min(starts),
                            "gold_in_candidates": target is not None
                            and any(abs(s - target) <= ev.TOLERANCE_S for s in starts),
                            **{
                                name: target is not None
                                and abs(c.anchor.unit.start - target) <= ev.TOLERANCE_S
                                for name, c in picks.items()
                            },
                        }
                    )
            for rule in ("earliest", "latest", "maxconf"):
                got = merge_with_rule(parts, rule=rule, agenda_item_count=len(agenda), units=units)
                if got is not None:
                    rules[f"{arm}-{rule}"][uid] = _meeting(got, parts)
            seen_items = {a.agenda_item_index for a in merged.anchors}
            for window, anchors in parts:
                for anchor in anchors:
                    item = anchor.agenda_item_index
                    idx = index_of.get(anchor.unit.id)
                    unit = by_id.get(anchor.unit.id)
                    target = targets.get(item)
                    is_false = target is None or abs(anchor.unit.start - target) > ev.TOLERANCE_S
                    quote_norm = _norm(anchor.transition_quote)
                    around = (
                        _norm(" ".join(u.text for u in units[max(0, idx - 1) : idx + 3]))
                        if idx is not None
                        else ""
                    )
                    records.append(
                        {
                            "arm": arm,
                            "uid": uid,
                            "item": item,
                            "title": agenda[item].title if item < len(agenda) else "?",
                            "start": anchor.unit.start,
                            "unit_id": anchor.unit.id,
                            "unit_text": unit.text if unit else "",
                            "part": window.part,
                            "at_edge": idx is not None
                            and (idx == window.first or idx == window.last - 1),
                            "conf": anchor.confidence,
                            "item_conf": anchor.item_confidence,
                            "boundary_conf": anchor.boundary_confidence,
                            "evidence": anchor.evidence_type or "none",
                            "quote": anchor.transition_quote,
                            "quote_in_text": bool(quote_norm) and quote_norm[:60] in around,
                            "dist_cut": window.distance_to_cut(anchor.unit.start),
                            "rel_t": anchor.unit.start / end if end else 0.0,
                            "item_pos": item / max(1, len(agenda) - 1),
                            "title_overlap": len(
                                _content_tokens(agenda[item].title)
                                & _content_tokens(
                                    anchor.transition_quote + " " + (unit.text if unit else "")
                                )
                            )
                            / max(1, len(_content_tokens(agenda[item].title)))
                            if item < len(agenda)
                            else 0.0,
                            "gold_item": target is not None,
                            "procedural": bool(
                                item < len(agenda) and PROCEDURAL_RE.search(agenda[item].title)
                            ),
                            "shared_anchor": item in seen_items,
                            "false": is_false,
                        }
                    )
            for item, start in frozen_anchors.items():
                index = int(item)
                target = targets.get(index)
                start_s = float(start)
                is_false = target is None or abs(start_s - target) > ev.TOLERANCE_S
                on_chapter = any(
                    abs(other_start - start_s) <= ev.TOLERANCE_S
                    for other_start in chapter_starts.get(uid, ())
                )
                other = None
                if is_false and target is None:
                    for other_item, other_start in sorted(targets.items()):
                        if abs(other_start - start_s) <= ev.TOLERANCE_S:
                            other = other_item
                            break
                if not is_false:
                    kind = "ok"
                elif on_chapter:
                    kind = "chapter-time"
                elif target is not None:
                    kind = "displaced"
                else:
                    kind = "extra"
                merged_records.append(
                    {
                        "arm": arm,
                        "uid": uid,
                        "item": index,
                        "start": start_s,
                        "title": titles[uid].get(index, "?"),
                        "false": is_false,
                        "class": kind,
                        "on_chapter": on_chapter,
                        "other_item": other,
                        "other_title": titles[uid].get(other, "?") if other is not None else "",
                    }
                )

    lines.append("\n=== Strict agreement (only anchors two parts both reported) ===")
    for arm in args.arms:
        stats = ev.arm_stats(gold, strict[arm])
        kept = sum(len(m.anchors) for m in strict[arm].values())
        lines.append(
            f"{arm}: meetings {len(strict[arm])}/{len(gold)}, anchors kept {kept}, "
            f"recall {stats['recall']:.1f}% ({stats['hits']}/{stats['cases']}), "
            f"wrong-anchor {_pct_value(stats['wrong_anchor_rate'])}, "
            f"false-anchor (part-window) {_pct_value(stats['false_anchor_rate'])}"
        )
    lines.append("\n=== Merge rule for far-apart disagreements, scored ===")
    for arm in args.arms:
        for rule in ("earliest", "latest", "maxconf"):
            stats = ev.arm_stats(gold, rules[f"{arm}-{rule}"])
            if stats["recall"] is None:
                lines.append(f"{arm} {rule}: no scorable meeting")
                continue
            lines.append(
                f"{arm} {rule}: recall {stats['recall']:.1f}% ({stats['hits']}/"
                f"{stats['cases']}), wrong-anchor {stats['wrong_anchor_rate']:.1f}%, "
                f"false-anchor (part-window) {stats['false_anchor_rate']:.1f}%"
            )
    groups = [r for r in rule_choices if r["arm"] in args.arms]
    if groups:
        lines.append(f"\nfar-apart groups: {len(groups)}")
        lines.append(f"  gold among the candidates: {sum(r['gold_in_candidates'] for r in groups)}")
        for rule in ("code", "earliest", "latest", "maxconf"):
            lines.append(f"  rule {rule:<9} picks gold: {sum(r[rule] for r in groups)}")

    base = Counter(r["false"] for r in records)
    lines.append(
        f"\n=== Part anchors: {sum(base.values())} total, {base[True]} false "
        f"({_pct(base[True], sum(base.values()))}) ==="
    )
    for arm in args.arms:
        mine = [r for r in records if r["arm"] == arm]
        f = sum(r["false"] for r in mine)
        lines.append(f"  {arm}: {len(mine)} anchors, {f} false ({_pct(f, len(mine))})")

    for arm in args.arms:
        mine = [r for r in records if r["arm"] == arm]
        lines.append(f"\n########## {arm} ##########")
        lines.extend(
            _table(
                "confidence",
                _rows(
                    mine,
                    lambda r: _bucket(
                        r["conf"],
                        [
                            (0, 0.5, "<0.50"),
                            (0.5, 0.8, "0.50-0.80"),
                            (0.8, 0.95, "0.80-0.95"),
                            (0.95, 1.01, ">=0.95"),
                        ],
                    ),
                ),
            )
        )
        for field in ("item_conf", "boundary_conf"):
            present = [r for r in mine if r[field] is not None]
            if present:
                lines.extend(
                    _table(
                        f"{field} (present on {len(present)} of {len(mine)})",
                        _rows(
                            present,
                            lambda r, f=field: _bucket(
                                r[f],
                                [
                                    (0, 0.5, "<0.50"),
                                    (0.5, 0.8, "0.50-0.80"),
                                    (0.8, 0.95, "0.80-0.95"),
                                    (0.95, 1.01, ">=0.95"),
                                ],
                            ),
                        ),
                    )
                )
        lines.extend(_table("evidence_type", _rows(mine, lambda r: str(r["evidence"]))))
        lines.extend(
            _table(
                "distance to the part's cut (part seam)",
                _rows(
                    mine,
                    lambda r: _bucket(
                        r["dist_cut"],
                        [
                            (0, 60, "<=60 s"),
                            (60, 150, "60-150 s"),
                            (150, 300, "150-300 s"),
                            (300, 1e9, ">300 s"),
                        ],
                    ),
                ),
            )
        )
        lines.extend(
            _table(
                "anchored the part's first/last unit",
                _rows(mine, lambda r: str(r["at_edge"])),
            )
        )
        lines.extend(
            _table("quote text found near the unit", _rows(mine, lambda r: str(r["quote_in_text"])))
        )
        lines.extend(
            _table(
                "title-word overlap in quote/unit",
                _rows(
                    mine,
                    lambda r: _bucket(
                        r["title_overlap"],
                        [
                            (0, 0.001, "0 words"),
                            (0.001, 0.4, "<40%"),
                            (0.4, 0.8, "40-80%"),
                            (0.8, 1.01, ">=80%"),
                        ],
                    ),
                ),
            )
        )
        lines.extend(_table("procedural item title", _rows(mine, lambda r: str(r["procedural"]))))
        lines.extend(
            _table(
                "relative meeting time of the anchor",
                _rows(
                    mine,
                    lambda r: _bucket(
                        r["rel_t"],
                        [
                            (0, 0.05, "first 5%"),
                            (0.05, 0.25, "5-25%"),
                            (0.25, 0.75, "25-75%"),
                            (0.75, 1.01, "last 25%"),
                        ],
                    ),
                ),
            )
        )
        lines.extend(
            _table(
                "agenda position of the item",
                _rows(
                    mine,
                    lambda r: _bucket(
                        r["item_pos"],
                        [
                            (0, 0.1, "first 10% of items"),
                            (0.1, 0.5, "10-50%"),
                            (0.5, 0.9, "50-90%"),
                            (0.9, 1.01, "last 10%"),
                        ],
                    ),
                ),
            )
        )
        lines.extend(
            _table(
                "unit text length",
                _rows(
                    mine,
                    lambda r: _bucket(
                        float(len(r["unit_text"])),
                        [
                            (0, 40, "<40 chars"),
                            (40, 120, "40-120"),
                            (120, 400, "120-400"),
                            (400, 1e9, ">400"),
                        ],
                    ),
                ),
            )
        )
        lines.extend(_table("item has a gold chapter", _rows(mine, lambda r: str(r["gold_item"]))))
        lines.extend(
            _table("item kept by the merge", _rows(mine, lambda r: str(r["shared_anchor"])))
        )

    lines.append("\n=== Merged anchors: wrong-anchor classes (what the score calls false) ===")
    lines.append(
        "  ok = item and time right; chapter-time = a published chapter starts there but for"
        " another item; displaced = the item has gold and no chapter starts here; extra = the"
        " item has no gold and no chapter starts here"
    )
    for arm in args.arms:
        mine = [r for r in merged_records if r["arm"] == arm]
        f = sum(r["false"] for r in mine)
        lines.append(f"  {arm}: {len(mine)} merged anchors, {f} wrong ({_pct(f, len(mine))})")
        classes: Counter[str] = Counter(r["class"] for r in mine if r["false"])
        lines.append(
            f"     chapter-time {classes['chapter-time']}, displaced {classes['displaced']}, "
            f"extra {classes['extra']}"
        )
    lines.append("\n=== What the extra chapters are (D4) ===")
    for r in merged_records:
        if r["arm"] == "D4" and r["class"] == "extra":
            lines.append(
                f"  {r['uid']} item {r['item']:>2} at {r['start']:7.1f}s  {r['title'][:70]}"
            )
    lines.append("\n=== What the chapter-time errors are (D4) ===")
    for r in merged_records:
        if r["arm"] == "D4" and r["class"] == "chapter-time":
            other = r["other_item"]
            lines.append(
                f"  {r['uid']} item {r['item']} {r['title'][:50]!r} at {r['start']:.1f}s"
                f" -> gold item {other} ({r['other_title'][:50]!r})"
            )

    lines.append("\n=== Lone edge claims (the split's own false-anchor shape) ===")
    lines.append(
        "  one part claimed the item AND the anchor is that part's first or last unit;"
        "\n  a lone claim always survives the merge, so these are merged anchors the split added"
    )
    for arm in args.arms:
        claims: Counter[tuple[str, int]] = Counter(
            (r["uid"], r["item"]) for r in records if r["arm"] == arm
        )
        lone = [
            r
            for r in records
            if r["arm"] == arm and r["at_edge"] and claims[(r["uid"], r["item"])] == 1
        ]
        bad = sum(r["false"] for r in lone)
        lines.append(
            f"  {arm}: {len(lone)} anchors, {bad} false ({_pct(bad, len(lone))}); "
            f"dropping them costs {len(lone) - bad} hits and removes {bad} wrong anchor(s)"
        )

    lines.append("\n=== Offline post-filters on the frozen merged anchors ===")
    lines.append("  (a post-filter is not a new arm: it shows what a rule would cost or gain)")
    for arm in args.arms:
        base = {
            uid: {int(i): float(s) for i, s in m["anchors"].items()}
            for uid, m in frozen["arms"].get(arm, {}).items()
        }
        if not base:
            continue
        cases = sum(len(g) for g in gold.values())
        lines.append(f"\n  {arm}")
        for name, filtered in (
            ("base", base),
            ("drop <30 s after another", _drop_close(base, 30.0)),
            ("drop item-order inversions", _drop_inversions(base)),
            ("drop procedural items", _drop_procedural(base, titles)),
        ):
            hits = wrong = total = 0
            for uid, anchors in filtered.items():
                for item, start in anchors.items():
                    total += 1
                    target = gold[uid].get(item)
                    if target is not None and abs(target - start) <= ev.TOLERANCE_S:
                        hits += 1
                    else:
                        wrong += 1
            lines.append(
                f"    {name:<28} hits {hits:>3}/{cases}  wrong {wrong:>3}/{total:<3} "
                f"({_pct(wrong, total)})"
            )

    if args.verbose:
        lines.append("\n=== False part anchors (one row per meeting/item/unit) ===")
        seen = set()
        for r in sorted(records, key=lambda r: (r["uid"], r["start"])):
            if not r["false"]:
                continue
            key = (r["uid"], r["item"], r["unit_id"])
            if key in seen:
                continue
            seen.add(key)
            lines.append(
                f"\n{r['uid']} {r['arm']} item {r['item']} ({r['title'][:70]}) "
                f"part {r['part']} at {r['start']:.0f}s conf {r['conf']:.2f} "
                f"gold {gold[r['uid']].get(r['item'])}\n"
                f"    quote: {r['quote'][:150]}\n"
                f"    unit : {r['unit_text'][:150]}"
            )

    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
