"""Tests for the review/68 moments split: window plan, code merge, scorer, stage wiring."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from citypods.compute.base import JobResult
from citypods.models import Episode
from citypods.moments import normalize_quote_candidate
from citypods.moments_split import (
    DEFAULT_OVERLAP_S,
    MomentWindow,
    PartAnswer,
    apply_ranking,
    build_ranking_messages,
    build_split_part_messages,
    build_summary_merge_messages,
    dedupe_pull_quotes,
    merge_decisions,
    merge_recipe_hash,
    merge_summary_points,
    moments_split_enabled,
    part_budget_tokens,
    plan_moment_windows,
    resplit_window,
    split_part_recipe_hash,
    validate_ranking,
)
from citypods.moments_split_scorer import score_episode, score_run, set_hash
from citypods.stages import MomentsStage, StageContext
from tests._cas_fake import MemStorage
from tests.test_stages import _city


def _segments(count: int = 60, *, step: float = 20.0) -> list[dict]:
    rows = []
    for index in range(count):
        start = index * step
        rows.append(
            {
                "start": start,
                "end": start + step * 0.75,
                "text": f"Segment {index} discusses item {index % 6} with the clerk present now. "
            + "filler words here to grow the packet size. " * 6,
            }
        )
    return rows


def _chapters() -> list[dict]:
    return [
        {"chapter_id": "c0", "title": "Call to order", "start": 0.0, "end": 400.0},
        {"chapter_id": "c1", "title": "Consent agenda", "start": 400.0, "end": 800.0},
        {"chapter_id": "c2", "title": "Zoning case", "start": 800.0, "end": 1200.0},
    ]


def _window(**overrides) -> MomentWindow:
    values = {
        "part": 1,
        "parts": 2,
        "first": 0,
        "last": 2,
        "seg_first": 0,
        "seg_last": 30,
        "start": 0.0,
        "end": 590.0,
        "cut_before": None,
        "cut_after": 600.0,
        "overlap_s": DEFAULT_OVERLAP_S,
    }
    values.update(overrides)
    return MomentWindow(**values)


def test_part_budget_reads_lane_caps_and_stays_positive():
    budget = part_budget_tokens()
    assert budget is not None and budget > 0
    assert part_budget_tokens(("no-such-model-xyz",)) is None


def test_split_is_default_off(monkeypatch):
    monkeypatch.delenv("CITYPODS_MOMENTS_SPLIT", raising=False)
    assert moments_split_enabled() is False
    monkeypatch.setenv("CITYPODS_MOMENTS_SPLIT", "1")
    assert moments_split_enabled() is True


def test_windows_pack_whole_chapters_and_share_overlap():
    windows = plan_moment_windows(
        _chapters(), _segments(), budget=600, overhead_tokens=400, overlap_s=60.0
    )
    assert len(windows) >= 2
    owned = [(w.first, w.last) for w in windows]
    assert owned[0][0] == 0 and owned[-1][1] == 3
    assert sorted(owned) == owned
    # Adjacent windows share segments through the overlap.
    first, second = windows[0], windows[1]
    assert first.seg_last > second.seg_first


def test_windows_fit_when_transcript_is_small():
    windows = plan_moment_windows(
        _chapters(), _segments(6), budget=10**9, overhead_tokens=0
    )
    assert len(windows) == 1 and windows[0].first == 0 and windows[0].last == 3


def test_fixed_parts_forces_exact_count():
    windows = plan_moment_windows(
        _chapters(), _segments(), budget=10**9, overhead_tokens=0, fixed_parts=2
    )
    assert len(windows) == 2
    assert windows[0].first == 0 and windows[1].last == 3


def test_window_plan_rejects_empty_input():
    with pytest.raises(ValueError):
        plan_moment_windows([], _segments(), budget=1000, overhead_tokens=0)
    with pytest.raises(ValueError):
        plan_moment_windows(_chapters(), [], budget=1000, overhead_tokens=0)
    with pytest.raises(ValueError):
        plan_moment_windows(_chapters(), _segments(), budget=100, overhead_tokens=500)


def test_summary_points_union_prefers_fully_containing_part():
    # seg_owner sees every segment of c1; seg_overlap sees only its tail.
    seg_owner = _window(first=0, last=3, part=1, seg_first=0, seg_last=60)
    seg_overlap = _window(first=1, last=3, part=2, seg_first=40, seg_last=60)
    parts = (
        PartAnswer(
            window=seg_overlap,
            payload={},
            summary_points=({"chapter_id": "c1", "text": "overlap text", "confidence": 0.99},),
        ),
        PartAnswer(
            window=seg_owner,
            payload={},
            summary_points=({"chapter_id": "c1", "text": "owner text", "confidence": 0.1},),
        ),
    )
    merged = merge_summary_points(
        parts,
        chapter_order=["c0", "c1", "c2"],
        chapter_segment_bounds=[(0, 20), (20, 40), (40, 60)],
    )
    assert [row["text"] for row in merged] == ["owner text"]


def test_pull_quote_dedupe_by_region_keeps_highest_score():
    segments = _segments(10)
    base = {
        "quote": "Segment 2 discusses item 2 with the clerk present now.",
        "chapter_id": "c0",
        "quality_score": 0.5,
    }
    low = normalize_quote_candidate(
        base,
        episode_uid="ep-1",
        provider_model="fake",
        recipe="r1",
        meeting_family="default",
        transcript_segments=segments,
    )
    high = normalize_quote_candidate(
        {**base, "quality_score": 0.9, "candidate_id": "ignored"},
        episode_uid="ep-1",
        provider_model="fake",
        recipe="r2",
        meeting_family="default",
        transcript_segments=segments,
    )
    assert low and high
    deduped = dedupe_pull_quotes([low, high, low], segments)
    assert len(deduped) == 1
    assert deduped[0]["quality_score"] == 0.9


def test_decision_merge_keeps_distinct_regions_in_one_chapter():
    segments = _segments(30)
    first = {
        "chapter_id": "c1",
        "decision_type": "approved",
        "quote": "Segment 3 discusses item 3 with the clerk present now.",
        "confidence": 0.9,
    }
    second = {
        "chapter_id": "c1",
        "decision_type": "approved",
        "quote": "Segment 4 discusses item 4 with the clerk present now.",
        "confidence": 0.8,
    }
    part = PartAnswer(
        window=_window(),
        payload={},
        decisions=(first, second, first),
    )
    merged = merge_decisions((part,), segments)
    assert len(merged) == 2


def test_ranking_validation_rejects_unknown_and_duplicate_ids():
    candidates = [
        {"candidate_id": "q1", "quote": "One."},
        {"candidate_id": "q2", "quote": "Two."},
    ]
    assert [row["candidate_id"] for row in apply_ranking(["q2", "q1"], candidates)] == [
        "q2",
        "q1",
    ]
    with pytest.raises(ValueError):
        validate_ranking(["q9"], candidates)
    with pytest.raises(ValueError):
        validate_ranking(["q1", "q1"], candidates)
    with pytest.raises(ValueError):
        validate_ranking([""], candidates)


def test_recipes_differ_per_part_and_merge_kind():
    base = {"pipeline": "2", "prompt": "2", "transcript": "t.vtt"}
    one = split_part_recipe_hash(base_payload=base, window=_window(part=1), part_budget_tokens=1000)
    two = split_part_recipe_hash(base_payload=base, window=_window(part=2), part_budget_tokens=1000)
    assert one != two
    assert merge_recipe_hash(
        part_hashes=[one, two], kind="summary-merge", prompt_version="v1"
    ) != merge_recipe_hash(part_hashes=[one, two], kind="quote-ranking", prompt_version="v1")


def test_part_messages_carry_note_and_owned_chapters_only():
    window = _window(first=1, last=2, part=2, parts=3)
    messages = build_split_part_messages(
        window,
        chapter_rows=_chapters(),
        transcript_text="hello",
        agenda_text="agenda",
    )
    assert "part 2 of 3" in messages[0]["content"]
    body = json.loads(messages[1]["content"])
    assert [row["chapter_id"] for row in body["chapters"]] == ["c1"]
    assert body["agenda_text"] == "agenda"


def test_merge_messages_have_expected_shapes():
    summary = build_summary_merge_messages(
        part_summaries=[{"chapter_id": "c0", "text": "x"}], agenda_text="a" * 90_000
    )
    payload = json.loads(summary[1]["content"])
    assert payload["scope"] == "moments-summary-merge"
    assert len(payload["agenda_text"]) == 80_000
    ranking = build_ranking_messages([{"candidate_id": "q1", "quote": "Words here.", "why": "w"}])
    body = json.loads(ranking[1]["content"])
    assert body["candidates"][0]["candidate_id"] == "q1"


def test_resplit_halves_and_respects_floor():
    segments = _segments(40)
    window = _window(seg_first=0, seg_last=40)
    halves = resplit_window(window, segments)
    assert halves is not None
    left, right = halves
    assert left.seg_first == 0 and right.seg_last == 40
    assert left.seg_last == right.seg_first
    assert left.depth == 1
    assert resplit_window(_window(seg_first=0, seg_last=3), segments) is None
    assert (
        resplit_window(_window(seg_first=0, seg_last=40, depth=3), segments) is None
    )


def _unsplit_payload() -> dict:
    return {
        "episode_summary": "Demo meeting.",
        "summary_points": [
            {"chapter_id": "c0", "text": "Call to order.", "confidence": 0.9},
            {"chapter_id": "c1", "text": "Consent agenda.", "confidence": 0.9},
            {"chapter_id": "c2", "text": "Zoning case.", "confidence": 0.9},
        ],
        "pull_quotes": [
            {
                "quote": "Segment 2 discusses item 2 with the clerk present now.",
                "chapter_id": "c0",
                "quality_score": 0.8,
                "confidence": 0.8,
            },
            {
                "quote": "Segment 25 discusses item 1 with the clerk present now.",
                "chapter_id": "c1",
                "quality_score": 0.7,
                "confidence": 0.7,
            },
        ],
        "decisions": [
            {
                "chapter_id": "c1",
                "decision_type": "approved",
                "quote": "Segment 26 discusses item 2 with the clerk present now.",
                "confidence": 0.9,
            }
        ],
    }


def test_scorer_passes_identical_split_and_flags_loss():
    segments = _segments(60)
    unsplit = _unsplit_payload()
    same = score_episode(
        unsplit=unsplit,
        split=dict(unsplit),
        segments=segments,
        chapter_ids=["c0", "c1", "c2"],
    )
    assert same["pass"] is True and same["seam_losses"] == 0

    broken = dict(unsplit)
    broken["pull_quotes"] = unsplit["pull_quotes"][:1]
    broken["decisions"] = []
    lost = score_episode(
        unsplit=unsplit,
        split=broken,
        segments=segments,
        chapter_ids=["c0", "c1", "c2"],
    )
    assert lost["pass"] is False
    assert lost["seam_losses"] == 1 and lost["decision_losses"] == 1

    run = score_run(
        [
            {
                "episode_uid": "ep-1",
                "unsplit": unsplit,
                "split": dict(unsplit),
                "segments": segments,
                "chapter_ids": ["c0", "c1", "c2"],
            }
        ]
    )
    assert run["totals"]["pass"] is True
    assert set_hash(["ep-1"]) != set_hash(["ep-2"])


def _vtt(segments: list[dict]) -> bytes:
    lines = ["WEBVTT", ""]
    for row in segments:
        def ts(value: float) -> str:
            hours = int(value // 3600)
            minutes = int((value % 3600) // 60)
            seconds = value % 60
            return f"{hours:02d}:{minutes:02d}:{seconds:06.3f}"

        lines.append(f"{ts(float(row['start']))} --> {ts(float(row['end']))}")
        lines.append(str(row["text"]))
        lines.append("")
    return "\n".join(lines).encode()


def _episode_with_chapters(segments: list[dict]) -> Episode:
    ep = Episode(
        guid="episode",
        uid="episode",
        title="Meeting",
        published=datetime(2026, 1, 1, tzinfo=UTC),
        transcript_key="transcript.vtt",
        video_url="https://example.com/meeting",
        chapters=[
            {"start": 0, "end": 400, "title": "Call"},
            {"start": 400, "end": 800, "title": "Consent"},
            {"start": 800, "end": 1200, "title": "Zoning"},
        ],
    )
    return ep


class _SplitBackend:
    """Fake backend: parts answer from stored rows; merge calls answer by contract."""

    name = "fake"

    def __init__(self, invalid_ranking: bool = False) -> None:
        self.calls: list[str] = []
        self.invalid_ranking = invalid_ranking
        self._quote_ids: list[str] = []

    def run_inference(self, job):
        self.calls.append(str(job.inputs.get("structured_output")))
        contract = str(job.inputs.get("structured_output") or "")
        if contract == "moment-summary-merge":
            return JobResult(
                task=job.task,
                recipe_hash=job.recipe_hash,
                model="fake-model",
                output={
                    "choices": [
                        {"message": {"content": '{"summary_text": "Merged summary."}'}}
                    ]
                },
            )
        if contract == "moment-quote-ranking":
            if self.invalid_ranking:
                ids = ["bogus-id"]
            else:
                body = json.loads(job.inputs["messages"][1]["content"])
                ids = [str(row["candidate_id"]) for row in body["candidates"]]
            content = json.dumps({"ranked_quote_ids": ids})
            return JobResult(
                task=job.task,
                recipe_hash=job.recipe_hash,
                model="fake-model",
                output={"choices": [{"message": {"content": content}}]},
            )
        body = json.loads(job.inputs["messages"][1]["content"])
        chapter_ids = [str(row["chapter_id"]) for row in body["chapters"]]
        summary_points = [
            {"chapter_id": cid, "text": f"Summary for {cid}.", "confidence": 0.9}
            for cid in chapter_ids
        ]
        quotes: list[dict] = []
        decisions: list[dict] = []
        for cid in chapter_ids:
            index = {"0": 2, "1": 25, "2": 50}.get(cid[-1], 2)
            quotes.append(
                {
                    "quote": (
                        f"Segment {index} discusses item {index % 6} "
                        "with the clerk present now."
                    ),
                    "chapter_id": cid,
                    "quality_score": 0.8,
                    "confidence": 0.8,
                    "why": "Test quote.",
                }
            )
            decisions.append(
                {
                    "chapter_id": cid,
                    "decision_type": "approved",
                    "quote": (
                        f"Segment {index + 1} discusses item {(index + 1) % 6} "
                        "with the clerk present now."
                    ),
                    "confidence": 0.9,
                    "explanation": "Test decision.",
                }
            )
        payload = {
            "episode_summary": "Part summary.",
            "summary_points": summary_points,
            "pull_quotes": quotes,
            "decisions": decisions,
        }
        return JobResult(
            task=job.task,
            recipe_hash=job.recipe_hash,
            model="fake-model",
            output={"choices": [{"message": {"content": json.dumps(payload)}}]},
        )


def _split_stage_env(monkeypatch, tmp_path):
    """Force the split path: tiny caps make every packet oversize, counted fit fails closed."""
    monkeypatch.setenv("CITYPODS_MOMENTS_SPLIT", "1")
    monkeypatch.setattr(
        "citypods.moments._moment_model_static_cap", lambda model, budget: 2000
    )
    monkeypatch.setattr(
        "citypods.moments.counted_moment_inputs", lambda messages, models, **kw: {}
    )
    monkeypatch.setattr(
        "citypods.moments_split._moment_model_static_cap", lambda model, budget: 2000
    )


def test_stage_split_merges_parts_and_merge_calls(monkeypatch, tmp_path):
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    backend = _SplitBackend()
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1
    # Parts first, then the two merge calls.
    assert backend.calls.count("moment-extraction") >= 2
    assert backend.calls.count("moment-summary-merge") == 1
    assert backend.calls.count("moment-quote-ranking") == 1
    assert {row["chapter_id"] for row in ep.moment_summary_candidates} == {"0", "1", "2"}
    assert ep.moment_pullquote_candidates
    assert ep.moment_decision_candidates
    attempts = ep.moments_llm_call_attempts
    assert attempts and attempts[-1]["status"] == "completed"
    assert attempts[-1]["split"] == "moments-split-v1"
    assert attempts[-1]["episode_summary"] == "Merged summary."


def test_stage_split_invalid_ranking_fails_merge(monkeypatch, tmp_path):
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    backend = _SplitBackend(invalid_ranking=True)
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 0
    assert ep.moment_pullquote_candidates == []
    assert any("ranking merge" in error for error in stats.errors)


def test_stage_unsplit_path_unchanged_when_flag_off(monkeypatch):
    monkeypatch.delenv("CITYPODS_MOMENTS_SPLIT", raising=False)
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(6)), "text/vtt")

    class Backend:
        name = "fake"

        def run_inference(self, job):
            return JobResult(
                task=job.task,
                recipe_hash=job.recipe_hash,
                model="fake-model",
                output={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "episode_summary": "One shot.",
                                        "summary_points": [
                                            {
                                                "chapter_id": "0",
                                                "text": "Call.",
                                                "confidence": 0.9,
                                            }
                                        ],
                                        "pull_quotes": [],
                                        "decisions": [],
                                    }
                                )
                            }
                        }
                    ]
                },
            )

    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=Backend()
    )
    ep = _episode_with_chapters(_segments(6))
    ep.chapters = [{"start": 0, "end": 120, "title": "Call"}]
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1
    assert ep.moments_llm_recipe_hash
    assert all(
        attempt.get("split") is None for attempt in ep.moments_llm_call_attempts
    )
