"""Offline split-vs-unsplit harness for review/68 section 8.

No live model calls. The caller supplies a stored unsplit moments payload per
episode (the reference) and a fake model that answers each part from the part's
own text. The harness:

1. plans windows with the production planner,
2. runs each part through the fake model and validates it per part,
3. merges in code exactly as the stage does,
4. scores the merged output against the stored unsplit reference.

This measures the window plan, the code merge, dedupe, and seam loss on stored
data. It does not measure model quality: the fake model returns canned rows.
Real quality needs the live arms in section 8.5, which need budget approval.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from citypods.moments import (
    ensure_moment_contract,
    normalize_decision_candidate,
    normalize_quote_candidate,
    response_payload,
)
from citypods.moments_split import (
    DEFAULT_OVERLAP_S,
    PartAnswer,
    apply_ranking,
    build_split_part_messages,
    chapter_segment_bounds,
    dedupe_pull_quotes,
    merge_decisions,
    merge_summary_points,
    plan_moment_windows,
)
from citypods.moments_split_scorer import score_episode

FakeModel = Callable[[list[dict[str, Any]]], Mapping[str, Any]]


def _payload_from_output(output: Mapping[str, Any]) -> dict[str, Any]:
    ensure_moment_contract()
    return response_payload(output)


def run_split_offline(
    *,
    chapters: Sequence[Mapping[str, Any]],
    segments: Sequence[Mapping[str, Any]],
    agenda_text: str,
    episode_uid: str,
    provider_model: str,
    fake_model: FakeModel,
    budget: int,
    overhead_tokens: int,
    overlap_s: float = DEFAULT_OVERLAP_S,
    fixed_parts: int | None = None,
    recipe: str = "offline",
    cost_model: str | None = None,
) -> dict[str, Any]:
    """Run the offline split for one episode; return the merged payload shape."""
    windows = plan_moment_windows(
        chapters,
        segments,
        budget=budget,
        overhead_tokens=overhead_tokens,
        overlap_s=overlap_s,
        fixed_parts=fixed_parts,
        cost_model=cost_model,
    )
    answers: list[PartAnswer] = []
    for window in windows:
        part_segments = list(segments[window.seg_first : window.seg_last])
        transcript_text = " ".join(str(row.get("text") or "") for row in part_segments)
        messages = build_split_part_messages(
            window,
            chapter_rows=chapters,
            transcript_text=transcript_text,
            agenda_text=agenda_text,
        )
        output = fake_model(messages)
        payload = _payload_from_output(output)
        required = {str(row.get("chapter_id")) for row in chapters[window.first : window.last]}
        summary_by_chapter = {
            str(row.get("chapter_id")): row
            for row in payload.get("summary_points", [])
            if isinstance(row, dict)
        }
        if required and not required <= set(summary_by_chapter):
            return {"error": "summary-chapter-coverage", "window": window.part}
        points = tuple(
            {
                "chapter_id": row["chapter_id"],
                "text": row["text"],
                "confidence": row.get("confidence", 0.0),
            }
            for row in summary_by_chapter.values()
        )
        quotes: list[dict[str, Any]] = []
        for raw in payload.get("pull_quotes", []):
            if not isinstance(raw, dict):
                continue
            normalized = normalize_quote_candidate(
                raw,
                episode_uid=episode_uid,
                provider_model=provider_model,
                recipe=recipe,
                meeting_family="default",
                transcript_segments=list(segments),
                transcript_words=None,
            )
            if normalized:
                quotes.append(normalized)
        decisions = tuple(
            normalized
            for row in payload.get("decisions", [])
            if isinstance(row, dict)
            if (
                normalized := normalize_decision_candidate(
                    row,
                    provider_model=provider_model,
                    transcript_segments=list(segments),
                    transcript_words=None,
                )
            )
            is not None
        )
        answers.append(
            PartAnswer(
                window=window,
                payload=payload,
                summary_points=points,
                pull_quotes=tuple(quotes),
                decisions=decisions,
                recipe_hash=recipe,
                model=provider_model,
            )
        )
    chapter_order = [str(row.get("chapter_id")) for row in chapters]
    summary_points = merge_summary_points(
        answers,
        chapter_order=chapter_order,
        chapter_segment_bounds=chapter_segment_bounds(chapters, segments),
    )
    deduped = dedupe_pull_quotes(
        [quote for answer in answers for quote in answer.pull_quotes], list(segments)
    )
    ranked_ids = [str(row.get("candidate_id") or "") for row in deduped]
    final_quotes = apply_ranking(ranked_ids, deduped)
    return {
        "episode_summary": "",
        "summary_points": summary_points,
        "pull_quotes": final_quotes,
        "decisions": merge_decisions(answers, list(segments)),
        "windows": len(windows),
    }


def compare_offline(
    *,
    chapters: Sequence[Mapping[str, Any]],
    segments: Sequence[Mapping[str, Any]],
    agenda_text: str,
    episode_uid: str,
    unsplit_payload: Mapping[str, Any],
    fake_model: FakeModel,
    budget: int,
    overhead_tokens: int,
    overlap_s: float = DEFAULT_OVERLAP_S,
    fixed_parts: int | None = None,
    cost_model: str | None = None,
) -> dict[str, Any]:
    """Split one episode offline and score the merge against the unsplit reference."""
    split = run_split_offline(
        chapters=chapters,
        segments=segments,
        agenda_text=agenda_text,
        episode_uid=episode_uid,
        provider_model="offline-fake",
        fake_model=fake_model,
        budget=budget,
        overhead_tokens=overhead_tokens,
        overlap_s=overlap_s,
        fixed_parts=fixed_parts,
        cost_model=cost_model,
    )
    if "error" in split:
        return {"episode_uid": episode_uid, "error": split["error"], "pass": False}
    chapter_ids = [str(row.get("chapter_id")) for row in chapters]
    score = score_episode(
        unsplit=dict(unsplit_payload),
        split=split,
        segments=list(segments),
        chapter_ids=chapter_ids,
    )
    score["episode_uid"] = episode_uid
    score["windows"] = split.get("windows")
    return score


def fake_model_from_payload(payload_by_chapter: Mapping[str, Mapping[str, Any]]) -> FakeModel:
    """Build a fake model that answers each part from canned per-chapter rows.

    The fake reads the part's chapter ids and transcript from the user message,
    then returns the union of the canned rows for those chapters. Rows whose
    quote text is not in the part transcript still return; normalization against
    the full transcript decides validity, exactly as production.
    """

    def fake(messages: list[dict[str, Any]]) -> Mapping[str, Any]:
        user = next((m.get("content") or "" for m in messages if m.get("role") == "user"), "")
        body = json.loads(str(user))
        chapter_ids = [str(row.get("chapter_id")) for row in body.get("chapters", [])]
        summary_points: list[dict[str, Any]] = []
        pull_quotes: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        for chapter_id in chapter_ids:
            rows = payload_by_chapter.get(chapter_id) or {}
            summary_points.extend(rows.get("summary_points") or [])
            pull_quotes.extend(rows.get("pull_quotes") or [])
            decisions.extend(rows.get("decisions") or [])
        payload = {
            "episode_summary": "",
            "summary_points": summary_points,
            "pull_quotes": pull_quotes,
            "decisions": decisions,
        }
        return {"choices": [{"message": {"content": json.dumps(payload)}}]}

    return fake


__all__ = ["compare_offline", "fake_model_from_payload", "run_split_offline"]
