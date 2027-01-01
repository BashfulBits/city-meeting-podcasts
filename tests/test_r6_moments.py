from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm_deferred import write_deferred
from citypods.models import Episode
from citypods.moments import (
    apply_admission,
    ensure_moment_contract,
    normalize_quote_candidate,
    parse_transcript_segments,
    transcript_region,
)
from citypods.stages import StageContext, StageStats, _admit_r6_dispatch
from citypods.video_clips import caption_text, render_video_clip, video_clip_key
from tests._cas_fake import MemStorage


@pytest.mark.parametrize("tokens", [45000, 45001])
def test_retired_kimi_is_not_dispatched_and_recipe_identity_is_preserved(tokens):
    from citypods.compute.llm_lanes import lane_for
    from citypods.moments import moment_recipe_models, select_moment_models

    primary, backup = select_moment_models(tokens)
    lane = lane_for("r6-moments")
    assert set(primary + backup) <= set(lane.models + lane.backup_models)
    assert "moonshotai/kimi-k3" not in primary + backup
    previous = (
        ("gemini/gemini-3.5-flash-lite",)
        if tokens <= 45000
        else ("zai/glm-5.3-flash", "deepseek/deepseek-v4-flash", "moonshotai/kimi-k3")
    )
    assert moment_recipe_models(tokens) == previous


def test_existing_large_moments_are_reused_after_kimi_retirement(monkeypatch):
    from citypods.moments import recipe_hash
    from citypods.stages import MomentsStage
    from tests.test_stages import _city

    storage = MemStorage()
    storage.put_cas(
        "transcript.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nHello.\n", "text/vtt"
    )
    monkeypatch.setattr("citypods.compute.llm_policy.estimate_tokens", lambda _: 45001)
    city = _city()
    old_hash = recipe_hash(
        transcript_key="transcript.vtt",
        transcript_words_key=None,
        chapters=[],
        agenda_text_key=None,
        route_models=("zai/glm-5.3-flash", "deepseek/deepseek-v4-flash", "moonshotai/kimi-k3"),
        meeting_family=str(city.extra.get("meeting_family") or "default"),
        evaluation_policy="candidate-generation-v1",
    )
    ep = Episode(
        guid="episode",
        uid="episode",
        title="Meeting",
        published=datetime(2026, 1, 1, tzinfo=UTC),
        transcript_key="transcript.vtt",
        video_url="https://example.com/meeting",
        moments_llm_recipe_hash=old_hash,
    )

    class Backend:
        def run_inference(self, job):
            raise AssertionError("existing moments must not be reissued")

    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=Backend()
    )
    assert MomentsStage().process(None, city, [ep], ctx).reused == 1


def _candidate(**overrides):
    value = {
        "candidate_id": "r6-one",
        "meeting_family": "council",
        "provider_model": "gemini/gemini-3.6-flash",
        "prompt_version": "1",
        "duration_bucket": "20-44",
        "framing_profile": "social-vertical-v1",
        "quality_score": 0.9,
        "quote": "The project will improve safety for everyone in this district.",
        "start": 10,
        "end": 20,
    }
    value.update(overrides)
    return value


def test_r6_admission_budget_ignores_pending_and_cached_jobs():
    storage = MemStorage()
    ctx = StageContext(
        storage=storage,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        moment_max_dispatches=1,
    )
    stats = StageStats("moments")
    write_deferred(
        storage,
        "pending",
        JobHandle(task="moment-extraction", recipe_hash="pending", backend="v2", ref="remote"),
    )
    write_deferred(
        storage,
        "cached",
        JobResult(task="moment-extraction", recipe_hash="cached", output={}),
    )

    assert _admit_r6_dispatch(ctx, stats, "pending", "episode") == "pending"
    assert _admit_r6_dispatch(ctx, stats, "cached", "episode") == "cached"
    assert _admit_r6_dispatch(ctx, stats, "fresh", "episode") == "admitted"
    assert _admit_r6_dispatch(ctx, stats, "another", "episode") == "cap"
    assert ctx.moment_dispatches == 1
    assert stats.defer_reasons == {"llm-pending": 1, "rollout-dispatch-cap": 1}


