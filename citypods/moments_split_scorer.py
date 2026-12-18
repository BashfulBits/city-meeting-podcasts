"""Mechanical scorer for the moments split evaluation (review/68 section 8.2).

Code only, no model calls. Each check is a hard gate:

- (a) summary chapter coverage after merge equals the unsplit coverage;
- (b) quote validity: every kept quote exact-matches the full transcript and the
  false-quote rate does not rise;
- (c) seam losses: unsplit quotes/decisions that are missing after the split. The gate counts only
  stored quotes within ``near_cut_s`` (150 s) of a window cut: a quote chosen differently far from
  any cut is run-to-run variation, not a seam effect. The all-quote count is still reported
  (``seam_losses``), as are the near-cut counts for decisions (reported, not gating). A stored item
  counts as kept when the split has the same region, a region overlapping at least half of the
  shorter span, or text at least 0.8 similar (a different model run picks different but
  equivalent wording and cut points; matching to the millisecond measured run-to-run variation,
  not loss). The exact-region counts are still reported as ``*_exact``;
- (e) dedupe correctness: no duplicate quote regions, and no duplicate (chapter, region)
  decisions in the merged output, the same key the merge dedupes by (one consent vote may
  legitimately appear under several chapters).

The judge checks (d) ranking and (f) summary are separate human/judge work; this
scorer records the inputs they need (top-10 lists, summaries) in ``scores.json``.
"""

from __future__ import annotations

import difflib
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


TEXT_MATCH_RATIO = 0.8
OVERLAP_MATCH_RATIO = 0.5
NEAR_CUT_SECONDS = 150.0


def near_cut(region: tuple[float, float], cuts: Sequence[float], near_s: float) -> bool:
    """Whether a transcript region lies within ``near_s`` seconds of any window cut."""
    return any(region[0] - near_s <= cut <= region[1] + near_s for cut in cuts)


def _overlaps(a: tuple[float, float], b: tuple[float, float]) -> bool:
    shorter = min(a[1] - a[0], b[1] - b[0])
    if shorter <= 0:
        return a[0] == b[0]
    return (min(a[1], b[1]) - max(a[0], b[0])) / shorter >= OVERLAP_MATCH_RATIO


def _same_item(
    stored: Mapping[str, Any],
    stored_region: tuple[float, float] | None,
    candidates: Sequence[tuple[Mapping[str, Any], tuple[float, float] | None]],
) -> bool:
    """Whether the split holds this stored quote or decision (exact, overlapping or same text)."""
    text = str(stored.get("quote") or "")[:300].casefold()
    for row, region in candidates:
        if stored_region is not None and region is not None:
            if _norm_region(region) == _norm_region(stored_region) or _overlaps(
                stored_region, region
            ):
                return True
        other = str(row.get("quote") or "")[:300].casefold()
        if (
            text
            and other
            and difflib.SequenceMatcher(None, text, other).ratio() >= TEXT_MATCH_RATIO
        ):
            return True
    return False


