#!/usr/bin/env python3
"""Test repair rules for wrong anchors on a frozen split sweep (review/65 section 13).

Offline by default; ``--judge chat`` makes one judge call per meeting (LIVE).

Three rules are measured, each on the frozen per-part responses:

1. **Word check.** For every merged anchor, compare the agenda item's title words with the
   transcript text near the anchored unit. If the claimed item's words are absent and exactly
   one unanchored item's words are present, move the chapter to that item.
2. **Order check.** The same move, but allowed only when the new item's agenda index fits
   between the items anchored before and after it in time.
3. **Judge check.** One call per meeting asks, for every merged anchor, which agenda item truly
   starts at that time (candidate items plus NONE). Wrong anchors can then be moved, kept, or
   dropped.

A chapter keeps its time; only its label changes. Gold is ``truth_start_seconds``: a chapter is
right when the item's gold start is within ``TOLERANCE_S`` of the chapter time.

Usage::

    python evals/chapter-locator/manual-review-v2/relabel_anchors.py \
        --results evals/chapter-locator/results/2026-12-12-locator-split-eval --arms D4 S4 U
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from citypods.chapter_locator import LocatorAgendaItem, LocatorUnit  # noqa: E402
from citypods.chapter_locator_split import (  # noqa: E402
    merge_part_anchors,
    parse_chat_letters,
)
from scripts import eval_locator_split as ev  # noqa: E402

# Publication-policy candidate: titles a chapter list may skip. Deliberately narrower than the
# procedural regex in analyze_false_anchors.py: minutes approvals and consent items ARE published
# chapters in the gold set, so they stay.
ADMIN_RE = re.compile(
    r"^(call to order|roll call|pledge|invocation|adjourn|recess|closed session)\b",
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
TITLE_SUPPORT = 0.5
JUDGE_PACE_SECONDS = 3.5
JUDGE_CHAT_MODEL = "z-ai/glm-5.3-flash"
JUDGE_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _content_tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3 and w not in STOPWORDS}


def _overlap(title: str, text: str) -> float:
    wanted = _content_tokens(title)
    if not wanted:
        return 0.0
    return len(wanted & _content_tokens(text)) / len(wanted)


def _pct(num: int, den: int) -> str:
    return "n/a" if den == 0 else f"{100.0 * num / den:5.1f}%"


def _near_text(
    units: list[LocatorUnit], index_of: dict[str, int], unit_id: str, *, after: int = 2
) -> str:
    idx = index_of.get(unit_id)
    if idx is None:
        return ""
    lo = max(0, idx - 1)
    hi = min(len(units), idx + after + 1)
    return " ".join(u.text for u in units[lo:hi])


def _score(
    anchors: dict[str, dict[int, float]], gold: dict[str, dict[int, float]], cases: int
) -> tuple[int, int, int]:
    hits = wrong = total = 0
    for uid, meeting in anchors.items():
        for item, start in meeting.items():
            total += 1
            target = gold.get(uid, {}).get(item)
            if target is not None and abs(target - start) <= ev.TOLERANCE_S:
                hits += 1
            else:
                wrong += 1
    return hits, wrong, total


def _row(name: str, anchors: dict[str, dict[int, float]], gold: dict[str, Any], cases: int) -> str:
    hits, wrong, total = _score(anchors, gold, cases)
    return (
        f"  {name:<34} chapters {total:>3}  hits {hits:>3}/{cases}  "
        f"wrong {wrong:>3} ({_pct(wrong, total)})"
    )


def _repair(
    anchors: list[dict[str, Any]],
    agenda: list[LocatorAgendaItem],
    units: list[LocatorUnit],
    index_of: dict[str, int],
    *,
    order_gate: bool,
    after: int = 2,
) -> tuple[dict[int, float], list[dict[str, Any]]]:
    """Move a chapter to the unanchored item whose title words match the nearby text."""
    by_item = {rec["item"]: rec for rec in anchors}
    time_order = sorted(anchors, key=lambda rec: (rec["start"], rec["item"]))
    moved: list[dict[str, Any]] = []
    out: dict[int, float] = {}
    for pos, rec in enumerate(time_order):
        item = rec["item"]
        out[item] = rec["start"]
        text = _near_text(units, index_of, rec["unit_id"], after=after)
        mine = _overlap(agenda[item].title, text) if item < len(agenda) else 0.0
        if mine >= TITLE_SUPPORT:
            continue
        candidates = []
        for other in range(len(agenda)):
            if other == item or other in by_item:
                continue
            score = _overlap(agenda[other].title, text)
            if score >= TITLE_SUPPORT:
                candidates.append((score, other))
        if not candidates:
            continue
        best_score, best = max(candidates)
        if order_gate:
            low = time_order[pos - 1]["item"] if pos > 0 else -1
            high = time_order[pos + 1]["item"] if pos + 1 < len(time_order) else len(agenda)
            if not low < best < high:
                continue
        del out[item]
        out[best] = rec["start"]
        moved.append({"item": item, "to": best, "score": best_score, "mine": mine})
    return out, moved


def _judge_body(
    anchors: list[dict[str, Any]],
    agenda: list[LocatorAgendaItem],
    units: list[LocatorUnit],
    index_of: dict[str, int],
    *,
    max_options: int = 4,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """One decision body asking which item truly starts at each anchored time."""
    questions: dict[str, Any] = {}
    lookup: dict[str, dict[str, Any]] = {}
    for rec in sorted(anchors, key=lambda r: r["start"]):
        item = rec["item"]
        text = _near_text(units, index_of, rec["unit_id"])
        start = rec["start"]
        idx = index_of.get(rec["unit_id"])
        excerpt = ""
        if idx is not None:
            lo = max(0, idx - 1)
            hi = min(len(units), idx + 3)
            excerpt = "\n".join(f"  [{u.id} {_ts(u.start)}] {u.text[:220]}" for u in units[lo:hi])
        ranks = []
        for other in range(len(agenda)):
            if other == item:
                continue
            score = _overlap(agenda[other].title, text)
            if score > 0:
                ranks.append((score, other))
        ranks.sort(reverse=True)
        others = [other for _score, other in ranks[: max_options - 1]]
        rows: list[str] = []
        letters: dict[str, Any] = {}
        for pos, choice in enumerate([item, *others]):
            letter = LETTERS[pos]
            letters[letter] = choice
            rows.append(f"{letter} = item {choice}: {agenda[choice].title[:110]}")
        none_letter = LETTERS[len(letters)]
        letters[none_letter] = None
        rows.append(f"{none_letter} = NONE: no agenda item starts at this time; drop this chapter.")
        questions[f"item-{item}"] = {
            "type": "choice",
            "instructions": (
                f"The locator says item {item} ({agenda[item].title[:150]}) starts at "
                f"{_ts(start)}. Which agenda item truly starts at that point?\n"
                + "\n".join(rows)
                + f"\nTranscript near {_ts(start)}:\n{excerpt}"
            ),
            "criteria": {
                letter: ("None of these" if choice is None else f"Agenda item {choice}")
                for letter, choice in letters.items()
            },
        }
        lookup[f"item-{item}"] = {
            "claimed": item,
            "start": start,
            "options": letters,
            "excerpt": excerpt,
        }
    body = {"state": "One anchored chapter per question.", "questions": questions}
    return body, lookup


def _ts(seconds: float) -> str:
    total = int(round(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _render(body: dict[str, Any]) -> list[dict[str, str]]:
    lines = [
        "Each question names a time in a city meeting and asks which agenda item starts there. "
        "The options are agenda items plus a final NONE option. Answer every question id.",
        'Reply with one JSON object only, for example {"item-3": "A", "item-4": "B"}. '
        "Each value is exactly one option letter.",
        "",
    ]
    for qid, question in body["questions"].items():
        criteria = question.get("criteria") or {}
        opts = "; ".join(f"{letter} = {text}" for letter, text in criteria.items())
        lines.append(f"Question {qid}: {question.get('instructions', '')}")
        lines.append(f"Options: {opts}")
        lines.append("")
    system = (
        "You are a strict judge of which agenda item a city meeting is discussing. "
        "Work from the transcript excerpts only."
    )
    user = str(body.get("state", "")) + "\n\n" + "\n".join(lines)
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _post(url: str, payload: dict[str, Any], api_key: str, *, timeout: int = 240) -> dict:
    import urllib.error
    import urllib.request

    last: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            url,
            json.dumps(payload).encode(),
            {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code not in (429, 500, 502, 503, 504):
                break
            time.sleep(5.0 * (attempt + 1))
        except Exception as exc:  # noqa: BLE001
            last = exc
            break
    raise RuntimeError(f"{type(last).__name__}: {last}")


def _judge_call(body: dict[str, Any], api_key: str) -> tuple[dict[str, Any], Any]:
    payload = {
        "model": JUDGE_CHAT_MODEL,
        "messages": _render(body),
        "temperature": 0,
        "reasoning": {"effort": "low"},
        "max_tokens": 16000,
    }
    raw = _post(JUDGE_CHAT_URL, payload, api_key)
    content = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("judge reply has no content")
    answers = parse_chat_letters(content)
    if not answers:
        raise ValueError(f"judge reply has no letters: {content[:300]}")
    return answers, raw.get("usage")


def _apply_judge(
    anchors: list[dict[str, Any]],
    answers: dict[str, Any],
    lookup: dict[str, dict[str, Any]],
) -> tuple[dict[int, float], list[dict[str, Any]]]:
    by_item = {rec["item"]: rec for rec in anchors}
    out: dict[int, float] = {}
    moved: list[dict[str, Any]] = []
    for qid, info in lookup.items():
        claimed = info["claimed"]
        letter = (answers.get(qid) or {}).get("choice")
        choice = info["options"].get(letter) if isinstance(letter, str) else None
        if choice == claimed or (qid not in answers and claimed in by_item):
            out[claimed] = info["start"]
            continue
        if choice is None:
            moved.append({"item": claimed, "to": None, "start": info["start"]})
            continue
        if choice in by_item or choice in out:
            out[claimed] = info["start"]
            continue
        out[choice] = info["start"]
        moved.append({"item": claimed, "to": choice, "start": info["start"]})
    return out, moved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--arms", nargs="+", default=["D4", "S4", "U"])
    parser.add_argument("--judge", choices=("none", "chat", "replay"), default="none")
    parser.add_argument("--max-judge-calls", type=int, default=16)
    parser.add_argument("--text-after", type=int, default=2, help="units after the anchor")
    parser.add_argument("--admin-span", type=float, default=60.0, help="short-chapter cutoff (s)")
    parser.add_argument(
        "--show-answers", action="store_true", help="list every judge question and its answer"
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    frozen = json.loads((args.results / "frozen-results.json").read_text())
    gold: dict[str, dict[int, float]] = {
        uid: {int(k): float(v) for k, v in items.items()} for uid, items in frozen["gold"].items()
    }
    rma = _load("rma", HERE / "run_model_arm.py")
    rows = rma.manifest_rows(set(gold))
    cases = sum(len(g) for g in gold.values())
    api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if args.judge == "chat" and not api_key:
        raise SystemExit("OPENROUTER_API_KEY is not set; use the citypods-env wrapper")

    base: dict[str, dict[str, dict[int, float]]] = {arm: {} for arm in args.arms}
    word: dict[str, dict[str, dict[int, float]]] = {arm: {} for arm in args.arms}
    ordered: dict[str, dict[str, dict[int, float]]] = {arm: {} for arm in args.arms}
    admin: dict[str, dict[str, dict[int, float]]] = {arm: {} for arm in args.arms}
    short_admin: dict[str, dict[str, dict[int, float]]] = {arm: {} for arm in args.arms}
    judged: dict[str, dict[str, dict[int, float]]] = {arm: {} for arm in args.arms}
    moves: dict[str, list[dict[str, Any]]] = {arm: [] for arm in args.arms}
    judge_moves: dict[str, list[dict[str, Any]]] = {arm: [] for arm in args.arms}
    mismatches: list[str] = []
    calls = 0
    judge_errors: list[str] = []
    titles: dict[str, dict[int, str]] = {}
    support: dict[str, list[tuple[bool, float, float]]] = {arm: [] for arm in args.arms}
    judge_trace: list[dict[str, Any]] = []

    for uid in sorted(gold):
        row = rows[uid]
        agenda: list[LocatorAgendaItem] = rma._agenda_items(
            row, next(iter(row["generated_agenda"]))
        )
        _, _, _, units = rma._artifact_bytes(None, row, cache_dir=rma.CACHE)
        if not units:
            continue
        index_of = {u.id: i for i, u in enumerate(units)}
        titles[uid] = {item.index: item.title for item in agenda}
        for arm in args.arms:
            parts = []
            ok = True
            for window in ev.arm_windows(units, arm):
                path = args.results / "parts" / arm / uid / f"part-{window.part}.json"
                if not path.exists():
                    ok = False
                    break
                content = json.loads(path.read_text()).get("content")
                if not content:
                    ok = False
                    break
                from citypods.chapter_locator_split import parse_part_anchors_tolerant

                try:
                    parsed, _ = parse_part_anchors_tolerant(
                        content, agenda_item_count=10_000, units=window.units(units)
                    )
                except ValueError:
                    ok = False
                    break
                parts.append((window, parsed.anchors))
            if not ok:
                continue
            try:
                merged = merge_part_anchors(parts, agenda_item_count=len(agenda), units=units)
            except ValueError:
                continue
            anchors = [
                {"item": a.agenda_item_index, "start": a.unit.start, "unit_id": a.unit.id}
                for a in merged.anchors
            ]
            frozen_row = frozen["arms"].get(arm, {}).get(uid, {})
            frozen_anchors = {
                int(item): float(start) for item, start in frozen_row.get("anchors", {}).items()
            }
            base[arm][uid] = {a["item"]: a["start"] for a in anchors}
            if frozen_anchors and frozen_anchors != base[arm][uid]:
                mismatches.append(f"{arm} {uid}")
            for rec in anchors:
                target = gold[uid].get(rec["item"])
                hit = target is not None and abs(target - rec["start"]) <= ev.TOLERANCE_S
                title = titles[uid].get(rec["item"], "")
                near = _overlap(title, _near_text(units, index_of, rec["unit_id"], after=2))
                wide = _overlap(
                    title, _near_text(units, index_of, rec["unit_id"], after=args.text_after)
                )
                support[arm].append((hit, near, wide))
            moved, moved_rows = _repair(
                anchors, agenda, units, index_of, order_gate=False, after=args.text_after
            )
            word[arm][uid] = moved
            moves[arm].extend({**m, "uid": uid} for m in moved_rows)
            gated, gated_rows = _repair(
                anchors, agenda, units, index_of, order_gate=True, after=args.text_after
            )
            ordered[arm][uid] = gated
            moves[arm].extend({**m, "uid": uid, "gate": True} for m in gated_rows)
            kept = {
                item: start
                for item, start in base[arm][uid].items()
                if not ADMIN_RE.search(titles[uid].get(item, ""))
            }
            admin[arm][uid] = kept
            end_of_meeting = units[-1].end
            ordered_anchors = sorted(base[arm][uid].items(), key=lambda kv: kv[1])
            spans = {
                item: (
                    ordered_anchors[pos + 1][1]
                    if pos + 1 < len(ordered_anchors)
                    else end_of_meeting
                )
                - start
                for pos, (item, start) in enumerate(ordered_anchors)
            }
            span_filtered: dict[int, float] = {}
            for item, start in ordered_anchors:
                if ADMIN_RE.search(titles[uid].get(item, "")) and spans[item] < args.admin_span:
                    continue
                span_filtered[item] = start
            short_admin[arm][uid] = span_filtered

            body, lookup = _judge_body(anchors, agenda, units, index_of)
            cache = args.results / "parts" / f"{arm}J" / uid
            saved = cache / "judge-relabel.json"
            answers = None
            if args.judge in ("chat", "replay") and saved.exists():
                saved_row = json.loads(saved.read_text())
                if isinstance(saved_row.get("answers"), dict):
                    answers = saved_row["answers"]
            if answers is None and args.judge == "chat" and body["questions"]:
                if calls >= args.max_judge_calls:
                    judge_errors.append(f"{arm} {uid}: judged call cap reached")
                else:
                    try:
                        answers, usage = _judge_call(body, api_key)
                        calls += 1
                        cache.mkdir(parents=True, exist_ok=True)
                        saved.write_text(
                            json.dumps(
                                {"uid": uid, "arm": arm, "answers": answers, "usage": usage},
                                indent=1,
                                sort_keys=True,
                            )
                            + "\n"
                        )
                    except Exception as exc:  # noqa: BLE001
                        judge_errors.append(f"{arm} {uid}: {type(exc).__name__}: {exc}"[:200])
                    time.sleep(JUDGE_PACING)
            if answers is not None:
                result, judged_rows = _apply_judge(anchors, answers, lookup)
                judged[arm][uid] = result
                judge_moves[arm].extend({**m, "uid": uid} for m in judged_rows)
                for qid, info in lookup.items():
                    letter = (answers.get(qid) or {}).get("choice")
                    judge_trace.append(
                        {
                            "arm": arm,
                            "uid": uid,
                            "item": info["claimed"],
                            "start": info["start"],
                            "letter": letter,
                            "choice": info["options"].get(letter),
                            "options": dict(info["options"]),
                        }
                    )

    lines = [f"\n=== Repair rules on the frozen sweep ({cases} labelled items) ==="]
    lines.append(
        "  a chapter is a chapter title placed at a time; hits counts items whose gold start is"
        " within 60 s of the chapter time, so a relabel can trade a hit for a wrong title"
    )
    for arm in args.arms:
        if not base[arm]:
            lines.append(f"\n{arm}: no scorable meeting")
            continue
        lines.append(f"\n{arm}")
        lines.append(_row("base (code merge)", base[arm], gold, cases))
        lines.append(_row("word check relabel", word[arm], gold, cases))
        lines.append(_row("word + order relabel", ordered[arm], gold, cases))
        lines.append(_row("drop administrative titles", admin[arm], gold, cases))
        lines.append(
            _row(
                f"drop short administrative (<{args.admin_span:.0f}s)",
                short_admin[arm],
                gold,
                cases,
            )
        )
        if judged[arm]:
            lines.append(_row("judge relabel", judged[arm], gold, cases))
        lines.append(
            f"    moves: word {len([m for m in moves[arm] if not m.get('gate')])}, "
            f"order-gated {len([m for m in moves[arm] if m.get('gate')])}, "
            f"judge {len(judge_moves[arm])}"
        )
        mine_support = support[arm]
        for label, pos in (("near text", 1), (f"text +{args.text_after}", 2)):
            right = [row for row in mine_support if row[0]]
            bad = [row for row in mine_support if not row[0]]
            zero_r = sum(1 for row in right if row[pos] == 0.0)
            zero_b = sum(1 for row in bad if row[pos] == 0.0)
            lines.append(
                f"    title words absent ({label}): right {zero_r}/{len(right)}, "
                f"wrong {zero_b}/{len(bad)}"
            )

    if args.verbose:
        lines.append("\n=== Word-check moves ===")
        for arm in args.arms:
            for move in moves[arm]:
                if move.get("gate"):
                    continue
                lines.append(
                    f"  {arm} {move['uid']} item {move['item']} -> {move['to']} "
                    f"at {move['start'] if 'start' in move else ''} "
                    f"(claim support {move['mine']:.2f}, new support {move['score']:.2f})"
                )
        lines.append("\n=== Judge moves ===")
        for arm in args.arms:
            for move in judge_moves[arm]:
                lines.append(
                    f"  {arm} {move['uid']} item {move['item']} -> {move['to']} "
                    f"at {move['start']:.0f}s"
                )

    if args.show_answers:
        lines.append("\n=== Judge answers ===")
        for row in judge_trace:
            claim = gold[row["uid"]].get(row["item"])
            claim_ok = claim is not None and abs(claim - row["start"]) <= ev.TOLERANCE_S
            lines.append(
                f"  {row['arm']} {row['uid']} item {row['item']} at {row['start']:.0f}s "
                f"({_ts(row['start'])}): letter {row['letter']} -> {row['choice']} "
                f"| claimed item right? {claim_ok} | options {row['options']}"
            )

    lines.append(f"\njudge calls made: {calls}")
    for err in judge_errors:
        lines.append(f"  judge error: {err}")
    if mismatches:
        lines.append(
            "\nNOTE: the recomputed code merge differs from the frozen anchors for "
            + f"{len(mismatches)} meeting/arm pairs, e.g. {mismatches[:5]}"
        )
    print("\n".join(lines))
    return 0


JUDGE_PACING = JUDGE_PACE_SECONDS


if __name__ == "__main__":
    raise SystemExit(main())