def test_grounding_uses_contiguous_timed_transcript_text():
    segments = [{"start": 10, "end": 20, "text": _candidate()["quote"]}]
    assert transcript_region(_candidate()["quote"], segments) == (10.0, 20.0)
    assert (
        normalize_quote_candidate(
            _candidate(),
            episode_uid="episode",
            provider_model="gemini/gemini-3.6-flash",
            recipe="recipe",
            meeting_family="council",
            transcript_segments=segments,
        )["admission"]
        == "shadow"
    )
    assert (
        normalize_quote_candidate(
            {**_candidate(), "quote": "The project will improve safety."},
            episode_uid="episode",
            provider_model="gemini/gemini-3.6-flash",
            recipe="recipe",
            meeting_family="council",
            transcript_segments=segments,
        )
        is None
    )


def test_manual_decisions_override_the_technical_gate():
    assert apply_admission(_candidate(manual_status="Good"), technical_gate=True)["admission"] == (
        "admitted"
    )
    assert apply_admission(_candidate(manual_status="Reject"), technical_gate=True)[
        "admission"
    ] == ("rejected")
    text_only = apply_admission(_candidate(manual_status="Good"), technical_gate=False)
    assert text_only["admission"] == "admitted_text_only"
    assert text_only["display"] is True


def test_a_candidate_without_a_manual_decision_stays_a_hidden_shadow():
    shadow = apply_admission(_candidate(quality_score=0.99), technical_gate=True)
    assert (shadow["admission"], shadow["display"]) == ("shadow", False)
    assert (
        apply_admission(_candidate(manual_status="Borderline"), technical_gate=True)["display"]
        is False
    )


def test_vtt_parser_accepts_cue_settings_and_quote_padding():
    segments = parse_transcript_segments(
        b"WEBVTT\n\n00:00:10.000 --> 00:00:20.000 align:start\n"
        b"The project will improve safety for everyone in this district.\n"
    )
    candidate = normalize_quote_candidate(
        _candidate(),
        episode_uid="episode",
        provider_model="gemini/gemini-3.6-flash",
        recipe="recipe",
        meeting_family="council",
        transcript_segments=segments,
    )
    assert candidate is not None
    assert candidate["start"] == 10.0
    assert candidate["end"] == 20.0


def test_clips_are_recipe_addressed():
    source_a = video_clip_key("episode", 10, 20, "timeline", source_identity="source-a")
    assert source_a != video_clip_key(
        "episode", 10, 20, "changed-timeline", source_identity="source-a"
    )
    assert source_a != video_clip_key("episode", 10, 20, "timeline", source_identity="source-b")
    assert caption_text([{"start": 10, "end": 20, "text": "A & B"}], 10, 20) == "A & B"


def test_video_renderer_keeps_audio_and_uses_the_ffprobe_binary(monkeypatch):
    import citypods.video_clips as clips

    commands: list[list[str]] = []

    class Storage:
        def exists(self, key):
            return False

        def put_file(self, key, path, content_type):
            assert content_type == "video/mp4"
            assert path.exists()
            return "https://cdn.example/clips/r6.mp4"

    def fake_run(command, **kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"mp4")
        return None

    monkeypatch.setattr(clips, "_safe_media_url", lambda value: value)
    monkeypatch.setattr(clips, "_probe_size", lambda binary, value: (1280, 720))
    monkeypatch.setattr(clips, "_speaker_anchor", lambda *args: None)
    monkeypatch.setattr(clips.subprocess, "run", fake_run)
    episode = Episode(
        guid="episode",
        title="Council meeting",
        published=datetime(2026, 1, 1, tzinfo=UTC),
        video_url="https://video.example/meeting.mp4",
    )
    rendered = render_video_clip(
        episode,
        _candidate(),
        source_url=episode.video_url,
        source_identity="meeting.mp4",
        binary="ffmpeg-custom",
        probe_binary="ffprobe-custom",
        storage=Storage(),
        segments=[{"start": 10, "end": 20, "text": _candidate()["quote"]}],
        timeline_version="identity",
    )
    assert rendered["status"] == "ready"
    assert commands[0][0] == "ffmpeg-custom"
    assert "-an" not in commands[0]
    assert commands[0][commands[0].index("-c:a") + 1] == "aac"


