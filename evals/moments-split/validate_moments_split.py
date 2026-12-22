#!/usr/bin/env python3
"""Deterministic offline validation run for the moments split (review/68 section 8).

No model calls and no network. This builds a fixed synthetic validation set with real
transcript-shaped segments and exercises the production planner, code merge, dedupe,
and mechanical scorer on:

1. a three-chapter split with no items near the cut (pass);
2. a four-chapter split with a quote and a decision near the cut (pass, non-vacuous
   near-cut gate);
3. a split where a quote repeats across parts (dedupe pass);
4. a missing-chapter part answer (hard error);
5. a split that loses a near-cut quote and decision (gate fails);
6. a split with an invented quote (validity gate fails).

It records the score summary in ``results-validation.json``. This is a validation of the
planner, merge, dedupe, and gates, not a live model-quality round (judge checks d/f are
not part of the mechanical scorer).

Usage:
    python evals/moments-split/validate_moments_split.py
    python evals/moments-split/validate_moments_split.py --out /tmp/validation.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from citypods.moments_split import DEFAULT_OVERLAP_S, plan_moment_windows  # noqa: E402
from citypods.moments_split_eval import fake_model_from_payload, run_split_offline  # noqa: E402
from citypods.moments_split_scorer import score_episode, set_hash  # noqa: E402

BUDGET = 3_000
OVERHEAD_TOKENS = 300
OVERLAP_S = DEFAULT_OVERLAP_S
SEAM_THRESHOLD_PCT = 2.0


_WORDS = (
    "civic",
    "budget",
    "harbor",
    "transit",
    "library",
    "zoning",
    "water",
    "parks",
    "school",
    "housing",
    "clerk",
    "council",
    "motion",
    "vote",
    "public",
    "record",
    "plan",
    "grant",
    "permit",
    "street",
    "bridge",
    "lighting",
    "drainage",
    "police",
    "fire",
    "health",
    "senior",
    "youth",
    "arts",
    "museum",
    "tax",
    "fee",
    "contract",
    "vendor",
    "study",
    "report",
    "hearing",
    "appeal",
    "district",
    "boundary",
)


def _segments(count: int = 60, *, step: float = 20.0) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index in range(count):
        start = index * step
        words = " ".join(_WORDS[(index * 7 + offset * 11) % len(_WORDS)] for offset in range(24))
        text = f"Segment {index:03d}: {words} item{index:03d} ref{(index * 17) % 97:02d}."
        rows.append({"start": start, "end": start + step * 0.75, "text": text})
    return rows


def _chapters(count: int) -> list[dict[str, Any]]:
    titles = (
        "Call to order",
        "Consent agenda",
        "Zoning case",
        "Budget hearing",
        "Public comment",
        "Adjournment",
    )
    width = 400.0
    return [
        {
            "chapter_id": f"c{index}",
            "title": titles[index % len(titles)],
            "start": index * width,
            "end": (index + 1) * width,
        }
        for index in range(count)
    ]


def _row(
    chapters: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    *,
    chapter_id: str,
    quote_index: int | None = None,
    decision_index: int | None = None,
) -> dict[str, Any]:
    base: dict[str, Any] = {"chapter_id": chapter_id}
    if quote_index is not None:
        base.update(
            {
                "quote": segments[quote_index]["text"],
                "quality_score": 0.8,
                "confidence": 0.8,
                "why": "Validation quote.",
            }
        )
    if decision_index is not None:
        base.update(
            {
                "decision_type": "approved",
                "quote": segments[decision_index]["text"],
                "confidence": 0.9,
                "explanation": "Validation decision.",
            }
        )
    return base


def _payload(by_chapter: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "episode_summary": "",
        "summary_points": [row for rows in by_chapter.values() for row in rows["summary_points"]],
        "pull_quotes": [row for rows in by_chapter.values() for row in rows["pull_quotes"]],
        "decisions": [row for rows in by_chapter.values() for row in rows["decisions"]],
    }


def _run_case(
    *,
    name: str,
    chapters: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    unsplit_by_chapter: dict[str, dict[str, Any]],
    fake_by_chapter: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], list[float]]:
    windows = plan_moment_windows(
        chapters,
        segments,
        budget=BUDGET,
        overhead_tokens=OVERHEAD_TOKENS,
        overlap_s=OVERLAP_S,
    )
    cuts = [window.start for window in windows[1:]]
    split = run_split_offline(
        chapters=chapters,
        segments=segments,
        agenda_text="Synthetic validation agenda.",
        episode_uid=name,
        provider_model="offline-validation",
        fake_model=fake_model_from_payload(fake_by_chapter),
        budget=BUDGET,
        overhead_tokens=OVERHEAD_TOKENS,
        overlap_s=OVERLAP_S,
    )
    if "error" in split:
        return {"error": split["error"], "windows": len(windows)}, cuts
    score = score_episode(
        unsplit=_payload(unsplit_by_chapter),
        split=split,
        segments=segments,
        chapter_ids=[str(row["chapter_id"]) for row in chapters],
        seam_threshold_pct=SEAM_THRESHOLD_PCT,
        cuts=cuts,
    )
    score["windows"] = len(windows)
    score["quotes_split_rows"] = len(split.get("pull_quotes") or [])
    score["decisions_split_rows"] = len(split.get("decisions") or [])
    return score, cuts


def _base_case() -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    chapters = _chapters(3)
    segments = _segments(60)
    by_chapter = {
        "c0": {
            "summary_points": [{"chapter_id": "c0", "text": "Call to order.", "confidence": 0.9}],
            "pull_quotes": [_row(chapters, segments, chapter_id="c0", quote_index=2)],
            "decisions": [],
        },
        "c1": {
            "summary_points": [
                {"chapter_id": "c1", "text": "Consent agenda approved.", "confidence": 0.9}
            ],
            "pull_quotes": [_row(chapters, segments, chapter_id="c1", quote_index=25)],
            "decisions": [
                _row(chapters, segments, chapter_id="c1", decision_index=26),
            ],
        },
        "c2": {
            "summary_points": [
                {"chapter_id": "c2", "text": "Zoning case heard.", "confidence": 0.9}
            ],
            "pull_quotes": [_row(chapters, segments, chapter_id="c2", quote_index=50)],
            "decisions": [
                _row(chapters, segments, chapter_id="c2", decision_index=51),
            ],
        },
    }
    return chapters, segments, by_chapter


def _near_cut_case() -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]
]:
    chapters = _chapters(4)
    segments = _segments(80)
    by_chapter = {
        "c0": {
            "summary_points": [{"chapter_id": "c0", "text": "Call to order.", "confidence": 0.9}],
            "pull_quotes": [_row(chapters, segments, chapter_id="c0", quote_index=2)],
            "decisions": [],
        },
        "c1": {
            "summary_points": [
                {"chapter_id": "c1", "text": "Consent agenda approved.", "confidence": 0.9}
            ],
            "pull_quotes": [_row(chapters, segments, chapter_id="c1", quote_index=38)],
            "decisions": [_row(chapters, segments, chapter_id="c1", decision_index=39)],
        },
        "c2": {
            "summary_points": [
                {"chapter_id": "c2", "text": "Zoning case heard.", "confidence": 0.9}
            ],
            "pull_quotes": [],
            "decisions": [],
        },
        "c3": {
            "summary_points": [
                {"chapter_id": "c3", "text": "Budget hearing opened.", "confidence": 0.9}
            ],
            "pull_quotes": [_row(chapters, segments, chapter_id="c3", quote_index=60)],
            "decisions": [],
        },
    }
    return chapters, segments, by_chapter


def build_report() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []

    # 1. Base split with items far from the cut.
    chapters, segments, by_chapter = _base_case()
    score, cuts = _run_case(
        name="base-three-chapter-split",
        chapters=chapters,
        segments=segments,
        unsplit_by_chapter=by_chapter,
        fake_by_chapter=by_chapter,
    )
    rows.append(
        {
            "name": "base-three-chapter-split",
            "expected": "pass",
            "ok": bool(score.get("pass")),
            "windows": len(
                plan_moment_windows(
                    chapters,
                    segments,
                    budget=BUDGET,
                    overhead_tokens=OVERHEAD_TOKENS,
                    overlap_s=OVERLAP_S,
                )
            ),
            "cuts": cuts,
            "score": score,
        }
    )

    # 2. Near-cut quote and decision: pass, and the near-cut gate must not be vacuous.
    chapters, segments, by_chapter = _near_cut_case()
    score, cuts = _run_case(
        name="near-cut-quote-and-decision",
        chapters=chapters,
        segments=segments,
        unsplit_by_chapter=by_chapter,
        fake_by_chapter=by_chapter,
    )
    rows.append(
        {
            "name": "near-cut-quote-and-decision",
            "expected": "pass",
            "ok": bool(
                score.get("pass")
                and score.get("quotes_near_cut", 0) >= 1
                and score.get("seam_losses_near_cut") == 0
                and score.get("decisions_near_cut", 0) >= 1
                and score.get("decision_losses_near_cut") == 0
            ),
            "windows": score.get("windows"),
            "cuts": cuts,
            "score": score,
        }
    )

    # 3. Duplicate quote across parts: dedupe must keep one and pass.
    chapters, segments, by_chapter = _base_case()
    unsplit_dedupe = json.loads(json.dumps(by_chapter))
    unsplit_dedupe["c2"]["pull_quotes"] = []
    duplicate_by_chapter = json.loads(json.dumps(unsplit_dedupe))
    duplicate_by_chapter["c2"]["pull_quotes"] = [
        _row(chapters, segments, chapter_id="c2", quote_index=25)
    ]
    score, cuts = _run_case(
        name="dedupe-cross-part-quote",
        chapters=chapters,
        segments=segments,
        unsplit_by_chapter=unsplit_dedupe,
        fake_by_chapter=duplicate_by_chapter,
    )
    rows.append(
        {
            "name": "dedupe-cross-part-quote",
            "expected": "pass",
            "ok": bool(
                score.get("pass")
                and score.get("dedupe_ok")
                and score.get("duplicate_regions") == 0
                and score.get("quotes_split") == 2
            ),
            "windows": score.get("windows"),
            "cuts": cuts,
            "score": score,
        }
    )

    # 4. Negative control: a part omits a chapter summary point.
    chapters, segments, by_chapter = _base_case()
    missing_chapter = json.loads(json.dumps(by_chapter))
    missing_chapter.pop("c2")
    score, cuts = _run_case(
        name="missing-chapter-control",
        chapters=chapters,
        segments=segments,
        unsplit_by_chapter=by_chapter,
        fake_by_chapter=missing_chapter,
    )
    rows.append(
        {
            "name": "missing-chapter-control",
            "expected": "error:summary-chapter-coverage",
            "ok": score.get("error") == "summary-chapter-coverage",
            "windows": score.get("windows"),
            "cuts": cuts,
            "score": score,
        }
    )

    # 5. Negative control: drop the near-cut quote and decision from the split.
    chapters, segments, by_chapter = _near_cut_case()
    dropped_near_cut = json.loads(json.dumps(by_chapter))
    dropped_near_cut["c1"]["pull_quotes"] = []
    dropped_near_cut["c1"]["decisions"] = []
    score, cuts = _run_case(
        name="near-cut-loss-control",
        chapters=chapters,
        segments=segments,
        unsplit_by_chapter=by_chapter,
        fake_by_chapter=dropped_near_cut,
    )
    rows.append(
        {
            "name": "near-cut-loss-control",
            "expected": "fail",
            "ok": bool(
                score.get("pass") is False
                and score.get("seam_losses_near_cut", 0) >= 1
                and score.get("decision_losses", 0) >= 1
            ),
            "windows": score.get("windows"),
            "cuts": cuts,
            "score": score,
        }
    )

    # 6. Negative control: add an invented quote to the scored split payload.
    chapters, segments, by_chapter = _base_case()
    split = run_split_offline(
        chapters=chapters,
        segments=segments,
        agenda_text="Synthetic validation agenda.",
        episode_uid="invented-quote-control",
        provider_model="offline-validation",
        fake_model=fake_model_from_payload(by_chapter),
        budget=BUDGET,
        overhead_tokens=OVERHEAD_TOKENS,
        overlap_s=OVERLAP_S,
    )
    # The production normalizer drops unmatchable candidates; inject one directly to prove
    # the scorer's validity gate rejects an invented quote if one reaches the merged payload.
    split["pull_quotes"] = list(split.get("pull_quotes") or []) + [
        {"quote": "zzzxq never spoken words in this validation meeting", "chapter_id": "c0"}
    ]
    score = score_episode(
        unsplit=_payload(by_chapter),
        split=split,
        segments=segments,
        chapter_ids=[str(row["chapter_id"]) for row in chapters],
        seam_threshold_pct=SEAM_THRESHOLD_PCT,
        cuts=[],
    )
    rows.append(
        {
            "name": "invented-quote-control",
            "expected": "fail",
            "ok": bool(score.get("pass") is False and score.get("validity_ok") is False),
            "windows": split.get("windows"),
            "cuts": [],
            "score": score,
        }
    )

    positives = [row for row in rows if row["expected"] == "pass"]
    negatives = [row for row in rows if row["expected"] != "pass"]
    return {
        "config": {
            "budget": BUDGET,
            "overhead_tokens": OVERHEAD_TOKENS,
            "overlap_s": OVERLAP_S,
            "seam_threshold_pct": SEAM_THRESHOLD_PCT,
            "live_calls": 0,
            "note": "Deterministic offline validation; the fake model answers from stored "
            "per-chapter rows, so this checks planner/merge/dedupe/gates, not model quality.",
        },
        "set_hash": set_hash([row["name"] for row in rows]),
        "scenarios": rows,
        "totals": {
            "scenarios": len(rows),
            "ok": sum(1 for row in rows if row["ok"]),
            "positive": len(positives),
            "positive_passed": sum(1 for row in positives if row["ok"]),
            "negative_controls": len(negatives),
            "negative_controls_caught": sum(1 for row in negatives if row["ok"]),
            "all_ok": all(row["ok"] for row in rows),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=HERE / "results-validation.json",
        help="Where to write the validation score summary.",
    )
    args = parser.parse_args()
    report = build_report()
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["totals"]["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
