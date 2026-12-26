"""Tests for the review/68 moments split: window plan, code merge, scorer, stage wiring."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from citypods.compute.base import JobHandle, JobResult
from citypods.models import Episode
from citypods.moments import MOMENTS_PROMPT_VERSION, normalize_quote_candidate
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


def test_part_budget_tier_limit_lowers_budget(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        "citypods.moments_split._moment_model_counted_cap", lambda model, budget: 100_000
    )
    tiers = (SimpleNamespace(limit=5_000, model="zai/glm-5.3-flash"),)
    assert part_budget_tokens(("zai/glm-5.3-flash",), tiers=tiers) == 4_600


class _CalibBackend:
    """Fake Worker packing preflight backend."""

    name = "calib"

    def __init__(self, responses):
        from types import SimpleNamespace

        self.config = SimpleNamespace(dispatch_v2_url="https://worker.test")
        self.responses = responses

    def dispatch_v2_pack_ceiling(self, model, prompt_family, **_kwargs):
        return self.responses[model]


def _preflight_responses(counted_admission=False):
    return {
        "zai/glm-5.3-flash": {
            "model": "zai/glm-5.3-flash",
            "prompt_family": "moment-extraction",
            "counted_admission": counted_admission,
            "pack_ceiling_input_estimate": 88_584,
            "routes": [
                {
                    "route_id": "orcarouter_zai_glm_5_3_flash_free",
                    "model": "zai/glm-5.3-flash",
                    "pack_ratio": 1.26,
                    "input_estimate_limit": 100_777,
                    "token_limit": 1_000_000,
                    "token_cap": None,
                    "raw_estimate_cap": 100_777,
                    "input_context_limit": 1_000_000,
                    "output_context_limit": 131_072,
                    "daily_requests": 800,
                },
                {
                    "route_id": "beatapi_glm_5_3_flash_free",
                    "model": "zai/glm-5.3-flash",
                    "pack_ratio": 1.26,
                    "input_estimate_limit": 88_584,
                    "token_limit": 128_000,
                    "token_cap": None,
                    "raw_estimate_cap": None,
                    "input_context_limit": 128_000,
                    "output_context_limit": 16_384,
                    "daily_requests": 1440,
                },
                {
                    "route_id": "nvidia_z_ai_glm_5_3_flash",
                    "model": "zai/glm-5.3-flash",
                    "pack_ratio": 1.26,
                    "input_estimate_limit": 397_985,
                    "token_limit": 501_462,
                    "token_cap": None,
                    "raw_estimate_cap": None,
                    "input_context_limit": 501_688,
                    "output_context_limit": 4_096,
                    "daily_requests": 1440,
                },
            ],
        },
        "deepseek/deepseek-v4-flash": {
            "model": "deepseek/deepseek-v4-flash",
            "prompt_family": "moment-extraction",
            "counted_admission": counted_admission,
            "pack_ceiling_input_estimate": 94_573,
            "routes": [
                {
                    "route_id": "orcarouter_deepseek_v4_flash_free",
                    "model": "deepseek/deepseek-v4-flash",
                    "pack_ratio": 1.35345,
                    "input_estimate_limit": 738_852,
                    "token_limit": 1_000_000,
                    "token_cap": None,
                    "raw_estimate_cap": None,
                    "input_context_limit": 1_000_000,
                    "output_context_limit": 128_000,
                    "daily_requests": 800,
                },
                {
                    "route_id": "beatapi_deepseek_v4_flash_free",
                    "model": "deepseek/deepseek-v4-flash",
                    "pack_ratio": 1.35345,
                    "input_estimate_limit": 94_573,
                    "token_limit": 128_000,
                    "token_cap": None,
                    "raw_estimate_cap": None,
                    "input_context_limit": 128_000,
                    "output_context_limit": 16_384,
                    "daily_requests": 1000,
                },
            ],
        },
    }


def test_live_tiers_use_raw_basis_filter_output_and_target_smaller_primary():
    from citypods.moments import moment_packet_fits_any_tier, moments_pack_preflight

    mains = ("zai/glm-5.3-flash", "deepseek/deepseek-v4-flash")
    preflight = moments_pack_preflight(
        _CalibBackend(_preflight_responses(False)), mains, output_budget=36_864
    )
    assert preflight.counted_admission is False
    route_ids = {tier.route_id for tier in preflight.tiers}
    # Routes with an output limit below 36,864 are filtered out.
    assert route_ids == {
        "orcarouter_zai_glm_5_3_flash_free",
        "orcarouter_deepseek_v4_flash_free",
    }
    glm = next(t.model for t in preflight.tiers if t.route_id.startswith("orcarouter_zai"))
    assert glm == "zai/glm-5.3-flash"
    glm_tier = next(t for t in preflight.tiers if t.model == "zai/glm-5.3-flash")
    assert glm_tier.limit == 100_777 and glm_tier.counted is False
    # Raw basis uses input_estimate_limit, NOT the 1,000,000 token_limit.
    assert part_budget_tokens(mains, tiers=preflight.tiers) == 100_777 - 400
    # Split trigger: any usable primary. 150k fits DeepSeek Orca even though GLM cannot take it.
    assert moment_packet_fits_any_tier([], 150_000, preflight.tiers, counted_admission=False)
    assert not moment_packet_fits_any_tier([], 800_000, preflight.tiers, counted_admission=False)


def test_live_tiers_use_counted_basis_when_the_worker_gate_is_on(monkeypatch):
    from citypods.compute import token_count
    from citypods.moments import moments_pack_preflight

    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "1")
    monkeypatch.setattr(token_count, "_ENCODERS", {})
    monkeypatch.setattr(token_count, "_COUNTS", {})
    monkeypatch.setattr(token_count, "_load", lambda _spec: len)
    responses = _preflight_responses(True)
    glm_orca = responses["zai/glm-5.3-flash"]["routes"][0]
    glm_orca["token_cap"] = 200_000
    preflight = moments_pack_preflight(
        _CalibBackend(responses),
        ("zai/glm-5.3-flash", "deepseek/deepseek-v4-flash"),
        output_budget=36_864,
    )
    assert preflight.counted_admission is True
    glm_tier = next(t for t in preflight.tiers if t.model == "zai/glm-5.3-flash")
    assert glm_tier.counted is True
    # Counted basis uses token_limit bounded by token_cap, not the raw estimate limit.
    assert glm_tier.limit == 200_000
    # With the Worker's counted gate off, admission uses raw limits, so packing keeps them.
    ungated = moments_pack_preflight(
        _CalibBackend(_preflight_responses(False)),
        ("zai/glm-5.3-flash",),
        output_budget=36_864,
    )
    assert ungated.tiers[0].counted is False
    assert ungated.tiers[0].limit == 100_777


def test_counted_fit_counts_contract_and_tokenizer_offset(monkeypatch):
    from citypods.compute import token_count
    from citypods.moments import (
        moment_contract_payload,
        moment_packet_fits_any_tier,
        moments_pack_preflight,
    )

    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "1")
    monkeypatch.setattr(token_count, "_ENCODERS", {})
    monkeypatch.setattr(token_count, "_COUNTS", {})
    monkeypatch.setattr(token_count, "_LEARNED_OFFSETS", {})
    monkeypatch.setattr(token_count, "_load", lambda _spec: len)
    responses = _preflight_responses(True)
    zai = responses["zai/glm-5.3-flash"]
    zai["routes"][0]["token_cap"] = 200_000
    zai["tokenizer_offset"] = 1_000
    preflight = moments_pack_preflight(
        _CalibBackend(responses), ("zai/glm-5.3-flash",), output_budget=36_864
    )
    assert preflight.counted_admission is True
    assert token_count.learned_offset("zai/glm-5.3-flash") == 1_000
    payload = moment_contract_payload()
    empty = [{"role": "user", "content": ""}]
    base = token_count.count_input_tokens("zai/glm-5.3-flash", empty, structured_output=payload)
    without_contract = token_count.count_input_tokens("zai/glm-5.3-flash", empty)
    assert base is not None and without_contract is not None
    contract_extra = base - without_contract
    # Without the contract this packet fits; with contract plus offset it exceeds the cap.
    target = 200_000 - 1_000 + 1
    messages = [{"role": "user", "content": "a" * (target - base)}]
    assert (
        token_count.count_input_tokens(
            "zai/glm-5.3-flash", messages, structured_output=payload, include_offset=True
        )
        == target + 1_000
    )
    assert target - contract_extra + 1_000 <= 200_000
    assert not moment_packet_fits_any_tier(messages, 0, preflight.tiers, counted_admission=True)
    token_count.set_learned_offsets({"zai/glm-5.3-flash": 0})
    assert moment_packet_fits_any_tier(messages, 0, preflight.tiers, counted_admission=True)


def test_windows_use_counted_segment_costs(monkeypatch):
    monkeypatch.setattr(
        "citypods.moments_split.count_text",
        lambda model, text: len(text),
    )
    windows = plan_moment_windows(
        _chapters(),
        _segments(),
        budget=6_000,
        overhead_tokens=0,
        overlap_s=0.0,
        cost_model="zai/glm-5.3-flash",
    )
    assert len(windows) >= 2
    assert windows[0].first == 0 and windows[-1].last == 3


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
    windows = plan_moment_windows(_chapters(), _segments(6), budget=10**9, overhead_tokens=0)
    assert len(windows) == 1 and windows[0].first == 0 and windows[0].last == 3


def test_fixed_parts_forces_exact_count():
    windows = plan_moment_windows(
        _chapters(), _segments(), budget=10**9, overhead_tokens=0, fixed_parts=2
    )
    assert len(windows) == 2
    assert windows[0].first == 0 and windows[1].last == 3


def test_window_plan_splits_episode_without_chapters():
    windows = plan_moment_windows([], _segments(), budget=600, overhead_tokens=400, overlap_s=60.0)
    assert len(windows) >= 2
    assert all(window.first == 0 and window.last == 0 for window in windows)
    assert windows[0].seg_first == 0 and windows[-1].seg_last == 60
    for left, right in zip(windows, windows[1:], strict=False):
        assert right.seg_first < left.seg_last


def test_window_plan_rejects_empty_input():
    with pytest.raises(ValueError, match="no transcript segments"):
        plan_moment_windows([], [], budget=1000, overhead_tokens=0)
    with pytest.raises(ValueError, match="no transcript segments"):
        plan_moment_windows(_chapters(), [], budget=1000, overhead_tokens=0)
    with pytest.raises(ValueError, match="no room"):
        plan_moment_windows(_chapters(), _segments(), budget=100, overhead_tokens=500)
    with pytest.raises(ValueError, match="no room"):
        plan_moment_windows([], _segments(), budget=100, overhead_tokens=500)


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


def test_part_messages_for_chapterless_episode_carry_transcript_scope():
    window = _window(first=0, last=0, part=1, parts=2, seg_first=0, seg_last=30)
    messages = build_split_part_messages(
        window,
        chapter_rows=[],
        transcript_text="hello",
        agenda_text="agenda",
    )
    assert "part 1 of 2, covering the transcript shown" in messages[0]["content"]
    body = json.loads(messages[1]["content"])
    assert body["chapters"] == []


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
    assert resplit_window(_window(seg_first=0, seg_last=40, depth=3), segments) is None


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


def test_scorer_passes_identical_split_and_flags_loss(monkeypatch):
    # The fixture's quotes differ by one digit; isolate the region logic from text matching.
    monkeypatch.setattr("citypods.moments_split_scorer.TEXT_MATCH_RATIO", 1.01)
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

    def __init__(
        self,
        invalid_ranking: bool = False,
        long_summaries: int = 0,
        part_models: dict[int, str] | None = None,
        cancel_result: dict[str, list[str]] | None = None,
        omit_summary_parts: set[int] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.cancel_calls: list[list[str]] = []
        self.cancel_result = cancel_result or {}
        self.summary_messages: list[str] = []
        self.summary_user_messages: list[str] = []
        self.chapter_models: dict[str, set[str]] = {}
        self.part_calls = 0
        self.part_models = dict(part_models or {})
        self.omit_summary_parts = set(omit_summary_parts or ())
        self.part_recipe_hashes: list[str] = []
        self.part_results: list[JobResult] = []
        self.invalid_ranking = invalid_ranking
        self.long_summaries = long_summaries
        self._quote_ids: list[str] = []

    def cancel_batch(self, refs):
        self.cancel_calls.append(list(refs))
        return self.cancel_result

    def run_inference(self, job):
        self.calls.append(str(job.inputs.get("structured_output")))
        contract = str(job.inputs.get("structured_output") or "")
        if contract == "moment-summary-merge":
            self.summary_messages.append(str(job.inputs["messages"][0]["content"]))
            self.summary_user_messages.append(str(job.inputs["messages"][1]["content"]))
            if self.long_summaries > 0:
                self.long_summaries -= 1
                long_text = json.dumps({"summary_text": "x" * 3100})
                return JobResult(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    model="fake-model",
                    output={"choices": [{"message": {"content": long_text}}]},
                )
            return JobResult(
                task=job.task,
                recipe_hash=job.recipe_hash,
                model="fake-model",
                output={
                    "choices": [{"message": {"content": '{"summary_text": "Merged summary."}'}}]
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
        part_index = self.part_calls
        part_model = self.part_models.get(part_index, "fake-model")
        self.part_calls += 1
        for chapter_id in chapter_ids:
            self.chapter_models.setdefault(chapter_id, set()).add(part_model)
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
                        f"Segment {index} discusses item {index % 6} with the clerk present now."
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
        if part_index in self.omit_summary_parts:
            payload.pop("episode_summary")
        result = JobResult(
            task=job.task,
            recipe_hash=job.recipe_hash,
            model=part_model,
            output={"choices": [{"message": {"content": json.dumps(payload)}}]},
        )
        self.part_recipe_hashes.append(job.recipe_hash)
        self.part_results.append(result)
        return result


def _split_stage_env(monkeypatch, tmp_path):
    """Force the split path: tiny caps make every packet oversize, counted fit fails closed."""
    monkeypatch.setenv("CITYPODS_MOMENTS_SPLIT", "1")
    monkeypatch.setattr("citypods.moments._moment_model_static_cap", lambda model, budget: 2000)
    monkeypatch.setattr("citypods.moments._moment_model_counted_cap", lambda model, budget: 2000)
    monkeypatch.setattr("citypods.moments.counted_moment_inputs", lambda messages, models, **kw: {})
    monkeypatch.setattr(
        "citypods.moments_split._moment_model_counted_cap", lambda model, budget: 2000
    )


def test_stage_split_reuses_completed_unsplit_result(monkeypatch, tmp_path):
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    import citypods.compute.llm_deferred as llm_deferred

    cached = JobResult(
        task="moment-extraction",
        recipe_hash="cached",
        model="cached-model",
        output={"choices": [{"message": {"content": "{}"}}]},
    )
    monkeypatch.setattr(llm_deferred, "look_up_deferred", lambda storage, recipe_hash: cached)
    backend = _SplitBackend()
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1
    assert backend.calls == ["moment-extraction"]
    assert ep.moments_llm_call_attempts[-1].get("split") is None


def _capture_unsplit_recipe(monkeypatch, storage):
    """Run one split stage call and return its unsplit moments recipe and real lookup."""
    import citypods.compute.llm_deferred as llm_deferred

    real_lookup = llm_deferred.look_up_deferred
    seen: list[str] = []

    def recording_lookup(storage_arg, recipe_hash, **kwargs):
        seen.append(recipe_hash)
        return real_lookup(storage_arg, recipe_hash, **kwargs)

    monkeypatch.setattr(llm_deferred, "look_up_deferred", recording_lookup)
    backend = _SplitBackend()
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    MomentsStage().process(None, _city(), [_episode_with_chapters(_segments(60))], ctx)
    assert seen
    return seen[0], real_lookup


def test_batching_dispatch_backend_passes_cancel_batch_through():
    from citypods.compute.llm import BatchingDispatchBackend

    backend = _SplitBackend(
        cancel_result={"cancelled": ["unsplit-ref"], "in_flight": [], "not_found": []}
    )
    batcher = BatchingDispatchBackend(backend)
    assert batcher.cancel_batch(["unsplit-ref"]) == backend.cancel_result
    assert backend.cancel_calls == [["unsplit-ref"]]


class _UnsplitOkBackend:
    """Fake unsplit backend that returns one valid unsplit payload."""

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


def _fitting_split_env(monkeypatch):
    monkeypatch.setenv("CITYPODS_MOMENTS_SPLIT", "1")
    monkeypatch.setattr(
        "citypods.moments._moment_model_static_cap", lambda model, budget: 1_000_000
    )
    monkeypatch.setattr(
        "citypods.moments._moment_model_counted_cap", lambda model, budget: 1_000_000
    )
    monkeypatch.setattr("citypods.moments.counted_moment_inputs", lambda messages, models, **kw: {})
    monkeypatch.setattr(
        "citypods.moments_split._moment_model_counted_cap", lambda model, budget: 1_000_000
    )


def test_stage_split_does_not_cancel_pending_unsplit_job_for_fitting_packet(monkeypatch):
    import citypods.compute.llm_deferred as llm_deferred

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(6)), "text/vtt")
    _fitting_split_env(monkeypatch)
    real_lookup = llm_deferred.look_up_deferred
    seen: list[str] = []

    def recording_lookup(storage_arg, recipe_hash, **kwargs):
        seen.append(recipe_hash)
        return real_lookup(storage_arg, recipe_hash, **kwargs)

    monkeypatch.setattr(llm_deferred, "look_up_deferred", recording_lookup)
    ep = _episode_with_chapters(_segments(6))
    ep.chapters = [{"start": 0, "end": 120, "title": "Call"}]
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=_UnsplitOkBackend()
    )
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1
    assert seen
    old_recipe = seen[0]
    llm_deferred.write_deferred(
        storage,
        old_recipe,
        JobHandle(
            task="moment-extraction",
            recipe_hash=old_recipe,
            backend="llm-dispatch-v2",
            ref="unsplit-ref",
        ),
    )
    backend = _SplitBackend(
        cancel_result={"cancelled": ["unsplit-ref"], "in_flight": [], "not_found": []}
    )
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(6))
    ep.chapters = [{"start": 0, "end": 120, "title": "Call"}]
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert backend.cancel_calls == []
    assert backend.calls == []
    assert stats.ran == 0
    assert stats.defer_reasons.get("llm-pending") == 1
    assert real_lookup(storage, old_recipe) is not None


def test_stage_split_discards_ingress_deferred_unsplit_capsule(monkeypatch, tmp_path):
    import citypods.compute.llm_deferred as llm_deferred
    from citypods.compute.llm_policy import DeferredLLMRequest, LLMRequestPolicy

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    old_recipe, real_lookup = _capture_unsplit_recipe(monkeypatch, storage)
    ref = f"deferred-daily-cap-{old_recipe}"
    capsule = JobHandle(
        task="moment-extraction",
        recipe_hash=old_recipe,
        backend="llm-dispatch-v2",
        ref=ref,
        deferred_request=DeferredLLMRequest(
            messages=(), policy=LLMRequestPolicy(), metadata_version=1
        ),
    )
    llm_deferred.write_deferred(storage, old_recipe, capsule)
    backend = _SplitBackend(cancel_result={"cancelled": [], "in_flight": [], "not_found": [ref]})
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert backend.cancel_calls == []
    assert real_lookup(storage, old_recipe) is None
    assert stats.ran == 1
    assert backend.calls.count("moment-extraction") >= 2
    assert backend.calls.count("moment-summary-merge") == 1


def test_stage_split_cancels_and_discards_pending_unsplit_job(monkeypatch, tmp_path):
    import citypods.compute.llm_deferred as llm_deferred

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    old_recipe, real_lookup = _capture_unsplit_recipe(monkeypatch, storage)
    llm_deferred.write_deferred(
        storage,
        old_recipe,
        JobHandle(
            task="moment-extraction",
            recipe_hash=old_recipe,
            backend="llm-dispatch-v2",
            ref="unsplit-ref",
        ),
    )
    backend = _SplitBackend(
        cancel_result={"cancelled": ["unsplit-ref"], "in_flight": [], "not_found": []}
    )
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert backend.cancel_calls == [["unsplit-ref"]]
    assert real_lookup(storage, old_recipe) is None
    assert stats.ran == 1
    assert backend.calls.count("moment-extraction") >= 2
    assert backend.calls.count("moment-summary-merge") == 1


def test_stage_split_discards_pending_unsplit_job_when_worker_reports_missing(
    monkeypatch, tmp_path
):
    import citypods.compute.llm_deferred as llm_deferred

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    old_recipe, real_lookup = _capture_unsplit_recipe(monkeypatch, storage)
    llm_deferred.write_deferred(
        storage,
        old_recipe,
        JobHandle(
            task="moment-extraction",
            recipe_hash=old_recipe,
            backend="llm-dispatch-v2",
            ref="unsplit-ref",
        ),
    )
    backend = _SplitBackend(
        cancel_result={"cancelled": [], "in_flight": [], "not_found": ["unsplit-ref"]}
    )
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert backend.cancel_calls == [["unsplit-ref"]]
    assert real_lookup(storage, old_recipe) is None
    assert stats.ran == 1
    assert backend.calls.count("moment-extraction") >= 2
    assert backend.calls.count("moment-summary-merge") == 1


def test_stage_split_waits_when_pending_unsplit_job_cannot_be_cancelled(monkeypatch, tmp_path):
    import citypods.compute.llm_deferred as llm_deferred

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    old_recipe, real_lookup = _capture_unsplit_recipe(monkeypatch, storage)
    llm_deferred.write_deferred(
        storage,
        old_recipe,
        JobHandle(
            task="moment-extraction",
            recipe_hash=old_recipe,
            backend="llm-dispatch-v2",
            ref="unsplit-ref",
        ),
    )
    backend = _SplitBackend(
        cancel_result={"cancelled": [], "in_flight": ["unsplit-ref"], "not_found": []}
    )
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert backend.cancel_calls == [["unsplit-ref"]]
    assert backend.calls == []
    assert stats.ran == 0
    assert stats.defer_reasons.get("llm-pending") == 1
    assert real_lookup(storage, old_recipe) is not None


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
    returned = attempts[-1]["returned"]
    assert returned["pull_quotes"] >= 1 and returned["decisions"] >= 1
    assert attempts[-1]["kept"]["episode_summary_chars"] == len("Merged summary.")
    stored = ep.moment_episode_summary
    assert stored["text"] == "Merged summary."
    assert stored["source"] == "split-merge"
    assert stored["pipeline_version"] == "3"


def test_stage_split_summary_points_keep_each_parts_model_and_hide_metadata_from_merge(
    monkeypatch, tmp_path
):
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    backend = _SplitBackend(part_models={index: f"part-{index}-model" for index in range(16)})
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1
    candidates = ep.moment_summary_candidates
    assert {row["chapter_id"] for row in candidates} == {"0", "1", "2"}
    # Each point records the model of the part that wrote it, not the merge model.
    for row in candidates:
        chapter_id = row["chapter_id"]
        assert row["provider_model"] in backend.chapter_models[chapter_id]
        assert row["provider_model"] != "fake-model"
        assert row["source_kind"] == "llm"
        assert row["prompt_version"] == MOMENTS_PROMPT_VERSION
    assert len({row["provider_model"] for row in candidates}) >= 2
    assert len(backend.summary_user_messages) == 1
    body = json.loads(backend.summary_user_messages[0])
    assert body["part_summaries"]
    assert all(set(row) == {"chapter_id", "text", "confidence"} for row in body["part_summaries"])


def test_stage_split_runs_for_episode_without_chapters(monkeypatch, tmp_path):
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    backend = _SplitBackend()
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    ep.chapters = []
    ep.source_chapters = []
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1
    assert stats.defer_reasons.get("over-input-cap") is None
    assert ep.moment_episode_summary["text"] == "Merged summary."
    assert ep.moment_summary_candidates == []
    assert backend.calls.count("moment-summary-merge") == 1
    body = json.loads(backend.summary_user_messages[0])
    assert len(body["part_summaries"]) >= 2
    assert all(row["chapter_id"] is None for row in body["part_summaries"])


def test_stage_split_chapterless_part_requires_episode_summary(monkeypatch, tmp_path):
    import citypods.compute.llm_deferred as llm_deferred

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    backend = _SplitBackend(omit_summary_parts={0})
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    ep.chapters = []
    ep.source_chapters = []
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 0
    attempt = ep.moments_llm_call_attempts[-1]
    assert attempt["status"] == "rejected" and attempt["reason"] == "episode-summary-missing"
    assert attempt["split"] == "moments-split-v1"
    assert attempt["returned"]["episode_summary_chars"] == 0
    assert backend.calls.count("moment-summary-merge") == 0
    assert ep.moment_episode_summary == {}
    recipe = backend.part_recipe_hashes[0]
    result = backend.part_results[0]
    llm_deferred.write_deferred(storage, recipe, result)
    assert llm_deferred.look_up_deferred(storage, recipe) is not None
    retry = _SplitBackend(omit_summary_parts={0})
    ctx.moment_backend = retry
    ep2 = _episode_with_chapters(_segments(60))
    ep2.chapters = []
    ep2.source_chapters = []
    stats = MomentsStage().process(None, _city(), [ep2], ctx)
    assert stats.ran == 0
    assert llm_deferred.look_up_deferred(storage, recipe) is None


def test_stage_split_chapterless_part_cleanup_failure_stays_deferred(monkeypatch, tmp_path):
    import citypods.compute.llm_deferred as llm_deferred

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)

    def fail_discard(*_args, **_kwargs):
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(llm_deferred, "discard_completed_result", fail_discard)
    backend = _SplitBackend(omit_summary_parts={0})
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    ep.chapters = []
    ep.source_chapters = []
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 0
    assert any("discard failed: storage unavailable" in error for error in stats.errors)
    assert ep.moments_llm_call_attempts[-1]["reason"] == "episode-summary-missing"
    assert ep.moment_episode_summary == {}


def test_stage_split_summary_merge_retries_once_when_too_long(monkeypatch, tmp_path):
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    backend = _SplitBackend(long_summaries=1)
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1
    assert backend.calls.count("moment-summary-merge") == 2
    assert "previous answer was rejected" not in backend.summary_messages[0]
    assert "previous answer was rejected" in backend.summary_messages[1]
    assert ep.moments_llm_call_attempts[-1]["episode_summary"] == "Merged summary."


def test_stage_split_summary_merge_retry_is_bounded(monkeypatch, tmp_path):
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    backend = _SplitBackend(long_summaries=5)
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = _episode_with_chapters(_segments(60))
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 0
    assert backend.calls.count("moment-summary-merge") == 2
    assert any("moment merge deferred" in error for error in stats.errors)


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
    assert all(attempt.get("split") is None for attempt in ep.moments_llm_call_attempts)
    assert ep.moment_episode_summary["text"] == "One shot."
    assert ep.moment_episode_summary["source"] == "single-call"
    assert ep.moment_episode_summary["recipe_hash"] == ep.moments_llm_recipe_hash
    attempt = ep.moments_llm_call_attempts[-1]
    assert attempt["returned"]["episode_summary_chars"] == len("One shot.")
    assert attempt["returned"]["summary_points"] == 1 and attempt["returned"]["pull_quotes"] == 0
    assert attempt["kept"] == {"summary_points": 1, "pull_quotes": 0, "decisions": 0}


def test_unsplit_rejection_records_what_the_model_returned(monkeypatch):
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
    ep.chapters = [
        {"start": 0, "end": 60, "title": "Call"},
        {"start": 60, "end": 120, "title": "Vote"},
    ]
    stats = MomentsStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 0
    attempt = ep.moments_llm_call_attempts[-1]
    assert attempt["status"] == "rejected" and attempt["reason"] == "summary-chapter-coverage"
    assert attempt["missing_chapters"] and attempt["returned"]["summary_points"] == 1
    assert attempt["returned"]["episode_summary_chars"] == len("One shot.")
    assert ep.moment_episode_summary == {} and ep.moment_summary_candidates == []


def _merge_result(payload):
    return {"choices": [{"message": {"content": json.dumps(payload)}}]}


def test_summary_merge_accepts_up_to_3000_chars_and_retry_note_asks_for_json():
    from citypods.moments import ensure_moment_contract
    from citypods.moments_split import (
        SUMMARY_MERGE_CONTRACT,
        SUMMARY_MERGE_MAX_CHARS,
        SUMMARY_MERGE_PROMPT_VERSION,
        build_summary_merge_messages,
        build_summary_merge_retry_messages,
        ensure_merge_contracts,
        merge_call_payload,
    )

    ensure_merge_contracts()
    assert SUMMARY_MERGE_MAX_CHARS == 3000
    assert SUMMARY_MERGE_PROMPT_VERSION == "v3"
    # A 2,900-character summary is valid (long meetings run long); 3,001 is not.
    merge_call_payload(_merge_result({"summary_text": "x" * 2900}), SUMMARY_MERGE_CONTRACT)
    with pytest.raises(Exception):  # noqa: B017, PT011 - any contract rejection
        merge_call_payload(_merge_result({"summary_text": "x" * 3001}), SUMMARY_MERGE_CONTRACT)
    # The model is shown 1,200 (schema and prompt); only the hard validation limit is 3,000.
    from citypods.compute.structured import response_model
    from citypods.moments_split import SUMMARY_MERGE_SYSTEM_PROMPT

    merge_schema = response_model(SUMMARY_MERGE_CONTRACT).model_json_schema()
    assert merge_schema["properties"]["summary_text"]["maxLength"] == 1200
    assert "under 1,200 characters" in SUMMARY_MERGE_SYSTEM_PROMPT
    # The unsplit contract's episode_summary follows the same split.
    model = ensure_moment_contract()
    summary_schema = model.model_json_schema()["properties"]["episode_summary"]
    assert summary_schema["maxLength"] == 1200
    assert "neutral paragraph" in summary_schema["description"]
    ok = {"episode_summary": "x" * 2900}
    assert model.model_validate(ok).episode_summary == "x" * 2900
    with pytest.raises(Exception):  # noqa: B017, PT011 - any contract rejection
        model.model_validate({"episode_summary": "x" * 3001})
    messages = build_summary_merge_messages(part_summaries=[], agenda_text="")
    note = build_summary_merge_retry_messages(messages)[0]["content"]
    assert "JSON object" in note
    assert "plain-text paragraph" not in note


def _row(quote, start, end, chapter="c0"):
    return {"quote": quote, "start": start, "end": end, "chapter_id": chapter, "confidence": 0.9}


def _score(unsplit, split, chapters=("c0",)):
    return score_episode(
        unsplit=unsplit,
        split=split,
        segments=_segments(60),
        chapter_ids=list(chapters),
    )


def test_scorer_counts_overlapping_or_similar_items_as_kept_not_lost():
    stored_q = _row("alpha beta gamma delta epsilon zeta eta theta", 100.0, 120.0)
    stored_d = {
        **_row("The motion carries six to nothing tonight.", 300.0, 310.0),
        "decision_type": "approved",
    }
    unsplit = {"summary_points": [], "pull_quotes": [stored_q], "decisions": [stored_d]}
    # Different cut of the same moment (overlaps 15 of 20 seconds), different wording.
    overlap = {
        "pull_quotes": [_row("something else entirely unrelated words here", 105.0, 125.0)],
        "decisions": [{**_row("zzz qqq www", 304.0, 312.0), "decision_type": "approved"}],
    }
    result = _score(unsplit, overlap)
    assert result["seam_losses"] == 0 and result["decision_losses"] == 0
    # The exact-region counts are still reported for comparison.
    assert result["seam_losses_exact"] == 1 and result["decision_losses_exact"] == 1
    # Same wording at a different place also counts (a re-extraction picks other cut points).
    similar = {
        "pull_quotes": [_row("alpha beta gamma delta epsilon zeta eta theta", 900.0, 910.0)],
        "decisions": [],
    }
    assert _score(unsplit, similar)["seam_losses"] == 0
    # Neither overlapping nor similar is a real loss.
    far = {"pull_quotes": [_row("completely different quote text", 900.0, 910.0)], "decisions": []}
    lost = _score(unsplit, far)
    assert lost["seam_losses"] == 1 and lost["decision_losses"] == 1


def test_scorer_dedupes_decisions_by_chapter_and_region_like_the_merge():
    vote = {
        **_row("All in favor say aye. Motion is carried.", 50.0, 56.0),
        "decision_type": "approved",
    }
    shared = {
        "summary_points": [],
        "pull_quotes": [],
        "decisions": [vote, {**vote, "chapter_id": "c1"}],
    }
    # One consent vote under two chapters is not a duplicate.
    assert _score({}, shared, chapters=("c0", "c1"))["dedupe_ok"] is True
    # The same chapter and region twice is.
    repeated = {**shared, "decisions": [vote, dict(vote)]}
    scored = _score({}, repeated, chapters=("c0",))
    assert scored["duplicate_decisions"] == 1 and scored["dedupe_ok"] is False


def test_scorer_coverage_when_the_reference_chapter_ids_do_not_match():
    unsplit = {
        "summary_points": [{"chapter_id": "1A", "text": "x"}],
        "pull_quotes": [],
        "decisions": [],
    }
    split = {
        "summary_points": [{"chapter_id": "c0", "text": "x"}],
        "pull_quotes": [],
        "decisions": [],
    }
    result = _score(unsplit, split)
    assert result["reference_unaligned"] is True and result["coverage_ok"] is True
    missing = {"summary_points": [], "pull_quotes": [], "decisions": []}
    assert _score(unsplit, missing)["coverage_ok"] is False


def test_decisions_are_not_capped_at_twenty():
    from citypods.moments import MOMENTS_DECISIONS_MAX, ensure_moment_contract
    from citypods.moments_split import PartAnswer, merge_decisions

    assert MOMENTS_DECISIONS_MAX == 500
    model = ensure_moment_contract()
    many = [
        {
            "chapter_id": "0",
            "decision_type": "approved",
            "quote": f"Motion {i} carries.",
            "confidence": 0.5,
        }
        for i in range(60)
    ]
    assert len(model.model_validate({"decisions": many}).decisions) == 60
    with pytest.raises(Exception):  # noqa: B017, PT011 - the backstop
        model.model_validate({"decisions": many * 9})
    segments = _segments(70)
    rows = [
        {
            "chapter_id": "c0",
            "decision_type": "approved",
            "quote": segments[i]["text"].split(" filler")[0],
            "confidence": 0.5,
        }
        for i in range(45)
    ]
    part = PartAnswer(
        window=None,
        payload={},
        summary_points=[],
        pull_quotes=(),
        decisions=rows,
        recipe_hash="r",
        model="m",
    )
    assert len(merge_decisions([part], segments)) == 45


def test_scorer_quote_gate_counts_only_quotes_near_a_cut():
    far_quote = _row("alpha beta gamma delta epsilon zeta eta theta", 100.0, 120.0)
    near_quote = _row("a completely separate remark about parking", 598.0, 610.0)
    unsplit = {
        "summary_points": [{"chapter_id": "c0", "text": "x"}],
        "pull_quotes": [far_quote, near_quote],
        "decisions": [],
    }
    # The split lost both stored quotes (picked others), cut at 600 s.
    split = {
        "summary_points": [{"chapter_id": "c0", "text": "x"}],
        "pull_quotes": [_row("zzz qqq www vvv uuu ttt sss", 1500.0, 1510.0)],
        "decisions": [],
    }
    with_cuts = score_episode(
        unsplit=unsplit,
        split=split,
        segments=_segments(60),
        chapter_ids=["c0"],
        cuts=[600.0],
    )
    assert with_cuts["seam_losses"] == 2 and with_cuts["seam_losses_near_cut"] == 1
    assert with_cuts["quotes_near_cut"] == 1 and with_cuts["seam_loss_pct"] == 100.0
    assert with_cuts["seam_loss_pct_all"] == 100.0
    # A loss far from the only cut does not gate.
    far_only = {
        "summary_points": [{"chapter_id": "c0", "text": "x"}],
        "pull_quotes": [far_quote],
        "decisions": [],
    }
    result = score_episode(
        unsplit=far_only, split=split, segments=_segments(60), chapter_ids=["c0"], cuts=[600.0]
    )
    assert result["seam_losses"] == 1 and result["seam_losses_near_cut"] == 0
    assert result["seam_loss_pct"] == 0.0 and result["pass"] is True
    # Without cuts (an old run) every stored quote counts, as before.
    old = score_episode(unsplit=far_only, split=split, segments=_segments(60), chapter_ids=["c0"])
    assert old["seam_loss_pct"] == 100.0 and old["pass"] is False


def test_merge_collapses_same_region_decisions_and_keeps_every_explanation():
    from citypods.moments_split import PartAnswer, merge_decisions

    segments = _segments(70)
    quote = segments[10]["text"].split(" filler")[0]
    other_quote = segments[30]["text"].split(" filler")[0]

    def row(chapter, text, explanation, confidence):
        return {
            "chapter_id": chapter,
            "decision_type": "approved",
            "quote": text,
            "confidence": confidence,
            "explanation": explanation,
        }

    first = [
        row("c0", quote, "Nomination A was approved.", 0.8),
        row("c0", other_quote, "A different vote.", 0.9),
    ]
    second = [
        row("c0", quote, "The officer slate was approved.", 0.95),
        row("c0", quote, "nomination  a was APPROVED.", 0.5),  # same words as the first
        row("c1", quote, "Same vote under another chapter.", 0.7),
    ]

    def part(rows):
        return PartAnswer(
            window=None,
            payload={},
            summary_points=[],
            pull_quotes=(),
            decisions=rows,
            recipe_hash="r",
            model="m",
        )

    merged = merge_decisions([part(first), part(second)], segments)
    # c0 region 10 collapses to one row; the other c0 vote and the c1 row each survive.
    assert len(merged) == 3
    collapsed = next(r for r in merged if r["chapter_id"] == "c0" and r["quote"] == quote)
    assert collapsed["confidence"] == 0.95
    assert collapsed["explanation"] == "The officer slate was approved."
    assert collapsed["also_explanations"] == ["Nomination A was approved."]
    # A decision with nothing to add carries no extra field.
    plain = next(r for r in merged if r["quote"] == other_quote)
    assert "also_explanations" not in plain


def test_regeneration_carries_manual_quote_controls_to_the_same_quote():
    from citypods.moments import carry_manual_controls

    old = [
        {"quote": "We will fix the bridge", "manual_status": "Good", "candidate_id": "r6-old"},
        {"quote": "Taxes will not rise", "manual_status": None},
        {"quote": "Gone after regeneration", "manual_status": "Reject"},
    ]
    new = [
        {"quote": "we will fix the  bridge", "candidate_id": "r6-new", "manual_status": None},
        {"quote": "Taxes will not rise", "manual_status": None},
        {"quote": "A brand new quote", "manual_status": None},
    ]
    merged = carry_manual_controls(old, new)
    assert merged is not new and merged == new
    assert new[0]["manual_status"] == "Good" and new[0]["candidate_id"] == "r6-new"
    assert new[1]["manual_status"] is None and new[2]["manual_status"] is None
    # Nothing to carry: the new list comes back untouched, and old rows are never mutated.
    assert carry_manual_controls(None, new) == new
    assert old[0]["candidate_id"] == "r6-old"


def test_stage_splits_a_fitting_packet_after_every_route_failed_it(monkeypatch):
    import citypods.compute.llm_deferred as llm_deferred

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _fitting_split_env(monkeypatch)
    old_recipe, _real_lookup = _capture_unsplit_recipe(monkeypatch, storage)
    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    storage.put_cas(
        llm_deferred.deferred_failure_key(old_recipe),
        b'{"split_required":true,"failure_count":1}',
        "application/json",
    )
    backend = _SplitBackend()
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    stats = MomentsStage().process(None, _city(), [_episode_with_chapters(_segments(60))], ctx)

    assert stats.ran == 1
    assert backend.calls.count("moment-extraction") >= 2
    assert old_recipe not in backend.part_recipe_hashes


def test_stage_merges_the_halves_of_a_part_that_had_to_be_split_again(monkeypatch, tmp_path):
    from citypods.compute.llm import LLMBackendError

    storage = MemStorage()
    storage.put_cas("transcript.vtt", _vtt(_segments(60)), "text/vtt")
    _split_stage_env(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "citypods.compute.llm_deferred.needs_split", lambda _storage, recipe: recipe in refused
    )
    refused: set[str] = set()

    class Backend(_SplitBackend):
        def run_inference(self, job):
            if (
                job.task == "moment-extraction"
                and not refused
                and job.inputs["packet"]["splittable"]
            ):
                refused.add(job.recipe_hash)
                raise LLMBackendError("blocked until split")
            return super().run_inference(job)

    backend = Backend()
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    stats = MomentsStage().process(None, _city(), [_episode_with_chapters(_segments(60))], ctx)

    assert refused
    assert stats.ran == 1
    assert backend.calls.count("moment-summary-merge") == 1