# --- pull-quote criteria and word-accurate timing (2026-09-24) ---------------------------------

from citypods import moments as _moments  # noqa: E402

_SEGMENTS = [
    {
        "start": 100.0,
        "end": 115.0,
        "text": "Thank you. Parking minimums blocked my bakery expansion.",
    },
    {"start": 115.0, "end": 130.0, "text": "We need a vote tonight."},
]
_WORDS = [
    {"text": w, "start": s, "end": s + 0.4}
    for w, s in [
        ("Thank", 100.0),
        ("you.", 100.5),
        ("Parking", 106.0),
        ("minimums", 106.5),
        ("blocked", 107.0),
        ("my", 107.5),
        ("bakery", 108.0),
        ("expansion.", 108.5),
        ("We", 115.0),
        ("need", 115.5),
        ("a", 116.0),
        ("vote", 116.5),
        ("tonight.", 117.0),
    ]
]


def test_a_quote_keeps_its_exact_spoken_span_from_word_timing():
    quote = "Parking minimums blocked my bakery expansion."
    assert _moments.quote_timing(quote, _SEGMENTS, _WORDS) == (106.0, 108.9, "words")
    # Without a words sidecar the cue-level span is the fallback, and says so.
    assert _moments.quote_timing(quote, _SEGMENTS, None) == (100.0, 115.0, "cues")


def test_a_short_quote_is_widened_to_the_minimum_clip_not_dropped():
    candidate = _moments.normalize_quote_candidate(
        {"quote": "Parking minimums blocked my bakery expansion.", "quality_score": 0.8},
        episode_uid="ep",
        provider_model="m",
        recipe="r",
        meeting_family="council",
        transcript_segments=_SEGMENTS,
        transcript_words=_WORDS,
    )
    assert candidate is not None
    assert (candidate["quote_start"], candidate["quote_end"], candidate["timing_source"]) == (
        106.0,
        108.9,
        "words",
    )
    assert candidate["end"] - candidate["start"] == _moments.MOMENTS_MIN_SECONDS
    assert (
        candidate["start"] <= candidate["quote_start"] < candidate["quote_end"] <= candidate["end"]
    )


def test_a_repeated_phrase_resolves_to_the_occurrence_inside_the_matched_cue():
    words = _WORDS + [{"text": "vote", "start": 300.0, "end": 300.4}]
    assert _moments.word_region("vote", words, near=(115.0, 130.0)) == (116.5, 116.9)
    assert _moments.word_region("vote", words) is None  # ambiguous without the cue


def test_decisions_carry_word_accurate_timing():
    decision = _moments.normalize_decision_candidate(
        {"quote": "We need a vote tonight.", "decision_type": "deferred"},
        provider_model="m",
        transcript_segments=_SEGMENTS,
        transcript_words=_WORDS,
    )
    assert (decision["start"], decision["end"], decision["timing_source"]) == (
        115.0,
        117.4,
        "words",
    )


def test_extraction_prompt_carries_the_pull_quote_criteria():
    assert _moments.PULL_QUOTE_CRITERIA in _moments.MOMENTS_SYSTEM_PROMPT
    criteria = _moments.PULL_QUOTE_CRITERIA
    assert "Any civic topic qualifies" in criteria  # emphasis, not a restriction
    assert "never name a member of the public" in criteria
    assert _moments.MOMENTS_PROMPT_VERSION == "2"


def test_a_word_match_outside_the_matched_cue_falls_back_to_the_cue():
    # The only word-level occurrence is far from the cue the quote matched: keep the cue span.
    words = [{"text": "vote", "start": 300.0, "end": 300.4}]
    assert _moments.word_region("vote", words, near=(115.0, 130.0)) is None
    timing = _moments.quote_timing("We need a vote tonight.", _SEGMENTS, words)
    assert timing == (115.0, 130.0, "cues")


@pytest.mark.parametrize(
    "payload",
    [
        b'{"segments": null}',
        b'{"segments": [null, {"words": null},'
        b' {"words": [null, "w", {"w": "ok", "s": 1, "e": 2}]}]}',
        b"not json",
        b'["segments"]',
    ],
)
def test_a_malformed_words_sidecar_never_raises(payload):
    words = _moments.parse_words_sidecar(payload)
    assert all(word["text"] == "ok" for word in words)