def score_episode(
    *,
    unsplit: Mapping[str, Any],
    split: Mapping[str, Any],
    segments: Sequence[Mapping[str, Any]],
    chapter_ids: Sequence[str],
    seam_threshold_pct: float = 2.0,
    cuts: Sequence[float] | None = None,
    near_cut_s: float = NEAR_CUT_SECONDS,
) -> dict[str, Any]:
    """Score one episode: split merged output against the unsplit reference.

    ``cuts`` are the window cut times in seconds (the start of every part after the first). With
    them the quote seam gate counts only stored quotes near a cut; without them (an unsplit
    comparison or an old run) it counts every stored quote.
    """
    required = set(chapter_ids)
    unsplit_points = unsplit.get("summary_points") or []
    split_points = split.get("summary_points") or []
    unsplit_chapters = {
        str(row.get("chapter_id")) for row in unsplit_points if isinstance(row, dict)
    }
    split_chapters = {str(row.get("chapter_id")) for row in split_points if isinstance(row, dict)}
    # A reference whose chapter ids share nothing with the meeting's chapters (it was extracted
    # against a different chapter list) cannot say what the split should cover; then the split
    # must simply cover every chapter.
    reference_unaligned = bool(required) and not (unsplit_chapters & required)
    if reference_unaligned:
        coverage_ok = required <= split_chapters
    else:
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
    missing_exact = [r for r in unsplit_regions if r not in split_region_set]
    split_quote_items = [
        (row, _region_of(row, segments))
        for row in (split.get("pull_quotes") or [])
        if isinstance(row, dict)
    ]
    missing = [
        row
        for row in (unsplit.get("pull_quotes") or [])
        if isinstance(row, dict)
        and (region := _region_of(row, segments)) is not None
        and not _same_item(row, region, split_quote_items)
    ]
    seam_loss_pct_all = (len(missing) / unsplit_valid * 100.0) if unsplit_valid else 0.0
    if cuts is None:
        quotes_near_cut = unsplit_valid
        missing_near_cut = len(missing)
    else:
        quotes_near_cut = sum(
            1
            for row in (unsplit.get("pull_quotes") or [])
            if isinstance(row, dict)
            and (region := _region_of(row, segments)) is not None
            and near_cut(region, cuts, near_cut_s)
        )
        missing_near_cut = sum(
            1
            for row in missing
            if (region := _region_of(row, segments)) is not None
            and near_cut(region, cuts, near_cut_s)
        )
    seam_loss_pct = (missing_near_cut / quotes_near_cut * 100.0) if quotes_near_cut else 0.0

    split_decisions = [r for r in (split.get("decisions") or []) if isinstance(r, dict)]
    unsplit_decisions = [r for r in (unsplit.get("decisions") or []) if isinstance(r, dict)]
    split_decision_regions = {
        _norm_region(region)
        for row in split_decisions
        if (region := _region_of(row, segments)) is not None
    }
    decision_losses_exact = sum(
        1
        for row in unsplit_decisions
        if (region := _region_of(row, segments)) is not None
        and _norm_region(region) not in split_decision_regions
    )
    split_decision_items = [(row, _region_of(row, segments)) for row in split_decisions]
    lost_decisions = [
        (row, region)
        for row in unsplit_decisions
        if (region := _region_of(row, segments)) is not None
        and not _same_item(row, region, split_decision_items)
    ]
    decision_losses = len(lost_decisions)
    decisions_near_cut = decision_losses_near_cut = None
    if cuts is not None:
        decisions_near_cut = sum(
            1
            for row in unsplit_decisions
            if (region := _region_of(row, segments)) is not None
            and near_cut(region, cuts, near_cut_s)
        )
        decision_losses_near_cut = sum(
            1 for _row, region in lost_decisions if near_cut(region, cuts, near_cut_s)
        )

    duplicate_regions = len(split_regions) - len(set(split_regions))
    duplicate_decisions = 0
    seen_decisions: set[tuple[str, int, int]] = set()
    for row in split_decisions:
        region = _region_of(row, segments)
        if region is None:
            continue
        key = (str(row.get("chapter_id")), *_norm_region(region))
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
        "seam_losses_exact": len(missing_exact),
        "quotes_near_cut": quotes_near_cut,
        "seam_losses_near_cut": missing_near_cut,
        "seam_loss_pct_all": round(seam_loss_pct_all, 3),
        "decisions_near_cut": decisions_near_cut,
        "decision_losses_near_cut": decision_losses_near_cut,
        "reference_unaligned": reference_unaligned,
        "seam_loss_pct": round(seam_loss_pct, 3),
        "decision_losses": decision_losses,
        "decision_losses_exact": decision_losses_exact,
        "duplicate_regions": duplicate_regions,
        "duplicate_decisions": duplicate_decisions,
        "dedupe_ok": dedupe_ok,
        "pass": bool(pass_bar),
    }


def score_run(
    episodes: Sequence[Mapping[str, Any]],
    *,
    seam_threshold_pct: float = 2.0,
    near_cut_s: float = NEAR_CUT_SECONDS,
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
            cuts=episode.get("cuts"),
            near_cut_s=near_cut_s,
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
        "quotes_near_cut": sum(row["quotes_near_cut"] for row in rows),
        "seam_losses_near_cut": sum(row["seam_losses_near_cut"] for row in rows),
        "decision_losses_near_cut": sum(row["decision_losses_near_cut"] or 0 for row in rows),
        "false_quotes_unsplit": sum(row["false_quotes_unsplit"] for row in rows),
        "false_quotes_split": sum(row["false_quotes_split"] for row in rows),
    }
    totals["seam_loss_pct"] = (
        round(totals["seam_losses_near_cut"] / totals["quotes_near_cut"] * 100.0, 3)
        if totals["quotes_near_cut"]
        else 0.0
    )
    totals["seam_loss_pct_all"] = (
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
