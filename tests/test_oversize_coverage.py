"""The coverage lines of the over-cap hand score (review/65 section 16)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCORER = (
    Path(__file__).resolve().parents[1]
    / "evals"
    / "chapter-locator"
    / "manual-review-v2"
    / "score_oversize_verdicts.py"
)


def load():
    spec = importlib.util.spec_from_file_location("score_oversize_verdicts", SCORER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def row(item: int, start: float, verdict: str | None) -> dict:
    return {"item": item, "start": start, "verdict": verdict, "distance": 0.0}


def test_confirmed_times_keeps_every_true_time():
    scorer = load()
    per_arm = {
        "split": [row(3, 100.0, "true"), row(4, 200.0, "false")],
        "single": [row(3, 130.0, "true"), row(4, 210.0, "true")],
    }
    times = scorer.confirmed_times(per_arm)
    assert times == {3: [100.0, 130.0], 4: [210.0]}


def test_coverage_counts_an_item_once_inside_the_tolerance():
    scorer = load()
    times = {3: [100.0], 4: [500.0]}
    inside = [row(3, 100.0 + 59.0, "false")]
    outside = [row(3, 100.0 + 61.0, "false")]
    assert scorer.coverage(inside, times) == (1, 2)
    assert scorer.coverage(outside, times) == (0, 2)
    # a second anchor for the same item must not count twice
    assert scorer.coverage([row(3, 90.0, "true"), row(3, 105.0, "true")], times) == (1, 2)


def test_contradictions_flags_two_true_times_further_apart_than_two_windows():
    scorer = load()
    assert scorer.contradictions({5: [100.0, 250.0], 6: [100.0, 200.0]}) == [5]