def test_captions_show_only_words_spoken_inside_the_clip():
    from citypods.video_clips import caption_cues

    # The clip (105-111 s) is narrower than the cue (100-115 s): only the words it plays appear.
    cues = caption_cues(_SEGMENTS, 105.0, 111.0, _WORDS)
    assert [cue["text"] for cue in cues] == ["Parking minimums blocked my bakery expansion."]
    assert caption_text(_SEGMENTS, 105.0, 111.0, _WORDS) == cues[0]["text"]
    # Without word timing, whole overlapping cues are kept (previous behavior).
    assert caption_text(_SEGMENTS, 105.0, 111.0) == _SEGMENTS[0]["text"]


def test_the_moments_output_reservation_covers_real_reasoning_use():
    # At 4,096 a reasoning model spent the whole budget thinking and returned empty content; at
    # 16,384 the reservation was below what these models actually write (p90 35,313 on OrcaRouter
    # GLM 5.3 Flash), so TPM admission under-counted every call (llm-budget-monitor #1870).
    import json as _json
    from pathlib import Path as _Path

    from citypods.compute.llm_lanes import lane_for

    assert _moments.MOMENTS_OUTPUT_TOKEN_BUDGET >= 36_864
    catalog = _json.loads(
        (
            _Path(__file__).resolve().parents[1]
            / "workers/llm-dispatch-v2/src/dispatch_limits.json"
        ).read_text()
    )
    for model in lane_for("r6-moments").models:
        # A route whose own output limit is below the lane's reservation cannot serve a moments
        # job at all (routeFitsContext: `outputTokens <= outputLimit`), which is the honest
        # outcome -- it would truncate the answer. Every model must still have one that can.
        capable = [
            route_id
            for route_id in catalog["model_routes_map"][model]
            if catalog["routes_by_id"][route_id]["output_context_limit"]
            >= _moments.MOMENTS_OUTPUT_TOKEN_BUDGET
        ]
        assert capable, model


def test_the_tagger_output_budget_leaves_room_for_reasoning_on_every_route():
    # At 1,024 Kilo step-3.7-flash spent the whole budget reasoning and returned empty content.
    import json as _json
    from pathlib import Path as _Path

    from citypods.compute.llm_lanes import lane_for
    from citypods.tags import TAG_OUTPUT_TOKEN_BUDGET

    assert TAG_OUTPUT_TOKEN_BUDGET >= 8_192
    catalog = _json.loads(
        (
            _Path(__file__).resolve().parents[1]
            / "workers/llm-dispatch-v2/src/dispatch_limits.json"
        ).read_text()
    )
    aliases = catalog.get("model_aliases", {})
    for model in lane_for("topic-tags:tagger").models:
        canonical = model
        while canonical in aliases and aliases[canonical] != canonical:
            canonical = aliases[canonical]
        for route_id in catalog["model_routes_map"][canonical]:
            route = catalog["routes_by_id"][route_id]
            assert route["output_context_limit"] >= TAG_OUTPUT_TOKEN_BUDGET, route_id


@pytest.mark.parametrize(
    "bad_output",
    [
        {"choices": [{"message": {"content": '{"summary": []}'}}]},
        {"choices": [{"message": {"content": "not JSON"}}]},
        [],
    ],
)
def test_moments_recover_a_bad_cached_answer_under_the_same_recipe(monkeypatch, bad_output):

    from citypods.compute.llm_deferred import look_up_deferred
    from citypods.stages import MomentsStage
    from tests.test_stages import _city

    storage = MemStorage()
    storage.put_cas(
        "transcript.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nHello.\n", "text/vtt"
    )
    monkeypatch.setattr("citypods.moments.recipe_hash", lambda **kwargs: "same-recipe")
    bad = JobResult(
        task="moment-extraction",
        recipe_hash="same-recipe",
        output=bad_output,
    )
    write_deferred(storage, "same-recipe", bad)

    class Backend:
        name = "fake"
        new_calls = 0

        def run_inference(self, job):
            existing = look_up_deferred(storage, job.recipe_hash)
            if existing is not None:
                return existing
            self.new_calls += 1
            result = JobResult(
                task=job.task,
                recipe_hash=job.recipe_hash,
                output={
                    "choices": [{"message": {"content": "{}"}}],
                },
            )
            write_deferred(storage, job.recipe_hash, result)
            return result

    backend = Backend()
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=backend
    )
    ep = Episode(
        guid="episode",
        uid="episode",
        title="Meeting",
        published=datetime(2026, 1, 1, tzinfo=UTC),
        transcript_key="transcript.vtt",
        video_url="https://example.com/meeting",
    )
    stage = MomentsStage()
    failed = stage.process(None, _city(), [ep], ctx)
    assert len(failed.errors) == 1
    assert backend.new_calls == 0
    assert look_up_deferred(storage, "same-recipe") is None
    recovered = stage.process(None, _city(), [ep], ctx)
    assert recovered.ran == 1
    assert backend.new_calls == 1
    assert ep.moments_llm_recipe_hash == "same-recipe"


