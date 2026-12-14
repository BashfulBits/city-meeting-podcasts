"""Mechanical scorer for the moments split evaluation (review/68 section 8.2).

Code only, no model calls. Each check is a hard gate:

- (a) summary chapter coverage after merge equals the unsplit coverage;
- (b) quote validity: every kept quote exact-matches the full transcript and the
  false-quote rate does not rise;
- (c) seam losses: unsplit quotes/decisions whose transcript region is missing after
  the split, counted by region;
- (e) dedupe correctness: no duplicate transcript regions in the merged output.

The judge checks (d) ranking and (f) summary are separate human/judge work; this
scorer records the inputs they need (top-10 lists, summaries) in ``scores.json``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from citypods.moments import transcript_region


def _region_of(
    row: Mapping[str, Any], segments: Sequence[Mapping[str, Any]]
) -> tuple[float, float] | None:
    region = transcript_region(str(row.get("quote") or ""), segments)
    if region is not None:
        return region
    if isinstance(row.get("quote_start"), int | float) and isinstance(
        row.get("quote_end"), int | float
    ):
        return float(row["quote_start"]), float(row["quote_end"])
    if isinstance(row.get("start"), int | float) and isinstance(row.get("end"), int | float):
        return float(row["start"]), float(row["end"])
    return None


def _norm_region(region: tuple[float, float]) -> tuple[int, int]:
    return (round(region[0] * 1000), round(region[1] * 1000))


def score_episode(
    *,
    unsplit: Mapping[str, Any],
    split: Mapping[str, Any],
    segments: Sequence[Mapping[str, Any]],
    chapter_ids: Sequence[str],
    seam_threshold_pct: float = 2.0,
) -> dict[str, Any]:
    """Score one episode: split merged output against the unsplit reference."""
    required = set(chapter_ids)
    unsplit_points = unsplit.get("summary_points") or []
    split_points = split.get("summary_points") or []
    unsplit_chapters = {
        str(row.get("chapter_id")) for row in unsplit_points if isinstance(row, dict)
    }
    split_chapters = {str(row.get("chapter_id")) for row in split_points if isinstance(row, dict)}
    coverage_ok = (required - split_chapters) == (required - unsplit_chapters) and (
        not required or unsplit_chapters == required or split_chapters == required
    )

    def valid_quotes(payload: Mapping[str, Any]) -> tuple[int, list[tuple[int, int]]]:
        valid = 0
        regions: list[tuple[int, int]] = []
        for row in payload.get("pull_quotes") or []:
            if not isinstance(row, dict):
                continue
            region = _region_of(row, segments)
            if region is not None:
                valid += 1
                regions.append(_norm_region(region))
        return valid, regions

    unsplit_valid, unsplit_regions = valid_quotes(unsplit)
    split_valid, split_regions = valid_quotes(split)
    unsplit_total = len([r for r in (unsplit.get("pull_quotes") or []) if isinstance(r, dict)])
    split_total = len([r for r in (split.get("pull_quotes") or []) if isinstance(r, dict)])
    false_unsplit = unsplit_total - unsplit_valid
    false_split = split_total - split_valid
    validity_ok = false_split <= false_unsplit

    split_region_set = set(split_regions)
    missing = [r for r in unsplit_regions if r not in split_region_set]
    seam_loss_pct = (len(missing) / unsplit_valid * 100.0) if unsplit_valid else 0.0

    split_decisions = [r for r in (split.get("decisions") or []) if isinstance(r, dict)]
    unsplit_decisions = [r for r in (unsplit.get("decisions") or []) if isinstance(r, dict)]
    split_decision_regions = {
        _norm_region(region)
        for row in split_decisions
        if (region := _region_of(row, segments)) is not None
    }
    decision_losses = sum(
        1
        for row in unsplit_decisions
        if (region := _region_of(row, segments)) is not None
        and _norm_region(region) not in split_decision_regions
    )

    duplicate_regions = len(split_regions) - len(set(split_regions))
    duplicate_decisions = 0
    seen_decisions: set[tuple[int, int]] = set()
    for row in split_decisions:
        region = _region_of(row, segments)
        if region is None:
            continue
        key = _norm_region(region)
        if key in seen_decisions:
            duplicate_decisions += 1
        seen_decisions.add(key)
    dedupe_ok = duplicate_regions == 0 and duplicate_decisions == 0

    pass_bar = (
        coverage_ok
        and validity_ok
        and seam_loss_pct <= seam_threshold_pct
        and decision_losses == 0
        and dedupe_ok
    )
    return {
        "coverage_ok": coverage_ok,
        "unsplit_summary_chapters": sorted(unsplit_chapters),
        "split_summary_chapters": sorted(split_chapters),
        "validity_ok": validity_ok,
        "false_quotes_unsplit": false_unsplit,
        "false_quotes_split": false_split,
        "quotes_unsplit": unsplit_valid,
        "quotes_split": split_valid,
        "seam_losses": len(missing),
        "seam_loss_pct": round(seam_loss_pct, 3),
        "decision_losses": decision_losses,
        "duplicate_regions": duplicate_regions,
        "duplicate_decisions": duplicate_decisions,
        "dedupe_ok": dedupe_ok,
        "pass": bool(pass_bar),
    }


def score_run(
    episodes: Sequence[Mapping[str, Any]],
    *,
    seam_threshold_pct: float = 2.0,
) -> dict[str, Any]:
    """Aggregate per-episode mechanical scores into one run breakdown."""
    rows: list[dict[str, Any]] = []
    for episode in episodes:
        row = score_episode(
            unsplit=episode.get("unsplit") or {},
            split=episode.get("split") or {},
            segments=episode.get("segments") or [],
            chapter_ids=episode.get("chapter_ids") or [],
            seam_threshold_pct=seam_threshold_pct,
        )
        row["episode_uid"] = episode.get("episode_uid")
        rows.append(row)
    totals = {
        "episodes": len(rows),
        "passed": sum(1 for row in rows if row["pass"]),
        "coverage_failures": sum(1 for row in rows if not row["coverage_ok"]),
        "validity_failures": sum(1 for row in rows if not row["validity_ok"]),
        "dedupe_failures": sum(1 for row in rows if not row["dedupe_ok"]),
        "decision_loss_episodes": sum(1 for row in rows if row["decision_losses"] > 0),
        "quotes_unsplit": sum(row["quotes_unsplit"] for row in rows),
        "quotes_split": sum(row["quotes_split"] for row in rows),
        "seam_losses": sum(row["seam_losses"] for row in rows),
        "false_quotes_unsplit": sum(row["false_quotes_unsplit"] for row in rows),
        "false_quotes_split": sum(row["false_quotes_split"] for row in rows),
    }
    totals["seam_loss_pct"] = (
        round(totals["seam_losses"] / totals["quotes_unsplit"] * 100.0, 3)
        if totals["quotes_unsplit"]
        else 0.0
    )
    totals["pass"] = totals["passed"] == totals["episodes"] and totals["episodes"] > 0
    return {"totals": totals, "episodes": rows}


def set_hash(episode_uids: Sequence[str]) -> str:
    """Content hash of a frozen set's episode list (section 8.1)."""
    digest = hashlib.sha256(json.dumps(sorted(episode_uids)).encode()).hexdigest()
    return digest[:24]


__all__ = ["score_episode", "score_run", "set_hash"]
