#!/usr/bin/env python3
"""Offline moments split-vs-unsplit comparison (review/68 section 8).

Runs the deterministic half of the evaluation with no live model calls: it
plans windows with the production planner, answers each part with a fake model
built from a stored unsplit payload, merges in code exactly as the stage does,
and scores the merge against the unsplit reference. The output is a quality
breakdown JSON: coverage, validity, seam loss, dedupe, and call counts.

This measures the window plan and code merge only. Model quality (judge checks
d and f in section 8.2) needs the live arms, which need a budget approval.

Usage:
    python evals/moments-split/eval_moments_split.py --demo
    python evals/moments-split/eval_moments_split.py --input episodes.json --out scores.json

Input JSON shape: a list of episodes, each with ``episode_uid``,
``chapters`` (chapter rows with chapter_id/start/end), ``segments``
(start/end/text rows), ``agenda_text``, and ``unsplit`` (the stored moments
payload: summary_points, pull_quotes, decisions).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from citypods.moments_split import DEFAULT_OVERLAP_S  # noqa: E402
from citypods.moments_split_eval import fake_model_from_payload, run_split_offline  # noqa: E402
from citypods.moments_split_scorer import score_run, set_hash  # noqa: E402


def _demo_episode() -> dict:
    segments = []
    for index in range(60):
        start = index * 20.0
        text = f"Segment {index} discusses item {index % 6} with the clerk present now."
        segments.append({"start": start, "end": start + 15.0, "text": text})
    chapters = [
        {"chapter_id": "c0", "title": "Call to order", "start": 0.0, "end": 400.0},
        {"chapter_id": "c1", "title": "Consent agenda", "start": 400.0, "end": 800.0},
        {"chapter_id": "c2", "title": "Zoning case", "start": 800.0, "end": 1200.0},
    ]
    # One quote per chapter, plus one decision in c2, all exact transcript text.
    by_chapter = {
        "c0": {
            "summary_points": [{"chapter_id": "c0", "text": "Call to order.", "confidence": 0.9}],
            "pull_quotes": [
                {
                    "quote": "Segment 1 discusses item 1 with the clerk present now.",
                    "chapter_id": "c0",
                    "quality_score": 0.8,
                    "why": "Opens the meeting.",
                    "confidence": 0.8,
                }
            ],
            "decisions": [],
        },
        "c1": {
            "summary_points": [
                {"chapter_id": "c1", "text": "Consent agenda approved.", "confidence": 0.9}
            ],
            "pull_quotes": [
                {
                    "quote": "Segment 25 discusses item 1 with the clerk present now.",
                    "chapter_id": "c1",
                    "quality_score": 0.7,
                    "why": "Consent item.",
                    "confidence": 0.7,
                }
            ],
            "decisions": [
                {
                    "chapter_id": "c1",
                    "decision_type": "approved",
                    "quote": "Segment 26 discusses item 2 with the clerk present now.",
                    "confidence": 0.9,
                    "explanation": "Consent approved.",
                }
            ],
        },
        "c2": {
            "summary_points": [
                {"chapter_id": "c2", "text": "Zoning case heard.", "confidence": 0.9}
            ],
            "pull_quotes": [
                {
                    "quote": "Segment 50 discusses item 2 with the clerk present now.",
                    "chapter_id": "c2",
                    "quality_score": 0.9,
                    "why": "Zoning stakes.",
                    "confidence": 0.9,
                }
            ],
            "decisions": [
                {
                    "chapter_id": "c2",
                    "decision_type": "approved",
                    "quote": "Segment 51 discusses item 3 with the clerk present now.",
                    "confidence": 0.9,
                    "explanation": "Zoning approved.",
                }
            ],
        },
    }
    unsplit = {
        "episode_summary": "Demo meeting.",
        "summary_points": [row for rows in by_chapter.values() for row in rows["summary_points"]],
        "pull_quotes": [row for rows in by_chapter.values() for row in rows["pull_quotes"][:1]],
        "decisions": [row for rows in by_chapter.values() for row in rows["decisions"]],
    }
    return {
        "episode_uid": "demo-1",
        "chapters": chapters,
        "segments": segments,
        "agenda_text": "Demo agenda text.",
        "unsplit": unsplit,
        "_by_chapter": by_chapter,
    }


def run(episodes: list[dict], overlap_s: float, budget: int | None) -> dict:
    scored = []
    for episode in episodes:
        by_chapter = episode.get("_by_chapter")
        if by_chapter is None:
            unsplit = episode.get("unsplit") or {}
            by_chapter = {}
            for chapter in episode.get("chapters") or []:
                cid = str(chapter.get("chapter_id"))
                by_chapter[cid] = {
                    "summary_points": [
                        row
                        for row in unsplit.get("summary_points") or []
                        if str(row.get("chapter_id")) == cid
                    ],
                    "pull_quotes": [
                        row
                        for row in unsplit.get("pull_quotes") or []
                        if str(row.get("chapter_id")) == cid
                    ],
                    "decisions": [
                        row
                        for row in unsplit.get("decisions") or []
                        if str(row.get("chapter_id")) == cid
                    ],
                }
        fake = fake_model_from_payload(by_chapter)
        result = run_split_offline(
            chapters=episode["chapters"],
            segments=episode["segments"],
            agenda_text=episode.get("agenda_text") or "",
            episode_uid=episode["episode_uid"],
            provider_model="offline-fake",
            fake_model=fake,
            budget=budget or 90_000,
            overhead_tokens=4_000,
            overlap_s=overlap_s,
        )
        scored.append(
            {
                "episode_uid": episode["episode_uid"],
                "unsplit": episode.get("unsplit") or {},
                "split": result,
                "segments": episode["segments"],
                "chapter_ids": [str(c.get("chapter_id")) for c in episode["chapters"]],
            }
        )
    return score_run(scored)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="Run the built-in demo episode.")
    parser.add_argument("--input", type=Path, help="Episode JSON list (see module docstring).")
    parser.add_argument("--out", type=Path, help="Where to write scores.json.")
    parser.add_argument("--overlap-s", type=float, default=DEFAULT_OVERLAP_S)
    parser.add_argument("--budget", type=int, default=None)
    args = parser.parse_args()
    if args.demo:
        episodes = [_demo_episode()]
    elif args.input:
        episodes = json.loads(args.input.read_text(encoding="utf-8"))
    else:
        parser.error("give --demo or --input")
    report = run(episodes, args.overlap_s, args.budget)
    report["set_hash"] = set_hash([str(ep["episode_uid"]) for ep in episodes])
    report["config"] = {
        "overlap_s": args.overlap_s,
        "budget": args.budget,
        "live_calls": 0,
        "note": "offline mechanical scoring only; judge checks need the live arms",
    }
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