@pytest.mark.parametrize(
    "status,count,expected",
    [
        ("exhausted", 3, "exhausted"),
        ("retryable", 3, "exhausted"),
        ("structural_blocked", 0, "admitted"),
    ],
)
def test_moments_retry_ceiling_does_not_spend_new_work_slots(status, count, expected):
    import json

    from citypods.compute.llm_deferred import deferred_failure_key

    storage = MemStorage()
    storage.put_cas(
        deferred_failure_key("blocked"),
        json.dumps(
            {
                "status": status,
                "failure_count": count,
            }
        ).encode(),
        "application/json",
    )
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_max_dispatches=1
    )
    stats = StageStats("moments")
    assert _admit_r6_dispatch(ctx, stats, "blocked", "episode") == expected
    if expected == "exhausted":
        assert ctx.moment_dispatches == 0
        assert _admit_r6_dispatch(ctx, stats, "fresh", "other") == "admitted"
    assert ctx.moment_dispatches == 1


def _legacy_moments_handle():
    from citypods.compute.llm_policy import DeferredLLMRequest, LLMRequestPolicy

    return JobHandle(
        task="moment-extraction",
        recipe_hash="legacy-recipe",
        backend="llm-dispatch-v2",
        ref="deferred:old",
        structured_output="moment-extraction",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "outdated request"},),
            policy=LLMRequestPolicy(
                allowed_models=("gemini/gemini-3.1-flash-lite",),
                queue_only=True,
                purpose="r6-moments",
            ),
            output_token_budget=16384,
            metadata_version=0,
        ),
    )


def test_moments_producer_replans_only_unsubmitted_legacy_work(monkeypatch):
    from citypods.compute.llm_deferred import look_up_deferred
    from citypods.moments import MOMENTS_OUTPUT_TOKEN_BUDGET
    from citypods.stages import MomentsStage
    from tests.test_stages import _city

    storage = MemStorage()
    storage.put_cas(
        "transcript.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nHello.\n", "text/vtt"
    )
    legacy = _legacy_moments_handle()
    write_deferred(storage, legacy.recipe_hash, legacy)
    monkeypatch.setattr("citypods.moments.recipe_hash", lambda **kwargs: legacy.recipe_hash)
    submitted = []

    class Backend:
        name = "fake"

        def run_inference(self, job):
            assert look_up_deferred(storage, job.recipe_hash) is None
            submitted.append(job)
            accepted = JobHandle(
                task=job.task,
                recipe_hash=job.recipe_hash,
                backend="llm-dispatch-v2",
                ref="accepted",
            )
            write_deferred(storage, job.recipe_hash, accepted)
            return accepted

    ctx = StageContext(
        storage=storage,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        moment_backend=Backend(),
        moment_max_dispatches=1,
    )
    ep = Episode(
        guid="episode",
        uid="episode",
        title="Meeting",
        video_url="https://example.com",
        published=datetime(2026, 1, 1, tzinfo=UTC),
        transcript_key="transcript.vtt",
    )
    stage = MomentsStage()
    stage.process(None, _city(), [ep], ctx)
    assert len(submitted) == 1
    job = submitted[0]
    assert job.inputs["max_tokens"] == MOMENTS_OUTPUT_TOKEN_BUDGET
    assert job.inputs["max_tokens_mode"] == "route_max"
    assert job.inputs["llm_policy"].allowed_models == ("gemini/gemini-3.5-flash-lite",)
    assert job.inputs["llm_policy"].backup_models
    stage.process(None, _city(), [ep], ctx)
    assert len(submitted) == 1
    assert look_up_deferred(storage, legacy.recipe_hash).ref == "accepted"


def test_moments_replan_respects_cap_and_refunds_slot_on_unavailable_state(monkeypatch):
    from citypods.compute.llm_deferred import look_up_deferred

    storage = MemStorage()
    legacy = _legacy_moments_handle()
    write_deferred(storage, legacy.recipe_hash, legacy)
    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_max_dispatches=0
    )
    stats = StageStats("moments")
    assert _admit_r6_dispatch(ctx, stats, legacy.recipe_hash, "ep") == "cap"
    assert look_up_deferred(storage, legacy.recipe_hash) == legacy
    ctx.moment_max_dispatches = 1
    monkeypatch.setattr(storage, "delete", lambda key: (_ for _ in ()).throw(OSError("offline")))
    assert _admit_r6_dispatch(ctx, stats, legacy.recipe_hash, "ep") == "pending"
    assert ctx.moment_dispatches == 0
    assert look_up_deferred(storage, legacy.recipe_hash) == legacy


def test_fit_smallest_prefers_smallest_fitting_main_only(monkeypatch):
    from citypods import moments
    from citypods.moments import (
        select_moment_models,
        select_moment_models_fit_smallest,
        split_moments_request,
    )

    mains = ("tiny-main", "huge-main")
    monkeypatch.setattr(moments, "moment_main_models", lambda: mains)
    monkeypatch.setattr(moments, "moment_backup_models", lambda: ("backup-only",))
    monkeypatch.setattr(
        moments,
        "_moment_model_static_cap",
        lambda model, budget: 10_000 if model == "tiny-main" else 100_000,
    )
    allowed, backup = select_moment_models_fit_smallest(5_000)
    assert allowed == ("tiny-main", "huge-main")
    assert backup == ("backup-only",)
    allowed_large, _ = select_moment_models_fit_smallest(50_000)
    assert allowed_large == ("huge-main",)
    # Exact-cap boundary: a budget equal to the small cap still fits both mains.
    allowed_exact, _ = select_moment_models_fit_smallest(10_000)
    assert allowed_exact == ("tiny-main", "huge-main")
    halves = split_moments_request([{"title": "a"}, {"title": "b"}])
    assert halves == [[{"title": "a"}], [{"title": "b"}]]
    assert split_moments_request([{"title": "only"}]) is None

    monkeypatch.setenv("CITYPODS_MOMENTS_FIT_SMALLEST", "1")
    allowed_env, _ = select_moment_models(50_000)
    assert allowed_env == ("huge-main",)


def test_recipe_identity_ignores_catalog_caps_when_fit_smallest(monkeypatch):
    from citypods import moments

    monkeypatch.setenv(moments.MOMENTS_FIT_SMALLEST_ENV, "1")
    # A cap decrease that changes the fitted dispatch selection must not leak into the recipe.
    monkeypatch.setattr(moments, "_moment_model_static_cap", lambda model, budget: 100)
    recipe = moments.moment_recipe_models(50_000)
    assert recipe == (*moments.MOMENT_LARGE_RECIPE_MODELS, "moonshotai/kimi-k3")
    assert moments.moment_recipe_models(5_000) == moments.MOMENT_SHORT_PRIMARY_MODELS
    allowed, _ = moments.select_moment_models(50_000)
    assert set(allowed) == set(moments.moment_main_models())
    assert tuple(allowed) != recipe[: len(allowed)]
    # Same inputs hash identically with fit-smallest off: toggling the rollout reuses results.
    monkeypatch.delenv(moments.MOMENTS_FIT_SMALLEST_ENV, raising=False)
    assert moments.moment_recipe_models(50_000) == recipe


def test_counted_cap_is_the_unratioed_static_cap(monkeypatch):
    from types import SimpleNamespace

    from citypods.compute import llm_policy
    from citypods.moments import (
        MOMENTS_OUTPUT_TOKEN_BUDGET,
        _moment_model_counted_cap,
    )

    glm_routes = llm_policy.ROUTE_CANDIDATES["zai/glm-5.3-flash"]
    expected_caps = []
    for glm_route in glm_routes:
        if MOMENTS_OUTPUT_TOKEN_BUDGET > glm_route.output_context_limit:
            continue
        caps = [glm_route.input_context_limit - MOMENTS_OUTPUT_TOKEN_BUDGET]
        if glm_route.hard_input_ceiling:
            caps.append(glm_route.hard_input_ceiling)
        tpm = getattr(getattr(glm_route, "quota", None), "tpm", None)
        if tpm:
            burst = getattr(glm_route, "burst_tokens", None) or tpm
            caps.append(burst - MOMENTS_OUTPUT_TOKEN_BUDGET)
        expected_caps.append(min(caps))
    assert expected_caps
    assert _moment_model_counted_cap("zai/glm-5.3-flash", MOMENTS_OUTPUT_TOKEN_BUDGET) == max(
        expected_caps
    )
    assert _moment_model_counted_cap("no-such-model", MOMENTS_OUTPUT_TOKEN_BUDGET) is None

    route = SimpleNamespace(
        output_context_limit=8_192,
        input_context_limit=262_144,
        hard_input_ceiling=16_000,
        burst_tokens=16_000,
        quota=SimpleNamespace(tpm=14_400),
    )
    monkeypatch.setattr(llm_policy, "ROUTE_CANDIDATES", {"example/gemma": (route,)})
    assert _moment_model_counted_cap("example/gemma", 2_048) == 16_000 - 2_048
    assert _moment_model_counted_cap("example/gemma", 16_000) is None


def test_counted_reprieve_admits_a_dense_packet(monkeypatch):
    from citypods import moments

    monkeypatch.setattr(
        moments, "counted_moment_inputs", lambda *args, **kwargs: {"tiny-main": 5_000}
    )
    monkeypatch.setattr(moments, "_moment_model_counted_cap", lambda model, budget: 10_000)
    assert moments.moment_packet_counted_fits([{"role": "user", "content": "x"}], ("tiny-main",))
    monkeypatch.setattr(
        moments, "counted_moment_inputs", lambda *args, **kwargs: {"tiny-main": 50_000}
    )
    assert not moments.moment_packet_counted_fits(
        [{"role": "user", "content": "x"}], ("tiny-main",)
    )
    # Nothing countable: the hold stands.
    monkeypatch.setattr(moments, "counted_moment_inputs", lambda *args, **kwargs: {})
    assert not moments.moment_packet_counted_fits(
        [{"role": "user", "content": "x"}], ("tiny-main",)
    )


def _oversize_moments_episode(storage):
    storage.put_cas(
        "transcript.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nHello.\n", "text/vtt"
    )
    return Episode(
        guid="episode",
        uid="episode",
        title="Meeting",
        published=datetime(2026, 1, 1, tzinfo=UTC),
        transcript_key="transcript.vtt",
        video_url="https://example.com/meeting",
    )


def test_fit_smallest_hold_defers_an_uncountable_oversize_packet(monkeypatch):
    from citypods import moments
    from citypods.stages import MomentsStage
    from tests.test_stages import _city

    storage = MemStorage()
    monkeypatch.setenv(moments.MOMENTS_FIT_SMALLEST_ENV, "1")
    monkeypatch.setattr("citypods.compute.llm_policy.estimate_tokens", lambda _: 10**9)
    monkeypatch.setattr(moments, "moment_packet_counted_fits", lambda *args, **kwargs: False)

    class Backend:
        name = "fake"

        def run_inference(self, job):
            raise AssertionError("held packets must never dispatch")

    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=Backend()
    )
    stats = MomentsStage().process(None, _city(), [_oversize_moments_episode(storage)], ctx)
    assert stats.defer_reasons == {"over-input-cap": 1}


def test_fit_smallest_reprieve_submits_a_counted_fit_packet(monkeypatch):
    from citypods import moments
    from citypods.compute.base import JobHandle
    from citypods.stages import MomentsStage
    from tests.test_stages import _city

    storage = MemStorage()
    monkeypatch.setenv(moments.MOMENTS_FIT_SMALLEST_ENV, "1")
    monkeypatch.setattr("citypods.compute.llm_policy.estimate_tokens", lambda _: 10**9)
    monkeypatch.setattr(moments, "moment_packet_counted_fits", lambda *args, **kwargs: True)

    class Backend:
        name = "fake"

        def run_inference(self, job):
            return JobHandle(
                task=job.task, recipe_hash=job.recipe_hash, backend="fake", ref="pending"
            )

    ctx = StageContext(
        storage=storage, ffmpeg=None, max_kbps=96, dry_run=False, moment_backend=Backend()
    )
    stats = MomentsStage().process(None, _city(), [_oversize_moments_episode(storage)], ctx)
    assert stats.defer_reasons == {"llm-pending": 1}


def test_summary_point_hard_limit_is_1200_while_the_schema_the_model_sees_says_400():
    from pydantic import ValidationError

    model = _moments.ensure_moment_contract()
    point = {"chapter_id": "0", "text": "x" * 1000, "confidence": 0.5}
    assert model.model_validate({"summary_points": [point]}).summary_points[0].text == "x" * 1000
    with pytest.raises(ValidationError):
        model.model_validate({"summary_points": [{**point, "text": "x" * 1201}]})
    schema = model.model_json_schema()
    point_schema = schema["$defs"]["SummaryPoint"]["properties"]["text"]
    assert point_schema["maxLength"] == 400


def test_moment_reply_repairs_score_scale_and_blank_chapters():
    model = _moments.ensure_moment_contract()
    reply = {
        "summary_points": [
            {"chapter_id": "1", "text": "Budget adopted."},
            {"chapter_id": "", "text": "No chapter."},
        ],
        "pull_quotes": [
            {"quote": "We need this road", "quality_score": 8},
            {"quote": "Fix the pipes now", "quality_score": "0.5"},
        ],
        "decisions": [{"chapter_id": "", "decision_type": "approved", "quote": "Motion carries"}],
    }

    parsed = model.model_validate(reply).model_dump()

    assert [row["chapter_id"] for row in parsed["summary_points"]] == ["1"]
    # One scale for the whole reply, so the order of the scores is kept.
    assert [row["quality_score"] for row in parsed["pull_quotes"]] == [0.8, 0.05]
    assert parsed["decisions"][0]["chapter_id"] == ""
    # The model is still asked for a chapter on every decision.
    schema = model.model_json_schema()
    assert schema["$defs"]["Decision"]["properties"]["chapter_id"]["minLength"] == 1


def test_moment_reply_with_a_score_on_no_known_scale_is_still_refused():
    model = _moments.ensure_moment_contract()
    with pytest.raises(ValueError):
        model.model_validate({"pull_quotes": [{"quote": "abc def", "quality_score": 500}]})


def test_junk_item_keys_do_not_discard_a_moments_reply():
    model = ensure_moment_contract()
    parsed = model.model_validate(
        {
            "summary_points": [{"chapter_id": "c1", "text": "The budget passed.", "net": 1}],
            "pull_quotes": [{"quote": "We will vote.", "What is the chapter text?": "x"}],
        }
    )
    assert parsed.summary_points[0].text == "The budget passed."
    assert parsed.pull_quotes[0].quote == "We will vote."
    for bad in (
        {"summary_points": [{"chapter_id": "c1", "summary": "The budget passed."}]},
        {"decisions": [{}]},
    ):
        with pytest.raises(ValidationError):
            model.model_validate(bad)


def test_an_over_long_quote_is_dropped_without_losing_the_reply():
    model = ensure_moment_contract()
    long = "word " * 101
    parsed = model.model_validate(
        {
            "pull_quotes": [{"quote": long, "quality_score": 8}, {"quote": "We will vote."}],
            "decisions": [{"chapter_id": "c1", "decision_type": "approved", "quote": long}],
        }
    )
    assert [row.quote for row in parsed.pull_quotes] == ["We will vote."]
    assert parsed.decisions == []
    assert (
        model.model_json_schema()["$defs"]["PullQuote"]["properties"]["quote"]["maxLength"] == 500
    )
