"""Tests for the enrichment-stage pipeline."""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from concurrent.futures import Future
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from citypods.agenda_text import AgendaTextAssessment
from citypods.durations import episode_served_duration_seconds
from citypods.models import City, Episode
from citypods.speaker_store import SpeakerStore
from citypods.stages import (
    DIARIZE_DEFAULT_RUNTIME_RATIO,
    AgendaTextStage,
    AudioStage,
    DiarizeRuntimeLog,
    LinksStage,
    NativeDiarizeStage,
    StageContext,
    StageStats,
    TimelineStage,
    _diarize_fits_remaining_budget,
    _is_unplanned_multi_part,
    _mark_stage_complete,
    _needs_part_replan,
    _read_judge_transcript_bytes,
    default_stages,
    enrich_stages,
    render_stages,
    run_stages,
    stage_input_fingerprint,
    stage_is_dirty,
    stage_output_pointer,
)
from citypods.storage import StorageReadUnavailable
from citypods.storage.local import LocalStorage
from citypods.timeline import SourceMedia


def test_judge_transcript_reads_accept_a_matching_public_cdn_object():
    import hashlib

    content = b"provider transcript bytes"
    digest = hashlib.sha1(content).hexdigest()[:12]
    key = f"transcripts/source/episode-provider-{digest}.txt"

    class Storage:
        name = "b2"

        def public_url(self, object_key):
            return f"https://audio.citymeetings.fyi/{object_key}"

        def exists(self, object_key):
            pytest.fail(f"B2 fallback should not check existence for {object_key}")

    class Response:
        headers = {"CF-Cache-Status": "HIT"}

        def __init__(self):
            self.content = content

        def raise_for_status(self):
            return None

        def close(self):
            return None

    class Session:
        def get(self, url, *, timeout):
            assert url == f"https://audio.citymeetings.fyi/{key}"
            assert timeout == 30
            return Response()

    metrics = Counter()
    assert _read_judge_transcript_bytes(Storage(), key, Session(), metrics) == content
    assert metrics["transcript_cdn_attempts"] == 1
    assert metrics["transcript_cdn_cache_hits"] == 1
    assert metrics["transcript_b2_fallback_reads"] == 0


def test_judge_transcript_reads_fall_back_to_b2_on_provider_hash_mismatch(tmp_path):
    content = b"origin transcript bytes"
    key = "transcripts/source/episode-provider-000000000000.txt"

    class Storage:
        name = "b2"

        def public_url(self, object_key):
            return f"https://audio.citymeetings.fyi/{object_key}"

        def exists(self, object_key):
            assert object_key == key
            return True

        def get_file(self, object_key, path):
            assert object_key == key
            path.write_bytes(content)
            return True

    class Response:
        headers = {"CF-Cache-Status": "HIT"}
        content = b"stale CDN bytes"

        def raise_for_status(self):
            return None

        def close(self):
            return None

    class Session:
        def get(self, _url, *, timeout):
            assert timeout == 30
            return Response()

    metrics = Counter()
    assert _read_judge_transcript_bytes(Storage(), key, Session(), metrics) == content
    assert metrics["transcript_cdn_integrity_mismatches"] == 1
    assert metrics["transcript_cdn_origin_fallbacks"] == 1
    assert metrics["transcript_b2_fallback_reads"] == 1
    assert metrics["transcript_b2_fallback_bytes"] == len(content)


class FakeFfmpeg:
    def __init__(self):
        self.calls: list[str] = []

    def extract_audio(
        self,
        timeline,
        sources_by_id,
        dest,
        chapters=None,
        *,
        sources=None,
        loudness_profile=None,
        processing_profile=None,
        asset_resolver=None,
    ) -> None:
        first_url = next(iter(sources_by_id.values())) if sources_by_id else ""
        self.calls.append(first_url)
        dest.write_bytes(b"fake" * 2048)  # > #39 truncation-guard byte floor


class FakeProvider:
    def resolve_media_url(self, episode, source):
        return episode.video_url


def _city():
    return City(
        slug="x-tx",
        provider="civicplus",
        source={"feed_url": "x"},
        podcast_title="X",
        podcast_author="City of X",
        podcast_email="",
        podcast_description="d",
    )


def _ep(guid):
    return Episode(
        guid=guid,
        uid=f"uid-{guid}",
        title=f"M {guid}",
        published=datetime(2026, 5, 20, tzinfo=UTC),
        video_url="https://src/x.m3u8",
        media_kind="hls",
        body="City Council",
    )


def test_native_diarization_fingerprint_changes_with_model_recipe():
    city = _city()
    episode = _ep("one")
    baseline = stage_input_fingerprint(
        "native_diarize",
        episode,
        city,
        speaker_config={
            "model": "pyannote/speaker-diarization-community-1",
            "embedding_model": "pyannote/embedding",
        },
    )
    changed = stage_input_fingerprint(
        "native_diarize",
        episode,
        city,
        speaker_config={
            "model": "another-model",
            "embedding_model": "pyannote/embedding",
        },
    )
    assert baseline != changed


def test_native_diarization_uses_its_own_measured_runtime_budget(tmp_path):
    path = tmp_path / "diarize-runtime.json"
    log = DiarizeRuntimeLog(path)
    log.append(diarize_seconds=30.0, recording_seconds=10.0, recipe="recipe-a")
    restored = DiarizeRuntimeLog(path)
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 100,
        diarize_start_reserve_seconds=75,
    )
    fits, estimate, remaining = _diarize_fits_remaining_budget(ctx, restored, 10.0, "recipe-a")
    assert not fits
    assert estimate == 30.0
    assert remaining is not None and remaining <= 100
    assert _diarize_fits_remaining_budget(ctx, restored, 10.0, "recipe-b")[0]


def test_unmeasured_diarize_recipe_is_bounded_by_the_seeded_ratio(tmp_path):
    """Regression guard for run 51 (denton-tx, 2026-09-05): a recipe with no samples used to be
    admitted with *no* estimate at all, so one oversized first item could eat a whole run's
    budget. An engine swap resets every recipe's history, so this must stay bounded."""
    log = DiarizeRuntimeLog(tmp_path / "diarize-runtime.json")
    assert not log.has_samples_for("fresh-recipe")

    # A 4-hour meeting against a 10-minute remaining window must NOT be admitted.
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 600,
        diarize_start_reserve_seconds=60,
    )
    fits, estimate, _ = _diarize_fits_remaining_budget(ctx, log, 4 * 3600.0, "fresh-recipe")
    assert not fits
    assert estimate == pytest.approx(4 * 3600.0 * DIARIZE_DEFAULT_RUNTIME_RATIO)

    # A short meeting still fits in that same window.
    assert _diarize_fits_remaining_budget(ctx, log, 120.0, "fresh-recipe")[0]

    # Once a real sample lands, the measured ratio replaces the seed.
    log.append(diarize_seconds=10.0, recording_seconds=100.0, recipe="fresh-recipe")
    assert log.has_samples_for("fresh-recipe")
    assert log.estimate_seconds(100.0, recipe="fresh-recipe") == pytest.approx(10.0)


def test_native_diarization_errors_remain_retryable():
    city = _city()
    episode = _ep("one")
    episode.speakers_error = "native-diarize-error: temporary storage failure"
    stage = NativeDiarizeStage()

    assert stage_output_pointer("native_diarize", episode) is None
    assert stage_is_dirty(stage, episode, city)
    assert "native_diarize" not in episode.stage_completion


@pytest.mark.parametrize(
    ("stage_name", "error", "dirty"),
    [
        ("audio", None, False),
        ("audio", "memory", True),
        ("timeline", "memory", False),
        ("timeline", "timeline-cache", True),
    ],
)
def test_completion_marker_does_not_hide_a_stored_audio_failure(stage_name, error, dirty):
    city = _city()
    episode = _ep("one")
    stage = SimpleNamespace(name=stage_name, version="1")
    episode.stage_completion[stage_name] = {
        "state": "complete",
        "version": "1",
        "input_fingerprint": stage_input_fingerprint(stage, episode, city),
        "output": stage_output_pointer(stage_name, episode),
    }
    episode.materialize_error = error

    assert stage_is_dirty(stage, episode, city) is dirty


def test_native_diarization_no_output_marker_remains_dirty():
    city = _city()
    episode = _ep("one")
    episode.stage_completion["native_diarize"] = {
        "state": "complete",
        "version": NativeDiarizeStage.version,
        "input_fingerprint": stage_input_fingerprint(
            "native_diarize", episode, city, speaker_config={}
        ),
        "output": None,
    }

    assert stage_is_dirty(NativeDiarizeStage(), episode, city, speaker_config={})


def test_native_diarize_mark_complete_respects_city_entity():
    city = City(
        slug="denton-tx-city-council",
        city_entity="denton-tx",
        provider="granicus",
        source={"feed_url": "x"},
        podcast_title="Denton City Council",
        podcast_author="City of Denton",
        podcast_email="",
        podcast_description="d",
    )
    speaker_config = {
        "pilot_bodies": [
            {
                "city": "denton-tx",
                "body": "City Council",
                "capture_context": "council-chamber-v1",
            }
        ]
    }
    ep_selected = _ep("selected")
    ep_selected.body = "City Council"
    ep_selected.speakers_key = "audio/speakers-selected.json"

    ep_unselected = _ep("unselected")
    ep_unselected.body = "Planning and Zoning Commission"
    ep_unselected.speakers_key = "audio/speakers-unselected.json"

    ep_no_output = _ep("no-output")
    ep_no_output.body = "City Council"
    ep_no_output.speakers_key = None

    stage = NativeDiarizeStage()
    stat = StageStats(stage.name)
    _mark_stage_complete(
        stage,
        [ep_selected, ep_unselected, ep_no_output],
        city,
        stat,
        speaker_config=speaker_config,
    )

    # ep_selected is marked complete because canonical_city_slug ("denton-tx") matches pilot config
    assert "native_diarize" in ep_selected.stage_completion
    assert ep_selected.stage_completion["native_diarize"]["state"] == "complete"
    assert (
        ep_selected.stage_completion["native_diarize"]["output"] == "audio/speakers-selected.json"
    )

    # ep_unselected is NOT marked complete because its body is not in the pilot
    assert "native_diarize" not in ep_unselected.stage_completion

    # ep_no_output is NOT marked complete because stage_output_pointer is None
    assert "native_diarize" not in ep_no_output.stage_completion


def test_native_diarize_process_identifies_pilot_body_with_city_entity(tmp_path):
    city = City(
        slug="denton-tx-city-council",
        city_entity="denton-tx",
        provider="granicus",
        source={"feed_url": "x"},
        podcast_title="Denton City Council",
        podcast_author="City of Denton",
        podcast_email="",
        podcast_description="d",
    )
    ctx = _ctx(tmp_path)
    ctx.speaker_config = {
        "enabled": True,
        "pilot_bodies": [
            {
                "city": "denton-tx",
                "body": "City Council",
                "capture_context": "council-chamber-v1",
            }
        ],
    }
    stage = NativeDiarizeStage()

    # Episode with pilot body
    ep_pilot = _ep("pilot")
    ep_pilot.body = "City Council"
    ep_pilot.hosted_audio_url = "https://cdn/audio.m4a"
    ep_pilot.transcript_synced = True
    ep_pilot.transcript_words_key = None  # Triggers missing-timed-words deferral

    # Episode with unselected body
    ep_unselected = _ep("other")
    ep_unselected.body = "Library Board"

    stats = stage.process(FakeProvider(), city, [ep_pilot, ep_unselected], ctx)

    # ep_unselected records "pilot-not-selected" quality metric
    assert stats.quality_counts.get("pilot-not-selected") == 1
    # ep_pilot was recognized as pilot-selected, so it proceeded past pilot check and deferred
    assert stats.skipped == 1
    assert stats.defer_reasons.get("missing-timed-words") == 1


def _pilot_city() -> City:
    return City(
        slug="denton-tx-city-council",
        city_entity="denton-tx",
        provider="swagit",
        source={"list_url": "https://example.test/views/5", "body": "City Council"},
        podcast_title="Denton City Council",
        podcast_author="City of Denton",
        podcast_email="",
        podcast_description="d",
    )


def _pilot_speaker_config(**overrides) -> dict:
    config = {
        "enabled": True,
        "pilot_bodies": [
            {"city": "denton-tx", "body": "City Council", "capture_context": "council-chamber-v1"}
        ],
    }
    config.update(overrides)
    return config


def _put_words(ctx, tmp_path, key: str) -> None:
    ctx.storage.put_file(
        key,
        _write_temp(
            tmp_path, "words.json", b'{"word_segments": [{"start": 0.0, "end": 1.0, "word": "hi"}]}'
        ),
        "application/json",
    )


def _stub_diarize_io(monkeypatch, tmp_path) -> None:
    """Stub the two real-world touchpoints of the diarize pool: the audio download and the
    model prefetch. Leaves admission, the worker loop, and finalize running for real."""
    from contextlib import contextmanager

    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod

    @contextmanager
    def _fake_download_audio(url):
        yield tmp_path / "audio.m4a"

    monkeypatch.setattr(stages_mod, "_download_audio", _fake_download_audio)
    monkeypatch.setattr(diarize_mod, "prepare_models", lambda *_a, **_k: None)


def _diarize_episode(ctx, tmp_path, name: str, *, seconds: float):
    ep = _ep(name)
    ep.hosted_audio_url = f"https://cdn/{name}.m4a"
    ep.transcript_synced = True
    ep.transcript_words_key = f"words/{name}.json"
    ep.served_duration_seconds = seconds
    _put_words(ctx, tmp_path, ep.transcript_words_key)
    return ep


def test_diarize_admission_claims_longest_first_then_narrows_to_what_fits(tmp_path):
    """Best-fit-decreasing (review/31 §A.4): with runway, the longest meeting is claimed first so
    it is never starved by a queue of short ones; once the budget shrinks, only shorter ones are
    admitted and the rest are deferred rather than re-checked forever."""
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)  # unmeasured recipe -> seeded 0.2 ratio
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        # 1h of runway, no reserve, so the fits-check is purely estimate vs. remaining.
        diarize_start_deadline=time.monotonic() + 3600,
        diarize_start_reserve_seconds=0,
    )
    candidates = [
        _bare_candidate("short", 600.0),  # est 120s
        _bare_candidate("longest", 15000.0),  # est 3000s
        _bare_candidate("medium", 3000.0),  # est 600s
    ]
    admission = _DiarizeAdmission(candidates, ctx=ctx, runtime_log=log, recipe="r")

    # Plenty of runway: longest first, then descending.
    assert admission.claim().uid == "longest"
    assert admission.claim().uid == "medium"
    assert admission.claim().uid == "short"
    assert admission.claim() is None
    assert admission.deferred == []


def test_diarize_admission_skips_a_too_big_candidate_for_one_that_fits_free_memory(tmp_path):
    """Regression (2026-09-06, denton-tx production): pre-fix, `claim()` picked the longest
    time-fitting candidate blind to memory, so a worker claimed a huge recording that could not
    fit the memory currently free and blocked inside `reserve()` for it -- while a much shorter
    recording that *would* have fit sat unclaimed, because every worker was already either
    running or stuck on a claim of its own. `claim()` must skip a too-big candidate for a
    smaller one that fits right now, longest-first among only the ones that do, and commit that
    reservation itself so `_run_one` never reserves it twice."""
    from citypods.resources import MemoryReservation
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)
    budget = 10 * 1024**3  # 10GiB
    reservation = MemoryReservation(budget_bytes=budget, poll_seconds=0.01)
    # Mirrors one already-running big meeting occupying most of the budget, ~0.5GiB left free.
    assert reservation.try_reserve(int(9.5 * 1024**3), label="already-running")
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 3600,
        diarize_start_reserve_seconds=0,
        diarize_memory_reservation=reservation,
    )
    candidates = [
        # est 1440s of 3600s budget -- ample time-budget margin, so this is purely a memory test.
        _bare_candidate("big", 7200.0),  # ~1.6GiB predicted peak -- doesn't fit 0.5GiB free
        _bare_candidate("small", 300.0),  # ~404MiB predicted peak -- fits comfortably
    ]
    admission = _DiarizeAdmission(candidates, ctx=ctx, runtime_log=log, recipe="r")

    claimed = admission.claim()
    assert claimed.uid == "small"
    assert claimed.memory_reserved is True

    # "big" is the only thing left pending and still doesn't fit what's free -- the fallback
    # hands it out anyway (unreserved) so its worker blocks in `reserve()` for it, same as
    # before this fix, because there is genuinely no smaller work left to run instead.
    claimed_next = admission.claim()
    assert claimed_next.uid == "big"
    assert claimed_next.memory_reserved is False

    assert admission.claim() is None


def test_diarize_admission_falls_back_to_longest_time_fit_when_nothing_fits_memory(tmp_path):
    """When nothing pending fits the memory free right now, `claim()` still hands out the
    longest time-fitting candidate unreserved, exactly as before this fix -- blocking is the
    only option when there is no smaller work available, and one worker doing so is no worse
    than the pre-fix behavior."""
    from citypods.resources import MemoryReservation
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)
    budget = 1 * 1024**3  # 1GiB total
    reservation = MemoryReservation(budget_bytes=budget, poll_seconds=0.01)
    assert reservation.try_reserve(int(0.9 * 1024**3), label="already-running")  # ~100MiB free
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 3600,
        diarize_start_reserve_seconds=0,
        diarize_memory_reservation=reservation,
    )
    candidates = [
        _bare_candidate("longest", 15000.0),  # ~2.99GiB predicted peak -- doesn't fit
        _bare_candidate("medium", 3000.0),  # ~892MiB predicted peak -- doesn't fit either
    ]
    admission = _DiarizeAdmission(candidates, ctx=ctx, runtime_log=log, recipe="r")

    claimed = admission.claim()
    assert claimed.uid == "longest"
    assert claimed.memory_reserved is False


def test_diarize_admission_gives_a_memory_dominant_candidate_two_threads(tmp_path):
    """A candidate needing most of the memory budget by itself leaves the *other* configured
    workers with nothing they can concurrently fit -- their CPU capacity sits unused behind it.
    review/31 §A.4's adaptive-threads addendum: give such a candidate 2 threads instead of the
    pool's default 1, since that CPU would otherwise go to waste, not get competed for."""
    from citypods.resources import MemoryReservation
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)
    budget = 10 * 1024**3  # 10GiB
    reservation = MemoryReservation(budget_bytes=budget, poll_seconds=0.01)
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        # Plenty of runway: an 82800s (23h) candidate's seeded time estimate alone would exceed
        # a short deadline, and this test is purely about the memory-dominance decision, not
        # the (already-covered-elsewhere) time-budget check.
        diarize_start_deadline=time.monotonic() + 200_000,
        diarize_start_reserve_seconds=0,
        diarize_memory_reservation=reservation,
    )
    # A recording long enough that its own predicted peak (350MB + 650MB/hr) alone clears 65%
    # of the 10GiB budget (6.5GiB) -- estimate_diarize_rss_bytes(82800s) ~= 15258MB ~= 14.9GiB
    # is deliberately far past it, not right at the boundary, to keep this test robust to the
    # formula's own exact constants changing later.
    candidates = [_bare_candidate("dominant", 82800.0)]
    admission = _DiarizeAdmission(
        candidates, ctx=ctx, runtime_log=log, recipe="r", default_threads=1
    )

    claimed = admission.claim()

    assert claimed.uid == "dominant"
    assert claimed.threads == 2


def test_diarize_admission_does_not_bump_a_modest_candidate(tmp_path):
    """A candidate needing well under 65% of the budget is not memory-dominant -- nothing about
    it implies the rest of the pool will sit idle, so it keeps the pool's ordinary default."""
    from citypods.resources import MemoryReservation
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)
    budget = 10 * 1024**3  # 10GiB
    reservation = MemoryReservation(budget_bytes=budget, poll_seconds=0.01)
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 3600,
        diarize_start_reserve_seconds=0,
        diarize_memory_reservation=reservation,
    )
    candidates = [_bare_candidate("modest", 300.0)]  # ~404MiB predicted peak -- nowhere near 65%
    admission = _DiarizeAdmission(
        candidates, ctx=ctx, runtime_log=log, recipe="r", default_threads=1
    )

    claimed = admission.claim()

    assert claimed.uid == "modest"
    assert claimed.threads == 1


def test_diarize_admission_never_bumps_past_the_real_time_vcpu_ceiling(tmp_path):
    """The bump is granted only when *proven*, against the pool's own live committed-thread
    count, to keep the total at or under the real vCPU ceiling -- never assumed safe from a
    static worst case. Two memory-dominant candidates (each individually well over 65%) claimed
    back to back must not both be granted 2 threads if doing so would exceed a deliberately
    tiny ceiling -- the second still gets the pool's ordinary default instead."""
    from citypods.resources import MemoryReservation
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)
    budget = 10 * 1024**3
    reservation = MemoryReservation(budget_bytes=budget, poll_seconds=0.01)
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 200_000,
        diarize_start_reserve_seconds=0,
        diarize_memory_reservation=reservation,
    )
    candidates = [_bare_candidate("first", 82800.0), _bare_candidate("second", 82800.0)]
    # A ceiling of 2: the first dominant candidate already uses it up entirely.
    admission = _DiarizeAdmission(
        candidates,
        ctx=ctx,
        runtime_log=log,
        recipe="r",
        default_threads=1,
        max_total_threads=2,
    )

    first = admission.claim()
    assert first.threads == 2  # the ceiling (2) accommodates exactly one bump

    # Second candidate can't fit memory-wise yet anyway (first hasn't released), so it takes the
    # fallback (unreserved, blocking) path -- still must not be double-granted a bump that would
    # push the live total to 4 against a ceiling of 2.
    second = admission.claim()
    assert second.threads == 1


def test_diarize_admission_release_threads_frees_room_for_the_next_bump(tmp_path):
    """`release_threads` (called from `_run_one`'s `finally`, mirroring the memory reservation's
    own lifecycle) must actually free the committed-thread accounting, not just exist -- a
    second memory-dominant candidate claimed after the first releases should get bumped too."""
    from citypods.resources import MemoryReservation
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)
    budget = 10 * 1024**3
    reservation = MemoryReservation(budget_bytes=budget, poll_seconds=0.01)
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 200_000,
        diarize_start_reserve_seconds=0,
        diarize_memory_reservation=reservation,
    )
    admission = _DiarizeAdmission(
        [_bare_candidate("first", 82800.0)],
        ctx=ctx,
        runtime_log=log,
        recipe="r",
        default_threads=1,
        max_total_threads=2,
    )
    first = admission.claim()
    assert first.threads == 2
    reservation.release(_estimate_diarize_rss_bytes(first.recording_seconds))
    admission.release_threads(first.threads)

    admission2 = _DiarizeAdmission(
        [_bare_candidate("second", 82800.0)],
        ctx=ctx,
        runtime_log=log,
        recipe="r",
        default_threads=1,
        max_total_threads=2,
    )
    second = admission2.claim()
    assert second.threads == 2  # room again now that the first candidate's slot was released


def _estimate_diarize_rss_bytes(recording_seconds: float) -> int:
    from citypods.diarize import estimate_diarize_rss_bytes

    return estimate_diarize_rss_bytes(recording_seconds)


def test_diarize_admission_defers_the_tail_when_nothing_fits(tmp_path):
    from citypods.stages import _DiarizeAdmission

    log = DiarizeRuntimeLog(None)
    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_start_deadline=time.monotonic() + 60,  # only a minute of runway
        diarize_start_reserve_seconds=0,
    )
    candidates = [
        _bare_candidate("huge", 15000.0),  # est 3000s -- never fits
        _bare_candidate("big", 3000.0),  # est 600s -- never fits
        _bare_candidate("tiny", 120.0),  # est 24s -- fits
    ]
    admission = _DiarizeAdmission(candidates, ctx=ctx, runtime_log=log, recipe="r")

    # The only one that fits is admitted even though it is the shortest.
    assert admission.claim().uid == "tiny"
    assert admission.claim() is None
    assert {uid for (candidate, _), uid in ((d, d[0].uid) for d in admission.deferred)} == {
        "huge",
        "big",
    }
    assert {reason for _, reason in admission.deferred} == {"runtime-budget"}


def test_diarize_admission_stops_on_the_stop_signal(tmp_path):
    from citypods.stages import _DiarizeAdmission

    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        stop=lambda: True,
        diarize_start_deadline=time.monotonic() + 3600,
    )
    admission = _DiarizeAdmission(
        [_bare_candidate("a", 600.0)], ctx=ctx, runtime_log=DiarizeRuntimeLog(None), recipe="r"
    )
    assert admission.claim() is None
    assert [reason for _, reason in admission.deferred] == ["wall-clock-budget"]


def _bare_candidate(uid: str, seconds: float):
    from citypods.stages import _DiarizeCandidate

    return _DiarizeCandidate(
        ep=_ep(uid),
        uid=uid,
        spec="spec",
        key=f"k/{uid}",
        words_key=f"words/{uid}.json",
        recording_seconds=seconds,
    )


def test_diarize_pool_runs_every_candidate_across_concurrent_workers(tmp_path, monkeypatch):
    """Several workers claim from one admission queue and every artifact is published exactly
    once, with the shared turn-evidence map and stats surviving concurrent finalize."""
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.diarize import DiarizeArtifacts

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=4)
    episodes = [
        _diarize_episode(ctx, tmp_path, f"ep{index}", seconds=60.0 * (index + 1))
        for index in range(6)
    ]

    seen: list[str] = []
    seen_lock = threading.Lock()

    def _fake_job(audio_path, **_kwargs):
        with seen_lock:
            seen.append(str(audio_path))
        return DiarizeArtifacts(
            turns=[{"start": 0.0, "end": 1.0, "cluster": "0", "overlap": False}],
            clusters=[{"cluster": "0", "turn_count": 1}],
            engine="sherpa-onnx",
            model="test-model",
        )

    monkeypatch.setattr(diarize_mod, "run_diarize_job", _fake_job)
    # Real threads, real admission, real finalize -- only the subprocess boundary is collapsed.
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, episodes, ctx)

    assert stats.ran == 6
    assert len(seen) == 6
    assert all(ep.speakers_synced and ep.speakers_source == "native" for ep in episodes)
    assert all(ep.speakers_key for ep in episodes)
    assert all(ctx.speaker_store.meeting(ep.uid or ep.guid) for ep in episodes)


def test_diarize_submit_passes_the_episode_uid_as_log_label(tmp_path, monkeypatch):
    """`run_diarize_job`'s peak-RSS log line is only useful for diagnosing a specific candidate
    if it's actually labeled with that candidate's own uid (review/31 §A.4 addendum) -- this pins
    that `_run_one` threads it through the submit call rather than leaving the default empty
    label, which would make every job's peak-RSS line indistinguishable from every other's."""
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.diarize import DiarizeArtifacts

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ep = _diarize_episode(ctx, tmp_path, "ep-label-check", seconds=60.0)

    seen_labels: list[str] = []

    def _fake_job(audio_path, **kwargs):
        seen_labels.append(kwargs.get("log_label"))
        return DiarizeArtifacts(
            turns=[{"start": 0.0, "end": 1.0, "cluster": "0", "overlap": False}],
            clusters=[{"cluster": "0", "turn_count": 1}],
            engine="sherpa-onnx",
            model="test-model",
        )

    monkeypatch.setattr(diarize_mod, "run_diarize_job", _fake_job)
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 1
    assert seen_labels == [str(ep.uid or ep.guid)]


def test_diarize_pool_defers_when_the_memory_budget_cannot_admit(tmp_path, monkeypatch):
    """Memory is a second, independent admission constraint: a worker that cannot reserve its
    predicted peak RSS defers rather than running and risking an OOM kill (review/31 §A.4)."""
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.resources import MemoryReservation

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ep = _diarize_episode(ctx, tmp_path, "pilot", seconds=120.0)

    called: list[str] = []
    monkeypatch.setattr(
        diarize_mod, "run_diarize_job", lambda *a, **k: called.append("ran") or None
    )
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    # A budget this candidate fits, already fully occupied: reserve() waits for headroom that
    # never arrives, and the stop signal releases it. The item must defer, never run unreserved.
    #
    # An oversized estimate against an *empty* reservation would still be admitted -- `_clamp`
    # caps a single huge estimate down to the whole budget so it can still run alone rather than
    # deadlocking forever (MemoryReservation's own contract). So the budget alone doesn't force a
    # wait; something else has to already occupy it. Pre-reserve the whole thing so the fit-check
    # genuinely fails, then let `stop` abort the wait for it.
    reservation = MemoryReservation(budget_bytes=1024**3, poll_seconds=0.01)
    assert reservation.try_reserve(1024**3, label="pre-occupied")
    ctx.diarize_memory_reservation = reservation
    stop_calls = {"n": 0}

    def _stop_once_waiting() -> bool:
        stop_calls["n"] += 1
        return stop_calls["n"] > 1  # let admission claim the item, then abort the reservation

    ctx.stop = _stop_once_waiting
    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert called == []
    assert not ep.speakers_synced
    assert stats.ran == 0
    assert stats.defer_reasons.get("memory-reservation") == 1


def test_diarize_candidates_do_not_retain_timed_words_for_the_whole_backlog(tmp_path, monkeypatch):
    """Collecting candidates up front makes every one live at once, so the sidecar bytes must be
    validated and dropped, not carried. A backlog is thousands of episodes deep; retaining each
    one's timed words would turn a bounded per-item read into a whole-backlog memory spike."""
    import citypods.stages as stages_mod

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    episodes = [_diarize_episode(ctx, tmp_path, f"ep{index}", seconds=60.0) for index in range(3)]

    stage = NativeDiarizeStage()
    candidates = stage._collect_candidates(
        city,
        episodes,
        ctx,
        StageStats(stage.name),
        config=ctx.speaker_config,
        model="m",
        embedding_model="e",
        canonical_city_slug="denton-tx",
    )

    assert len(candidates) == 3
    assert not any(isinstance(value, bytes) for value in vars(candidates[0]).values())
    assert candidates[0].words_key == "words/ep0.json"
    assert stages_mod._DiarizeCandidate.__doc__  # documents why, so it is not "simplified" back


def test_diarize_collect_candidates_defers_an_unavailable_timed_words_object(tmp_path, monkeypatch):
    """One transient sidecar failure must not abort the entire pilot backlog."""
    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    unavailable = _diarize_episode(ctx, tmp_path, "unavailable", seconds=60.0)
    available = _diarize_episode(ctx, tmp_path, "available", seconds=60.0)
    real_get_file = ctx.storage.get_file

    def _get_file(key, local_path):
        if key == unavailable.transcript_words_key:
            raise StorageReadUnavailable(key, TimeoutError("connection reset"))
        return real_get_file(key, local_path)

    monkeypatch.setattr(ctx.storage, "get_file", _get_file)
    stats = StageStats(NativeDiarizeStage.name)
    candidates = NativeDiarizeStage()._collect_candidates(
        city,
        [unavailable, available],
        ctx,
        stats,
        config=ctx.speaker_config,
        model="m",
        embedding_model="e",
        canonical_city_slug="denton-tx",
    )

    assert [candidate.uid for candidate in candidates] == [available.uid]
    assert stats.defer_reasons == {"timed-words-unavailable": 1}
    assert stats.errors == []


def test_diarize_worker_defers_an_unavailable_timed_words_object(tmp_path, monkeypatch):
    """A later storage blip remains a deferral, never a persisted diarize error."""
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ep = _diarize_episode(ctx, tmp_path, "unavailable-at-admission", seconds=60.0)
    real_get_file = ctx.storage.get_file
    reads = 0

    def _get_file(key, local_path):
        nonlocal reads
        reads += 1
        if reads == 2:
            raise StorageReadUnavailable(key, TimeoutError("connection reset"))
        return real_get_file(key, local_path)

    monkeypatch.setattr(ctx.storage, "get_file", _get_file)
    monkeypatch.setattr(diarize_mod, "prepare_models", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda _workers: stages_mod._InlineExecutor()
    )

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert reads == 2
    assert stats.defer_reasons == {"timed-words-unavailable": 1}
    assert stats.errors == []
    assert ep.speakers_error is None


def test_diarize_collect_candidates_reclaims_a_stale_provider_sourced_episode(tmp_path):
    """ProviderTranscriptDiarizeStage is retired (review/31 §A.5): a citywide survey found its
    colon-prefix assumption never matched a single real caption provider, so every
    `speakers_source == "provider"` artifact still on record is unvalidated guesswork, not a
    real diarization. An episode carrying one must not be treated as permanently done -- it has
    to fall through to genuine native diarization, the same as an episode never touched."""
    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ep = _diarize_episode(ctx, tmp_path, "stale-provider", seconds=60.0)
    ep.speakers_key = "transcripts/src/stale-provider-diarize-abc123.speakers.json"
    ep.speakers_url = "https://cdn/transcripts/src/stale-provider-diarize-abc123.speakers.json"
    ep.speakers_spec_hash = "abc123"
    ep.speakers_format = "json"
    ep.speakers_synced = True
    ep.speakers_confidence = 0.5
    ep.speakers_pipeline_version = "1"
    ep.speakers_source = "provider"

    stage = NativeDiarizeStage()
    stats = StageStats(stage.name)
    candidates = stage._collect_candidates(
        city,
        [ep],
        ctx,
        stats,
        config=ctx.speaker_config,
        model="m",
        embedding_model="e",
        canonical_city_slug="denton-tx",
    )

    # Not silently counted as already-done ...
    assert stats.reused == 0
    # ... every stale provider field is cleared ...
    assert ep.speakers_key is None
    assert ep.speakers_url is None
    assert ep.speakers_spec_hash is None
    assert ep.speakers_format is None
    assert ep.speakers_synced is False
    assert ep.speakers_confidence is None
    assert ep.speakers_pipeline_version is None
    assert ep.speakers_source is None
    # ... and it proceeds into the real native-diarize candidate pool.
    assert len(candidates) == 1
    assert candidates[0].uid == str(ep.uid or ep.guid)


def test_diarize_collect_candidates_clears_stale_provider_fields_even_outside_the_pilot(tmp_path):
    """The clearing above must not depend on `pilot_selected` passing. A non-pilot body's
    episode hits that gate's own `continue` -- if clearing sat after the gate (as it originally
    shipped), it would never run for any body outside the R7 pilot, leaving a retired,
    unvalidated artifact exposed indefinitely for every one of them (native diarization is never
    going to touch a non-pilot body either, so nothing else would ever clear it)."""
    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ep = _diarize_episode(ctx, tmp_path, "stale-provider-non-pilot", seconds=60.0)
    ep.body = "Board of Ethics"  # not in _pilot_speaker_config's pilot_bodies
    ep.speakers_key = "transcripts/src/stale-provider-non-pilot-diarize-abc123.speakers.json"
    ep.speakers_synced = True
    ep.speakers_source = "provider"

    stage = NativeDiarizeStage()
    stats = StageStats(stage.name)
    candidates = stage._collect_candidates(
        city,
        [ep],
        ctx,
        stats,
        config=ctx.speaker_config,
        model="m",
        embedding_model="e",
        canonical_city_slug="denton-tx",
    )

    # Cleared regardless of pilot selection ...
    assert ep.speakers_key is None
    assert ep.speakers_synced is False
    assert ep.speakers_source is None
    # ... but a non-pilot body still correctly does not become a diarize candidate.
    assert candidates == []
    assert stats.quality_counts.get("pilot-not-selected") == 1


def test_diarize_backstop_defers_the_item_and_stops_admitting(tmp_path, monkeypatch):
    """An item still running at the backstop is abandoned and admission closes, so one estimate
    miss cannot hold the whole job past its runner timeout (review/31 §A.4)."""
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ctx.diarize_backstop_deadline = time.monotonic()  # already expired -> minimum 60s timeout
    episodes = [
        _diarize_episode(ctx, tmp_path, "first", seconds=600.0),
        _diarize_episode(ctx, tmp_path, "second", seconds=60.0),
    ]

    class _NeverFinishes:
        def submit(self, fn, /, *args, **kwargs):
            future: Future = Future()
            return future  # never resolved -> result(timeout=...) raises

        def shutdown(self, wait=True, *, cancel_futures=False):
            return None

    monkeypatch.setattr(stages_mod, "_diarize_executor", lambda workers: _NeverFinishes())
    monkeypatch.setattr(stages_mod, "_diarize_job_timeout_seconds", lambda ctx: 0.05)
    monkeypatch.setattr(diarize_mod, "run_diarize_job", lambda *a, **k: None)
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, episodes, ctx)

    assert stats.ran == 0
    # The timed-out item is deferred under its own reason, and the *other* candidate is deferred
    # too rather than being started after the backstop already fired.
    assert stats.defer_reasons.get("diarize-backstop") == 1
    assert stats.defer_reasons.get("backstop") == 1
    assert all(not ep.speakers_synced for ep in episodes)


def test_native_diarize_reports_error_not_success_when_run_diarize_job_raises(
    tmp_path, monkeypatch
):
    """`run_diarize_job` raising -- e.g. `citypods.diarize.diarize()`'s own onnxruntime
    error-level-log detection (review/31 §A.1b) -- must route through the same per-item
    exception handling as any other diarize failure: `speakers_error`, never a silently-accepted
    `speakers_synced`."""
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ep = _diarize_episode(ctx, tmp_path, "pilot", seconds=120.0)

    def _fake_job(audio_path, **_kwargs):
        raise RuntimeError(
            "onnxruntime reported 1 error-level diagnostic(s) during diarize() for "
            "'audio.m4a': [E:onnxruntime:, sequential_executor.cc:620 ExecuteKernel] ..."
        )

    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    monkeypatch.setattr(diarize_mod, "run_diarize_job", _fake_job)
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 0
    assert ep.speakers_synced is not True
    assert ep.speakers_error is not None
    assert "onnxruntime reported" in ep.speakers_error


def test_native_diarize_process_tracks_progress_and_logs_lifecycle(tmp_path, monkeypatch, capsys):
    """A running diarize attempt registers with PROGRESS (so the heartbeat's "active work"
    snapshot shows it busy instead of "no tracked work active") and is bracketed by start/done
    log lines carrying uid/body/timing -- the visibility gap that made run 51 (denton-tx,
    2026-09-05) look stalled from its logs when it was actually just slow (see GH#1274 follow-up).
    """
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.diarize import DiarizeArtifacts
    from citypods.progress import PROGRESS

    city = _pilot_city()
    ctx = _ctx(tmp_path)
    ctx.speaker_config = _pilot_speaker_config(workers=1)

    ep = _ep("pilot")
    ep.hosted_audio_url = "https://cdn/audio.m4a"
    ep.transcript_synced = True
    ep.transcript_words_key = "words/pilot.json"
    ep.served_duration_seconds = 120.0
    _put_words(ctx, tmp_path, ep.transcript_words_key)

    progress_during_call: list = []

    def _fake_job(audio_path, **_kwargs):
        # Snapshot PROGRESS from *inside* the call, the way the heartbeat thread would.
        progress_during_call.extend(PROGRESS.snapshot())
        return DiarizeArtifacts(turns=[], clusters=[], engine="sherpa-onnx", model="test-model")

    # In-process so the monkeypatched job is observed; production always uses a
    # real pool, so the backstop timeout can actually fire (see _diarize_executor).
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    monkeypatch.setattr(diarize_mod, "run_diarize_job", _fake_job)
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 1
    assert progress_during_call, "diarize call must register with PROGRESS while it runs"
    entry = progress_during_call[0]
    assert entry.phase == "diarize"
    assert entry.uid == str(ep.uid or ep.guid)
    assert entry.source == "denton-tx"  # canonical entity, not the driving feed's own slug
    # Cleared again once the call returns -- a later heartbeat tick sees an idle registry.
    assert PROGRESS.snapshot() == []

    out = capsys.readouterr().out
    assert f"diarize start uid={ep.uid} body='City Council'" in out
    # No measured samples for this recipe yet, so the estimate is the seeded default ratio
    # (bounded), not the old unbounded "unknown" -- see DIARIZE_DEFAULT_RUNTIME_RATIO.
    assert "recording_s=120.0 estimate_s=24.0 (seeded)" in out
    assert f"diarize done uid={ep.uid} body='City Council'" in out
    assert "recording_s=120.0 ratio=" in out


def _ctx(tmp_path, *, dry_run=False, storage=True, stop=None, chapters_per_source=10_000):
    return StageContext(
        storage=LocalStorage(root=tmp_path / "a", url_prefix="https://cdn") if storage else None,
        ffmpeg=FakeFfmpeg(),
        max_kbps=96,
        dry_run=dry_run,
        stop=stop,
        chapters_per_source=chapters_per_source,
        speaker_store=SpeakerStore(
            LocalStorage(root=tmp_path / "speaker-private", url_prefix="private://speakers")
        ),
    )


def _stop_after(n):
    """A stop predicate that returns False for the first ``n`` calls, then True."""
    calls = {"n": 0}

    def stop():
        calls["n"] += 1
        return calls["n"] > n

    return stop


def test_default_stage_order_audio_affecting_before_audio():
    names = [s.name for s in default_stages()]
    # chapters change audio_spec_hash, so they must run before audio; links is feed-only after.
    assert names.index("chapters") < names.index("audio") < names.index("links")


def test_audio_stage_stops_when_signalled(tmp_path):
    eps = [_ep("g1"), _ep("g2"), _ep("g3")]
    ctx = _ctx(tmp_path, stop=_stop_after(2))  # encode two, then the run is superseded/over-window
    stats = AudioStage().process(FakeProvider(), _city(), eps, ctx)
    assert stats.ran == 2 and stats.skipped == 1
    assert sum(e.hosted_audio_url is not None for e in eps) == 2


def test_hosted_episode_with_a_stored_failure_is_retried_and_cleared(tmp_path):
    city = _city()
    episode = _ep("one")
    ctx = _ctx(tmp_path)
    run_stages(FakeProvider(), city, [episode], [AudioStage()], ctx)
    assert episode.hosted_audio_url and episode.stage_completion["audio"]
    episode.materialize_error = "memory"
    episode.materialize_attempts = 1
    episode.materialize_last_attempt = "2026-06-12T00:00:00+00:00"

    later = _ctx(tmp_path)  # a later run: no in-run artifact cache to adopt from
    run_stages(FakeProvider(), city, [episode], [AudioStage()], later)

    assert len(later.ffmpeg.calls) == 1
    assert episode.materialize_error is None and episode.materialize_attempts == 0


def test_audio_stage_noop_in_dry_run(tmp_path):
    eps = [_ep("g1")]
    stats = AudioStage().process(FakeProvider(), _city(), eps, _ctx(tmp_path, dry_run=True))
    assert stats.ran == 0 and eps[0].hosted_audio_url is None


def test_audio_stage_noop_without_storage(tmp_path):
    eps = [_ep("g1")]
    stats = AudioStage().process(FakeProvider(), _city(), eps, _ctx(tmp_path, storage=False))
    assert stats.ran == 0 and eps[0].hosted_audio_url is None


def test_agenda_stage_retains_last_accepted_artifact_on_new_document_rejection(
    tmp_path, monkeypatch
):
    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    ep = _ep("g1")
    ep.reference_chapter_overlays = {"ch": "Item 1 · Old agenda"}
    ep.links = {
        "agenda": "https://example.test/new-shell.pdf",
        "agenda_text_artifact": "https://cdn/old-agenda.txt",
        "agenda_text_artifact_key": "documents/x/uid-g1/agenda-old",
        "agenda_backup_artifact": "https://cdn/old-backup.txt",
        "agenda_backup_artifact_key": "documents/x/uid-g1/backup-old",
    }
    ep.agenda_text_url = "https://example.test/old-agenda.pdf"
    ep.agenda_backup_url = "https://cdn/old-backup.txt"
    ep.agenda_text_quality = {
        "status": "accepted",
        "eligibility": "agenda",
        "pipeline_version": "3",
        "source_url": ep.agenda_text_url,
        "document_hash": "old-hash",
    }

    monkeypatch.setattr(http, "fetch_document_bytes", lambda *args, **kwargs: (b"shell", "pdf"))
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    monkeypatch.setattr(
        agenda_text,
        "assess_agenda_document",
        lambda *args, **kwargs: (
            AgendaTextAssessment(
                "",
                kwargs["source_url"],
                "pdf",
                "none",
                "rejected",
                "unknown",
                "ambiguous-native-and-ocr",
            ),
            [],
        ),
    )

    stats = AgendaTextStage().process(None, _city(), [ep], _ctx(tmp_path))

    assert stats.defer_reasons["agenda-quality-ambiguous-native-and-ocr"] == 1
    assert ep.agenda_text_url == "https://example.test/old-agenda.pdf"
    assert ep.agenda_backup_url == "https://cdn/old-backup.txt"
    assert ep.links["agenda_text_artifact_key"].endswith("agenda-old")
    assert ep.agenda_text_quality["status"] == "accepted"
    assert ep.reference_chapter_overlays == {"ch": "Item 1 · Old agenda"}
    assert ep.agenda_text_quality["last_assessment"]["status"] == "rejected"

    # Backoff-skipped runs do not count, but a later actual assessment of the same replacement
    # document must continue the nested diagnostic history rather than restarting at one.
    ep.agenda_text_last_attempt = "2020-01-01T00:00:00+00:00"
    second = AgendaTextStage().process(None, _city(), [ep], _ctx(tmp_path))
    assert second.defer_reasons["agenda-quality-ambiguous-native-and-ocr"] == 1
    assert ep.agenda_text_quality.get("last_assessment"), ep.agenda_text_quality
    assert ep.agenda_text_quality["last_assessment"]["assessment_attempts"] == 2


def test_agenda_stage_skips_reassessment_of_an_unchanged_terminal_document(tmp_path, monkeypatch):
    """#2779: identical bytes under the same quality pipeline cannot be re-decided, so skip OCR."""
    import hashlib

    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    document = b"%PDF-1.7 scan with a sparse text layer"
    url = "https://example.test/agenda.pdf"
    ep = _ep("g1")
    ep.links = {"agenda": url}
    ep.agenda_text_quality = {
        "status": "rejected",
        "reason": "ambiguous-native-and-ocr",
        "assessment_attempts": 3,
        "pipeline_version": agenda_text.AGENDA_TEXT_QUALITY_VERSION,
        "document_hash": hashlib.sha256(document).hexdigest(),
        "source_url": url,
        "terminal": True,
    }

    monkeypatch.setattr(http, "fetch_document_bytes", lambda *args, **kwargs: (document, "pdf"))
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, candidate: candidate)

    def _boom(*args, **kwargs):
        raise AssertionError("an unchanged terminal document must not be re-assessed")

    monkeypatch.setattr(agenda_text, "assess_agenda_document", _boom)

    stats = AgendaTextStage().process(None, _city(), [ep], _ctx(tmp_path))

    assert stats.defer_reasons["agenda-quality-ambiguous-native-and-ocr"] == 1
    # The stored verdict (and its attempt count) is left exactly as it was: nothing changed.
    assert ep.agenda_text_quality["assessment_attempts"] == 3
    assert ep.agenda_text_last_attempt is None


def test_agenda_stage_does_not_reuse_accepted_text_without_artifact_key(tmp_path, monkeypatch):
    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    ep = _ep("g1")
    ep.links = {"agenda": "https://example.test/agenda.pdf"}
    ep.agenda_text_url = ep.links["agenda"]
    ep.agenda_backup_url = "https://cdn/old-backup.json"
    ep.agenda_text_quality = {
        "status": "accepted",
        "eligibility": "agenda",
        "pipeline_version": agenda_text.AGENDA_TEXT_QUALITY_VERSION,
        "source_url": ep.agenda_text_url,
    }
    fetched = []

    def fetch_document(*args, **kwargs):
        fetched.append(1)
        return b"agenda", "txt"

    monkeypatch.setattr(http, "fetch_document_bytes", fetch_document)
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    monkeypatch.setattr(
        agenda_text,
        "assess_agenda_document",
        lambda *args, **kwargs: (
            AgendaTextAssessment(
                "Agenda item 1\nAgenda item 2",
                kwargs["source_url"],
                "txt",
                "native",
                "accepted",
                "agenda",
                "complete",
            ),
            [],
        ),
    )
    monkeypatch.setattr(
        stages,
        "_store_document",
        lambda ctx, source, uid, kind, content, content_type="text/plain": (
            f"https://cdn/{kind}.json"
        ),
    )

    stats = AgendaTextStage().process(None, _city(), [ep], _ctx(tmp_path))

    assert fetched == [1]
    assert stats.ran == 1
    assert ep.links["agenda_text_artifact_key"].startswith("documents/")


def test_agenda_stage_reextracts_old_cap_once_then_reuses(tmp_path, monkeypatch):
    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    ep = _ep("g1")
    ep.links = {
        "agenda": "https://example.test/agenda.pdf",
        "agenda_text_artifact_key": "documents/x/g1/agenda-old",
    }
    ep.agenda_text_url = ep.links["agenda"]
    ep.agenda_backup_url = "https://cdn/old-backup.json"
    ep.agenda_text_quality = {
        "status": "accepted",
        "eligibility": "agenda",
        "pipeline_version": agenda_text.AGENDA_TEXT_QUALITY_VERSION,
        "source_url": ep.agenda_text_url,
        "native_chars": 50_000,
        "truncated": True,
    }
    fetched = []

    def fetch_document(*args, **kwargs):
        fetched.append(1)
        return b"agenda", "txt"

    monkeypatch.setattr(http, "fetch_document_bytes", fetch_document)
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    monkeypatch.setattr(
        agenda_text,
        "assess_agenda_document",
        lambda *args, **kwargs: (
            AgendaTextAssessment(
                "Agenda item 1\nAgenda item 2",
                kwargs["source_url"],
                "txt",
                "native",
                "accepted",
                "agenda",
                "complete",
                native_chars=50_000,
                truncated=True,
            ),
            [],
        ),
    )
    monkeypatch.setattr(
        stages,
        "_store_document",
        lambda ctx, source, uid, kind, content, content_type="text/plain": (
            f"https://cdn/{kind}.json"
        ),
    )

    stats1 = AgendaTextStage().process(None, _city(), [ep], _ctx(tmp_path))
    assert fetched == [1]
    assert stats1.ran == 1
    assert ep.agenda_text_quality["max_chars"] == agenda_text.AGENDA_TEXT_MAX_CHARS

    # Next run with max_chars == AGENDA_TEXT_MAX_CHARS reuses even when truncated=True.
    stats2 = AgendaTextStage().process(None, _city(), [ep], _ctx(tmp_path))
    assert fetched == [1]
    assert stats2.reused == 1


def test_audio_stage_skips_withheld_availability(tmp_path):
    # H16 PR3: a confirmed-empty/withheld episode must not be encoded/hosted, while a playable
    # sibling in the same set is processed normally and its record block is left untouched.
    from citypods.availability import CONFIRMED_EMPTY, MediaAvailability

    good, withheld = _ep("good"), _ep("empty")
    withheld.media_availability = MediaAvailability(state=CONFIRMED_EMPTY)
    stats = AudioStage().process(FakeProvider(), _city(), [good, withheld], _ctx(tmp_path))
    assert stats.ran == 1
    assert good.hosted_audio_url is not None
    assert withheld.hosted_audio_url is None  # never hosted a bad enclosure


def test_cached_tags_census_initializes_inputs_before_completion_skip(tmp_path):
    from types import SimpleNamespace

    from citypods.stages import TagsStage
    from citypods.tags import TAG_ADMISSION_POLICY, load_taxonomy, tag_input_fingerprint

    ctx = _ctx(tmp_path)
    ctx.tag_backend = SimpleNamespace(name="litellm", config=SimpleNamespace(model="model"))
    episode = _ep("cached")
    episode.chapters = [{"start": 0, "title": "Budget"}]
    episode.tags_llm_recipe_hash = "resolved-recipe"
    episode.tags_input_fingerprint = tag_input_fingerprint(
        episode,
        load_taxonomy(ctx.taxonomy_path),
        llm_enabled=True,
        llm_route="litellm:model",
        admission_policy=TAG_ADMISSION_POLICY,
    )
    stage = TagsStage()
    city = _city()
    _mark_stage_complete(stage, [episode], city, StageStats(stage.name))
    assert ctx.tag_taxonomy_cache == {}
    stats = run_stages(None, city, [episode], [stage], ctx, quiet=True)
    ctx.llm_work.finish()
    assert stats[0].reused == 1
    row = ctx.llm_work.snapshot()["purposes"]["topic-tags:tagger"]
    assert row["coverage"] == "complete"
    assert row["states"] == {"reused": 1}


def test_episode_tagged_under_a_retired_primary_is_reused_by_census_and_clean_to_the_stage(
    tmp_path,
):
    """GH#2686: ~10,800 episodes tagged under the previous primary read as census `ready` while the
    completion marker called them clean, so nothing visited them and the backlog never moved. The
    census must now agree with the stage."""
    from types import SimpleNamespace

    from citypods.stages import TagsStage
    from citypods.tags import TAG_ADMISSION_POLICY, load_taxonomy, tag_input_fingerprint

    ctx = _ctx(tmp_path)
    ctx.tag_backend = SimpleNamespace(
        name="litellm",
        config=SimpleNamespace(model="new/primary", additional_models=("old/primary",)),
    )
    episode = _ep("retired-primary")
    episode.chapters = [{"start": 0, "title": "Budget"}]
    episode.source_chapters = [dict(chapter) for chapter in episode.chapters]
    episode.tags_llm_recipe_hash = "resolved-recipe"
    episode.tags_input_fingerprint = tag_input_fingerprint(
        episode,
        load_taxonomy(ctx.taxonomy_path),
        llm_enabled=True,
        llm_route="litellm:old/primary",
        admission_policy=TAG_ADMISSION_POLICY,
    )
    stage = TagsStage()
    city = _city()
    _mark_stage_complete(stage, [episode], city, StageStats(stage.name))

    stats = run_stages(None, city, [episode], [stage], ctx, quiet=True)
    ctx.llm_work.finish()

    assert stats[0].reused == 1
    row = ctx.llm_work.snapshot()["purposes"]["topic-tags:tagger"]
    assert row["states"] == {"reused": 1}
    assert not stage_is_dirty(stage, episode, city, tag_llm_enabled=True)


def test_run_stages_returns_stats_per_stage(tmp_path):
    eps = [_ep("g1")]
    stats = run_stages(FakeProvider(), _city(), eps, default_stages(), _ctx(tmp_path))
    expected = [
        "chapters",
        "timeline",
        "remap",
        "audio",
        "transcript",
        "links",
        "agenda_text",
        "minutes_text",
        "tags",
    ]
    assert [s.name for s in stats] == expected
    # chapters is a no-op (FakeProvider has no fetch_chapters); audio hosts; links defaults.
    audio = next(s for s in stats if s.name == "audio")
    assert audio.ran == 1
    assert "audio" in audio.note()
    assert eps[0].links.get("canonical_video")


def test_completion_cache_skips_unchanged_episode_and_invalidates_on_input_change(tmp_path):
    calls = []

    class MarkerStage:
        name = "marker"
        version = "1"

        def process(self, provider, city, episodes, ctx):
            calls.append([ep.uid for ep in episodes])
            return StageStats(self.name, ran=len(episodes))

    episode = _ep("g1")
    stage = MarkerStage()
    run_stages(FakeProvider(), _city(), [episode], [stage], _ctx(tmp_path))
    run_stages(FakeProvider(), _city(), [episode], [stage], _ctx(tmp_path))
    assert calls == [["uid-g1"]]

    episode.video_url = "https://src/new.m3u8"
    run_stages(FakeProvider(), _city(), [episode], [stage], _ctx(tmp_path))
    assert calls == [["uid-g1"], ["uid-g1"]]


def test_completion_cache_handles_empty_results_new_episode_and_version_bumps(tmp_path):
    calls = []

    class EmptyStage:
        name = "chapters"
        version = "1"

        def process(self, provider, city, episodes, ctx):
            calls.append([ep.uid for ep in episodes])
            return StageStats(self.name, reused=len(episodes))

    stage = EmptyStage()
    first = _ep("g1")
    run_stages(FakeProvider(), _city(), [first], [stage], _ctx(tmp_path))
    assert first.stage_completion["chapters"]["state"] == "complete-empty"

    second = _ep("g2")
    run_stages(FakeProvider(), _city(), [first, second], [stage], _ctx(tmp_path))
    assert calls == [["uid-g1"], ["uid-g2"]]

    stage.version = "2"
    run_stages(FakeProvider(), _city(), [first, second], [stage], _ctx(tmp_path))
    assert calls[-1] == ["uid-g1", "uid-g2"]


def test_deferred_dirty_episode_does_not_poison_completed_sibling(tmp_path):
    calls = []

    class PartialStage:
        name = "marker"
        version = "1"
        should_skip = False

        def process(self, provider, city, episodes, ctx):
            calls.append([ep.uid for ep in episodes])
            return StageStats(
                self.name,
                skipped=len(episodes) if self.should_skip else 0,
                ran=0 if self.should_skip else len(episodes),
            )

    first, second = _ep("g1"), _ep("g2")
    stage = PartialStage()
    run_stages(FakeProvider(), _city(), [first, second], [stage], _ctx(tmp_path))
    second.video_url = "https://src/changed.m3u8"
    stage.should_skip = True
    run_stages(FakeProvider(), _city(), [first, second], [stage], _ctx(tmp_path))
    assert calls[-1] == ["uid-g2"]
    assert first.stage_completion["marker"]["state"] == "complete"


def test_legacy_artifact_inference_skips_stage_without_marker(tmp_path):
    calls = []

    class LegacyAudioStage:
        name = "audio"
        version = "1"

        def process(self, provider, city, episodes, ctx):
            calls.append(episodes)
            return StageStats(self.name, ran=len(episodes))

    episode = _ep("g1")
    episode.hosted_audio_url = "https://cdn/g1.m4a"
    run_stages(FakeProvider(), _city(), [episode], [LegacyAudioStage()], _ctx(tmp_path))
    assert calls == []


def test_run_stages_halts_after_provider_throttle(tmp_path):
    calls: list[str] = []

    class _ThrottleStage:
        name = "timeline"
        version = "1"

        def process(self, provider, city, episodes, ctx):
            calls.append(self.name)
            return StageStats(self.name, rate_limited=1, errors=["HTTP 403"])

    class _MustNotRun:
        name = "audio"
        version = "1"

        def process(self, provider, city, episodes, ctx):
            calls.append(self.name)
            return StageStats(self.name)

    stats = run_stages(
        FakeProvider(), _city(), [_ep("g1")], [_ThrottleStage(), _MustNotRun()], _ctx(tmp_path)
    )

    assert calls == ["timeline"]
    assert [s.name for s in stats] == ["timeline"]


def test_transcribe_lane_skips_the_audio_chain(tmp_path):
    # H6b lane isolation (review/12 §H6): the ASR lane must NOT run AudioStage, or it would write an
    # audio block from its start-of-run snapshot and (via the whole-record push) clobber the audio a
    # concurrent audio run just hosted. It runs only its own work-class stage.
    import dataclasses

    eps = [_ep("g1")]
    ctx = dataclasses.replace(_ctx(tmp_path), lane="transcribe")
    stats = run_stages(FakeProvider(), _city(), eps, default_stages(), ctx)
    assert [s.name for s in stats] == ["transcript"]
    assert eps[0].hosted_audio_url is None  # audio was not (re-)materialized in the ASR lane


def test_audio_lane_skips_transcript(tmp_path):
    import dataclasses

    eps = [_ep("g1")]
    ctx = dataclasses.replace(_ctx(tmp_path), lane="audio")
    stats = run_stages(FakeProvider(), _city(), eps, default_stages(), ctx)
    names = [s.name for s in stats]
    assert "audio" in names and "chapters" in names  # the audio work-class chain runs
    assert "transcript" not in names  # but not transcription


def test_default_lane_none_runs_every_stage(tmp_path):
    # A full enrich / manual single-source run (lane=None) owns everything → no stage is skipped.
    eps = [_ep("g1")]
    stats = run_stages(FakeProvider(), _city(), eps, default_stages(), _ctx(tmp_path))
    assert [s.name for s in stats] == [
        "chapters",
        "timeline",
        "remap",
        "audio",
        "transcript",
        "links",
        "agenda_text",
        "minutes_text",
        "tags",
    ]


def test_production_stage_composition_extracts_minutes_before_tags():
    assert [stage.name for stage in render_stages()] == ["links"]
    names = [stage.name for stage in enrich_stages()]
    assert names.index("links") < names.index("agenda_text") < names.index("minutes_text")
    assert names.index("minutes_text") < names.index("tags")


def test_links_stage_defaults_canonical_video_and_is_idempotent(tmp_path):
    eps = [_ep("g1")]
    s1 = LinksStage().process(FakeProvider(), _city(), eps, _ctx(tmp_path))
    assert s1.ran == 1 and s1.reused == 0
    assert eps[0].links == {"canonical_video": "https://src/x.m3u8"}
    # Re-running with the link already present is a no-op (reused, not re-written).
    s2 = LinksStage().process(FakeProvider(), _city(), eps, _ctx(tmp_path))
    assert s2.ran == 0 and s2.reused == 1


def test_links_stage_merges_provider_supplied_links(tmp_path):
    class P(FakeProvider):
        def episode_links(self, ep, source):
            return {"agenda": "https://docs/agenda.pdf", "minutes": ""}

    eps = [_ep("g1")]
    eps[0].links = {"canonical_video": "https://watch/page"}
    LinksStage().process(P(), _city(), eps, _ctx(tmp_path))
    # provider agenda merged, empty minutes dropped, existing canonical_video preserved
    assert eps[0].links == {
        "canonical_video": "https://watch/page",
        "agenda": "https://docs/agenda.pdf",
    }


def test_links_stage_adds_meetings_url_on_every_episode(tmp_path):
    city = _city()
    city.meetings_url = "https://x.tx.gov/agendas"
    eps = [_ep("g1"), _ep("g2")]
    LinksStage().process(FakeProvider(), city, eps, _ctx(tmp_path))
    assert all(e.links.get("meetings") == "https://x.tx.gov/agendas" for e in eps)


def test_links_stage_meetings_falls_back_to_city_website(tmp_path):
    city = _city()
    city.city_website = "https://x.tx.gov"
    eps = [_ep("g1")]
    LinksStage().process(FakeProvider(), city, eps, _ctx(tmp_path))
    assert eps[0].links.get("meetings") == "https://x.tx.gov"


def test_links_stage_no_meetings_link_when_neither_configured(tmp_path):
    eps = [_ep("g1")]
    LinksStage().process(FakeProvider(), _city(), eps, _ctx(tmp_path))
    assert "meetings" not in eps[0].links


class ChapterProvider(FakeProvider):
    def __init__(self, chapters, transcript=None):
        self._chapters = chapters
        self._transcript = transcript
        self.calls = 0

    def fetch_chapters(self, episode, source):
        self.calls += 1
        return self._chapters, self._transcript


def test_chapters_stage_sets_chapters_and_transcript_link(tmp_path):
    from citypods.stages import ChaptersStage

    eps = [_ep("g1")]
    p = ChapterProvider([{"start": 5, "end": 60, "title": "Item"}], transcript="https://t/x")
    stats = ChaptersStage().process(p, _city(), eps, _ctx(tmp_path))
    assert stats.ran == 1 and eps[0].chapters[0]["title"] == "Item"
    assert eps[0].source_chapters == [{"start": 5, "end": 60, "title": "Item"}]
    assert eps[0].links["transcript"] == "https://t/x"
    # idempotent: episode already has chapters -> reused, no second fetch
    stats2 = ChaptersStage().process(p, _city(), eps, _ctx(tmp_path))
    assert stats2.reused == 1 and p.calls == 1


def test_chapters_stage_backfills_source_chapters_from_existing_source_basis(tmp_path):
    from citypods.stages import ChaptersStage

    eps = [_ep("g1")]
    eps[0].chapters = [{"start": 5, "title": "Item"}]
    p = ChapterProvider([{"start": 10, "title": "ignored"}])
    stats = ChaptersStage().process(p, _city(), eps, _ctx(tmp_path))
    assert stats.reused == 1
    assert p.calls == 0
    assert eps[0].source_chapters == [{"start": 5, "title": "Item"}]


def test_chapters_stage_refetches_old_served_only_records_to_backfill_source_chapters(tmp_path):
    from citypods.stages import ChaptersStage

    eps = [_ep("g1")]
    eps[0].chapters = [{"start": 300, "title": "Stale served"}]
    eps[0].chapters_basis = "served:older-version"
    p = ChapterProvider([{"start": 5, "title": "Fresh source"}])
    stats = ChaptersStage().process(p, _city(), eps, _ctx(tmp_path))
    assert stats.ran == 1
    assert p.calls == 1
    assert eps[0].source_chapters == [{"start": 5, "title": "Fresh source"}]
    assert eps[0].chapters == [{"start": 5, "title": "Fresh source"}]
    assert eps[0].chapters_basis == "source:s0"


def test_chapters_stage_skips_multisource_served_only_records(tmp_path):
    from citypods.stages import ChaptersStage
    from citypods.timeline import SourceMedia

    eps = [_ep("g1")]
    eps[0].chapters = [{"start": 300, "title": "Concat served"}]
    eps[0].chapters_basis = "served:concat-v1"
    eps[0].sources = [
        SourceMedia(
            id="s0", provider="swagit", ref="u0", media_kind="direct", duration=1.0, watch_url=None
        ),
        SourceMedia(
            id="s1", provider="swagit", ref="u1", media_kind="direct", duration=1.0, watch_url=None
        ),
    ]
    p = ChapterProvider([{"start": 5, "title": "Fresh source"}])
    stats = ChaptersStage().process(p, _city(), eps, _ctx(tmp_path))
    assert stats.reused == 1
    assert p.calls == 0
    assert eps[0].source_chapters == []


def test_chapters_stage_stops_when_signalled(tmp_path):
    from citypods.stages import ChaptersStage

    eps = [_ep("a"), _ep("b")]
    ctx = _ctx(tmp_path, stop=_stop_after(1))  # fetch one, then yield
    p = ChapterProvider([{"start": 0, "end": 1, "title": "x"}])
    stats = ChaptersStage().process(p, _city(), eps, ctx)
    assert stats.ran == 1 and stats.skipped == 1  # second episode deferred to a later run


def test_chapters_stage_caps_per_source(tmp_path):
    """Chapters are cheap+numerous, so a per-source count bounds them (unlike audio's wall-clock):
    only chapters_per_source pages are scraped per run; the rest defer."""
    from citypods.stages import ChaptersStage

    eps = [_ep("a"), _ep("b"), _ep("c")]
    ctx = _ctx(tmp_path, chapters_per_source=2)
    p = ChapterProvider([{"start": 0, "end": 1, "title": "x"}])
    stats = ChaptersStage().process(p, _city(), eps, ctx)
    assert stats.ran == 2 and stats.skipped == 1 and p.calls == 2


def test_chapters_stage_noop_without_provider_support(tmp_path):
    from citypods.stages import ChaptersStage

    eps = [_ep("g1")]
    stats = ChaptersStage().process(FakeProvider(), _city(), eps, _ctx(tmp_path))
    assert stats.ran == 0 and not eps[0].chapters


def test_chapters_stage_does_not_clobber_existing_transcript(tmp_path):
    from citypods.stages import ChaptersStage

    eps = [_ep("g1")]
    eps[0].links = {"transcript": "https://pdf/better"}  # richer link already set
    p = ChapterProvider([{"start": 1, "title": "x"}], transcript="https://srt/worse")
    ChaptersStage().process(p, _city(), eps, _ctx(tmp_path))
    assert eps[0].links["transcript"] == "https://pdf/better"  # preserved


def test_llm_disabled_run_invalidates_stale_candidates_on_taxonomy_change(tmp_path):
    """When ctx.tag_backend is None (dry run, misconfigured LLM_MODEL, ...) TagsStage used to
    republish ep.llm_tag_candidates unconditionally -- it must instead validate them against a
    recipe recomputed from their OWN recorded route/prompt_version (there's no live backend this
    run to compute a current one), so a taxonomy/transcript/agenda change still invalidates a
    stale candidate even with no LLM call happening this run."""
    from citypods.stages import TagsStage
    from citypods.tags import TAG_PROMPT_VERSION, tag_recipe_hash, taxonomy_from_dict

    old_taxonomy = taxonomy_from_dict(
        {
            "version": 1,
            "source_refs": {"x": "https://example.test"},
            "tags": [{"id": "housing", "source_refs": ["x"], "rules": {"include": ["housing"]}}],
        }
    )
    taxonomy_path = tmp_path / "taxonomy.yml"
    taxonomy_path.write_text(
        "version: 2\n"
        "source_refs: {x: 'https://example.test'}\n"
        "tags:\n"
        "  - id: housing\n"
        "    source_refs: [x]\n"
        "    rules: {include: [housing]}\n"
    )

    ep = _ep("g1")
    recorded_recipe = tag_recipe_hash(
        old_taxonomy,
        agenda_item_titles="",
        agenda_text="",
        transcript_text="",
        llm_enabled=True,
        chapter_inputs=[],
        llm_route="litellm:gemini/gemini-3-flash-preview",
        prompt_version=TAG_PROMPT_VERSION,
    )
    ep.llm_tag_candidates = [
        {
            "id": "housing",
            "source": "llm",
            "confidence": 0.9,
            "feature": "topic-tags",
            "provider_model": "litellm:gemini/gemini-3-flash-preview",
            "prompt_version": TAG_PROMPT_VERSION,
            "taxonomy_version": 1,
            "scope": "episode",
            "evidence": [{"where": "agenda", "quote": "housing"}],
        }
    ]
    ep.tags_llm_recipe_hash = recorded_recipe
    ep.tags_spec_hash = "stale-marker-that-never-matches-a-real-hash"

    ctx = _ctx(tmp_path)
    ctx.taxonomy_path = taxonomy_path
    ctx.tag_backend = None  # llm disabled/unavailable this run

    TagsStage().process(None, _city(), [ep], ctx)

    assert [tag["id"] for tag in ep.tags] == []
    assert len(ep.llm_tag_candidates) == 1
    assert ep.llm_tag_candidates[0]["candidate_state"] == "historical"
    assert ep.llm_tag_candidates[0]["display"] is False


def test_tags_stage_skips_storage_on_unchanged_episode(tmp_path):
    """A tag-lane run that finds nothing changed must not re-fetch/re-hash agenda+transcript
    text just to re-derive "nothing changed" -- that per-episode storage round trip, paid on
    every run for the *entire* backlog regardless of whether anything actually changed, is what
    stalled a real scheduled tag run for ~10 minutes without making an LLM call (investigated on
    the BashfulBits/city-meeting-podcasts `tag` workflow). ``tag_input_fingerprint`` lets an
    unchanged episode short-circuit before any storage access at all."""
    from citypods.stages import TagsStage

    ep = _ep("g1")
    ep.links = {"agenda_text_artifact_key": "documents/x-tx/uid-g1/agenda_text-abc123"}
    ep.transcript_key = "transcripts/x-tx/uid-g1-asr-deadbeef.txt"
    ep.transcript_format = "txt"

    ctx = _ctx(tmp_path)
    ctx.storage.put_file(
        ep.links["agenda_text_artifact_key"],
        _write_temp(tmp_path, "agenda.txt", b"Agenda item: housing plan"),
        "text/plain",
    )
    ctx.storage.put_file(
        ep.transcript_key,
        _write_temp(tmp_path, "transcript.txt", b"discussion of the housing plan"),
        "text/plain",
    )
    ctx.tag_backend = None  # rules-only: no live LLM needed to reach a terminal, cacheable state

    first = TagsStage().process(None, _city(), [ep], ctx)
    assert first.ran == 1
    assert ep.tags_input_fingerprint is not None
    assert ep.tags_spec_hash is not None

    class _CountingStorage:
        """Wraps the same backing store but fails the test if TagsStage still reads through it."""

        def __init__(self, inner):
            self._inner = inner
            self.reads = 0

        def exists(self, key):
            self.reads += 1
            return self._inner.exists(key)

        def get_file(self, key, local_path):
            self.reads += 1
            return self._inner.get_file(key, local_path)

    counting = _CountingStorage(ctx.storage)
    ctx.storage = counting

    second = TagsStage().process(None, _city(), [ep], ctx)
    assert second.reused == 1
    assert second.ran == 0
    assert counting.reads == 0


def test_tags_stage_backfills_fingerprint_for_pre_existing_resolved_episode(tmp_path):
    """An episode fully resolved by TagsStage *before* ``tags_input_fingerprint`` existed has
    ``tags_spec_hash`` set but ``tags_input_fingerprint`` is (and forever stays) ``None`` --
    exactly the state of the entire backlog the first time this field shipped. That episode can
    never hit the cheap pre-check (it requires ``tags_input_fingerprint is not None``), so it
    falls through to the storage-fetch path, discovers nothing changed via the
    ``tags_spec_hash == projection_hash`` short-circuit, and used to ``continue`` right there
    without ever recording the fingerprint -- silently repeating the full storage-fetch-and-hash
    cost for the entire legacy backlog on *every* run forever, not just once. This is what kept
    the scheduled `tag` workflow timing out even after the pre-check was added. The mid-tier
    short-circuit must backfill the fingerprint before continuing so only THIS run pays the
    storage cost and every run after it uses the cheap pre-check."""
    from citypods.stages import TagsStage

    ep = _ep("g1")
    ep.links = {"agenda_text_artifact_key": "documents/x-tx/uid-g1/agenda_text-abc123"}
    ep.transcript_key = "transcripts/x-tx/uid-g1-asr-deadbeef.txt"
    ep.transcript_format = "txt"

    ctx = _ctx(tmp_path)
    ctx.storage.put_file(
        ep.links["agenda_text_artifact_key"],
        _write_temp(tmp_path, "agenda.txt", b"Agenda item: housing plan"),
        "text/plain",
    )
    ctx.storage.put_file(
        ep.transcript_key,
        _write_temp(tmp_path, "transcript.txt", b"discussion of the housing plan"),
        "text/plain",
    )
    ctx.tag_backend = None

    # Simulate a pre-existing resolved episode: run once to get a real terminal tags_spec_hash,
    # then wipe the fingerprint back to None as if this episode predates the field entirely.
    TagsStage().process(None, _city(), [ep], ctx)
    assert ep.tags_spec_hash is not None
    ep.tags_input_fingerprint = None

    backfill_run = TagsStage().process(None, _city(), [ep], ctx)
    assert backfill_run.reused == 0  # not the cheap pre-check -- this run still pays storage
    assert backfill_run.ran == 1  # backfilled the fingerprint, so counted as a mutation
    assert ep.tags_input_fingerprint is not None

    class _CountingStorage:
        def __init__(self, inner):
            self._inner = inner
            self.reads = 0

        def exists(self, key):
            self.reads += 1
            return self._inner.exists(key)

        def get_file(self, key, local_path):
            self.reads += 1
            return self._inner.get_file(key, local_path)

    counting = _CountingStorage(ctx.storage)
    ctx.storage = counting

    steady_state_run = TagsStage().process(None, _city(), [ep], ctx)
    assert steady_state_run.reused == 1
    assert steady_state_run.ran == 0
    assert counting.reads == 0


def test_tags_stage_defers_without_storage_fetch_once_budget_spent(tmp_path):
    """Once the wall-clock ``stop()`` window is spent, an unresolved episode must be deferred
    *before* the agenda/transcript storage fetch, not after. The only other stop() check sits past
    those two per-episode round trips, so without this gate a spent budget still let the pass grind
    through the whole backlog's fetches until GitHub's hard job timeout cancelled the run mid-pass
    (~8 minutes of it after the graceful stop had already fired). A deferred episode is untouched,
    so it retries next run."""
    from citypods.stages import TagsStage

    ep = _ep("g1")
    ep.links = {"agenda_text_artifact_key": "documents/x-tx/uid-g1/agenda_text-abc123"}
    ep.transcript_key = "transcripts/x-tx/uid-g1-asr-deadbeef.txt"
    ep.transcript_format = "txt"
    # Unresolved: no cached fingerprint, so the cheap pre-check can't short-circuit it — exactly
    # the backlog episodes that were being re-fetched every run.
    assert ep.tags_input_fingerprint is None

    class _CountingStorage:
        def __init__(self, inner):
            self._inner = inner
            self.reads = 0

        def exists(self, key):
            self.reads += 1
            return self._inner.exists(key)

        def get_file(self, key, local_path):
            self.reads += 1
            return self._inner.get_file(key, local_path)

    ctx = _ctx(tmp_path, stop=_stop_after(0))  # stop() True from the very first check
    ctx.storage = _CountingStorage(ctx.storage)

    stats = TagsStage().process(None, _city(), [ep], ctx)

    # Deferred (skipped, grouped under the budget-stop reason) with no storage access and no
    # mutation to the episode's tag state.
    assert stats.defer_reasons.get("tag-budget-stop") == 1
    assert stats.skipped == 1
    assert stats.ran == 0
    assert ctx.storage.reads == 0
    assert ep.tags == [] and ep.tags_spec_hash is None and ep.tags_input_fingerprint is None


class _FakeTagBackend:
    """A stand-in LLM tag backend: real enough for TagsStage to treat the run as LLM-enabled and
    to compute a matching `llm_route`, without pulling in the live provider machinery. Its dispatch
    path is never reached by the triage tests below (they short-circuit before any backend call)."""

    name = "litellm"

    class config:  # noqa: N801 — mirrors the real backend's `.config.model` attribute shape
        model = "gemini/gemini-3.1-flash-lite"

    storage = None


def _mark_pending(ep, ctx, taxonomy):
    """Put ``ep`` into the 'rules tagged, LLM still pending, inputs unchanged' state a real run
    leaves behind: a cached input fingerprint that matches the current inputs, a set spec hash, and
    no resolved LLM recipe hash. Computed with the exact inputs TagsStage.process derives so the
    triage's cheap pre-check recognises the episode as unchanged."""
    from citypods.tags import TAG_ADMISSION_POLICY, TAG_PROMPT_VERSION, tag_input_fingerprint

    route = f"{ctx.tag_backend.name}:{ctx.tag_backend.config.model}"
    admission = TAG_ADMISSION_POLICY
    ep.tags_input_fingerprint = tag_input_fingerprint(
        ep,
        taxonomy,
        llm_enabled=True,
        llm_route=route,
        prompt_version=TAG_PROMPT_VERSION,
        admission_policy=admission,
    )
    ep.tags_spec_hash = "rules-only-hash"  # a real rules_hash; not equal to projection_hash
    ep.tags_llm_recipe_hash = None  # LLM tag never resolved -> still "pending"


class _CountingStorage:
    def __init__(self, inner):
        self._inner = inner
        self.reads = 0

    def exists(self, key):
        self.reads += 1
        return self._inner.exists(key)

    def get_file(self, key, local_path):
        self.reads += 1
        return self._inner.get_file(key, local_path)


def test_tags_stage_loads_taxonomy_once_per_run(tmp_path, monkeypatch):
    """A real scheduled tag run showed only 2 live LLM calls across a 13k-episode backlog before
    exhausting its wall-clock budget. Root cause: TagsStage.process() is invoked once PER EPISODE
    by the global queue, and it re-read + re-parsed the taxonomy YAML and calibration-state JSON
    from local disk on every single call -- ~28ms/call for a real ~17KB taxonomy alone, ~6 minutes
    of pure YAML parsing across the backlog before dispatch logic ever ran. Both are read-only for
    the whole run, so they must load at most once per `ctx` (the same object across every
    per-episode call in one build), cached on `ctx.tag_taxonomy_cache`."""
    import citypods.tags as tags_mod
    from citypods.stages import TagsStage

    load_taxonomy_calls = {"n": 0}
    real_load_taxonomy = tags_mod.load_taxonomy

    def _counting_load_taxonomy(*a, **k):
        load_taxonomy_calls["n"] += 1
        return real_load_taxonomy(*a, **k)

    monkeypatch.setattr(tags_mod, "load_taxonomy", _counting_load_taxonomy)

    ctx = _ctx(tmp_path)
    stage = TagsStage()  # one instance, one ctx -- mirrors the global queue reusing both

    eps = [_ep("g1"), _ep("g2"), _ep("g3")]
    for ep in eps:
        stage.process(None, _city(), [ep], ctx)

    assert load_taxonomy_calls["n"] == 1, f"loaded taxonomy {load_taxonomy_calls['n']}x, want 1"

    # A fresh ctx (a different run/build) must NOT share the cache -- the cache lives on ctx, and
    # ctx is constructed fresh per build, so this is the natural boundary, not a special case to
    # maintain by hand.
    ctx2 = _ctx(tmp_path)
    stage.process(None, _city(), [_ep("g4")], ctx2)
    assert load_taxonomy_calls["n"] == 2


def test_tags_stage_cache_population_is_atomic_under_concurrent_workers(tmp_path, monkeypatch):
    """The global queue calls TagsStage.process() from a worker thread pool, all sharing one
    `ctx`. The cache bundle (taxonomy, evaluation_config, evaluation_state, admission_policy) is
    written as three separate, non-atomic dict assignments -- without a lock, one thread could
    write `evaluation_state` and then be preempted before writing `admission_policy`; a second
    thread arriving in that window would see `evaluation_state` already cached, skip
    initialization entirely, and KeyError reading `cache["admission_policy"]`. An injected delay
    between those two writes widens that window so the race would be near-certain to reproduce
    without `tag_taxonomy_cache_lock` serializing the whole check-then-populate sequence."""
    import threading
    import time

    import citypods.tags as tags_mod
    from citypods.stages import TagsStage

    load_taxonomy_calls = {"n": 0}
    real_load_taxonomy = tags_mod.load_taxonomy

    def _slow_load_taxonomy(*a, **k):
        load_taxonomy_calls["n"] += 1
        result = real_load_taxonomy(*a, **k)
        time.sleep(0.02)  # widen the window between the taxonomy and eval-state cache writes
        return result

    monkeypatch.setattr(tags_mod, "load_taxonomy", _slow_load_taxonomy)

    ctx = _ctx(tmp_path)
    stage = TagsStage()

    n_threads = 12
    errors: list[BaseException] = []
    errors_lock = threading.Lock()
    barrier = threading.Barrier(n_threads)

    def _worker(i):
        barrier.wait()  # line every thread up to hit process() at the same instant
        try:
            stage.process(None, _city(), [_ep(f"g{i}")], ctx)
        except BaseException as exc:  # noqa: BLE001 -- capture from a worker thread to re-raise
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors, f"worker thread(s) raised: {errors}"
    assert load_taxonomy_calls["n"] == 1, f"loaded taxonomy {load_taxonomy_calls['n']}x, want 1"


def test_tags_stage_pending_episode_rechecks_durable_worker_job(tmp_path):
    """A pending durable job is not runner-side quota exhaustion; the stage rechecks it."""
    from citypods.stages import TagsStage
    from citypods.tags import load_taxonomy

    ep = _ep("g1")
    ep.links = {"agenda_text_artifact_key": "documents/x-tx/uid-g1/agenda_text-abc123"}
    ep.transcript_key = "transcripts/x-tx/uid-g1-asr-deadbeef.txt"
    ep.transcript_format = "txt"

    ctx = _ctx(tmp_path)
    ctx.storage.put_file(
        ep.links["agenda_text_artifact_key"],
        _write_temp(tmp_path, "agenda.txt", b"Agenda item: housing plan"),
        "text/plain",
    )
    ctx.storage.put_file(
        ep.transcript_key,
        _write_temp(tmp_path, "transcript.txt", b"discussion of the housing plan"),
        "text/plain",
    )
    ctx.tag_backend = _FakeTagBackend()
    _mark_pending(ep, ctx, load_taxonomy(ctx.taxonomy_path))
    ctx.storage = _CountingStorage(ctx.storage)

    # The real dispatch machinery (pydantic/instructor) isn't installed here, so the LLM attempt
    # raises and is caught as an item-local error -- but only AFTER the fetch, which is what we
    # assert: the episode was not stopped by a stale local quota gate.
    TagsStage().process(None, _city(), [ep], ctx)
    assert ctx.storage.reads > 0


def test_tag_dispatch_cap_triggers_exhausted_and_defers(tmp_path, monkeypatch):
    """When tag_max_dispatches is reached, tag_llm_dispatch_exhausted is set and further
    episodes are deferred under tag-llm-no-quota."""
    import citypods.tags as tags_mod
    from citypods.compute.base import InferenceJob, JobHandle
    from citypods.stages import TagsStage
    from tests._cas_fake import MemStorage

    monkeypatch.setattr(tags_mod, "ensure_llm_contract", lambda: None)

    class _DispatchingBackend:
        name = "litellm"

        class config:
            model = "gemini/gemini-3.1-flash-lite"

        def __init__(self, storage):
            self.storage = storage

        def run_inference(self, job: InferenceJob):
            return JobHandle(
                task=job.task,
                recipe_hash=job.recipe_hash,
                backend="litellm",
                ref=f"deferred:{job.recipe_hash}",
            )

    ctx = _ctx(tmp_path)
    ctx.tag_backend = _DispatchingBackend(MemStorage())
    ctx.tag_max_dispatches = 1

    ep1 = _ep("guid1")
    ep1.source_chapters = [{"start": 0, "title": "Intro"}]
    ep1.links = {"agenda_text_artifact_key": "doc1"}
    ctx.storage.put_file("doc1", _write_temp(tmp_path, "doc1.txt", b"Item: housing"), "text/plain")

    ep2 = _ep("guid2")
    ep2.source_chapters = [{"start": 0, "title": "Intro"}]
    ep2.links = {"agenda_text_artifact_key": "doc2"}
    ctx.storage.put_file("doc2", _write_temp(tmp_path, "doc2.txt", b"Item: transit"), "text/plain")

    stats1 = TagsStage().process(None, _city(), [ep1], ctx)
    assert ctx.tag_dispatches_count == 1
    assert ctx.tag_llm_dispatch_exhausted.is_set()
    assert stats1.defer_reasons.get("tag-llm-dispatch") == 1

    # Second episode is deferred under tag-llm-no-quota because cap is reached
    stats2 = TagsStage().process(None, _city(), [ep2], ctx)
    assert ctx.tag_dispatches_count == 1
    assert stats2.defer_reasons.get("tag-llm-no-quota") == 1


def test_tag_no_quota_preserves_rule_tags_and_candidate_ledger(tmp_path):
    """A run-level dispatch cap defers only the LLM request; deterministic tags and their ledger
    rows must survive the persistence projection unchanged."""
    from citypods.stages import TagsStage
    from citypods.tags import load_taxonomy

    taxonomy_path = tmp_path / "taxonomy.yml"
    taxonomy_path.write_text(
        "version: 1\n"
        "source_refs: {x: 'https://example.test'}\n"
        "tags:\n"
        "  - id: housing\n"
        "    label: Housing\n"
        "    description: Housing\n"
        "    group: land-use\n"
        "    source_refs: [x]\n"
        "    rules: {include: [housing]}\n"
    )
    ep = _ep("quota")
    ep.source_chapters = [{"start": 0, "title": "Housing"}]
    ep.links = {"agenda_text_artifact_key": "agenda-quota"}
    ctx = _ctx(tmp_path)
    ctx.taxonomy_path = taxonomy_path
    ctx.tag_backend = _FakeTagBackend()
    ctx.tag_llm_dispatch_exhausted.set()
    ctx.storage.put_file(
        "agenda-quota",
        _write_temp(tmp_path, "agenda-quota.txt", b"Housing plan"),
        "text/plain",
    )
    _mark_pending(ep, ctx, load_taxonomy(taxonomy_path))

    stats = TagsStage().process(None, _city(), [ep], ctx)

    assert stats.defer_reasons.get("tag-llm-no-quota") == 1
    assert any(candidate.get("source_kind") == "rule" for candidate in ep.llm_tag_candidates)
    assert any(tag.get("id") == "housing" for tag in ep.tags)
    assert any(
        tag.get("id") == "housing"
        for annotation in ep.chapter_tags
        for tags in [annotation.get("tags", [])]
        for tag in tags
    )

    snapshot = ctx.llm_work.snapshot()["purposes"]["topic-tags:tagger"]
    assert snapshot["states"] == {"ingress_limited": 1}
    assert snapshot["consumed"] == 0  # Rules alone are not LLM consumption.


def test_tag_dispatch_cap_is_reserved_across_concurrent_workers(tmp_path, monkeypatch):
    """Concurrent tag workers may submit at most one job when the run cap is one."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import citypods.tags as tags_mod
    from citypods.compute.base import InferenceJob, JobHandle
    from citypods.stages import TagsStage
    from tests._cas_fake import MemStorage

    monkeypatch.setattr(tags_mod, "ensure_llm_contract", lambda: None)

    class _BlockingDispatchingBackend:
        name = "litellm"

        class config:
            model = "gemini/gemini-3.1-flash-lite"

        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.calls = 0
            self.lock = threading.Lock()
            self.storage = MemStorage()

        def run_inference(self, job: InferenceJob):
            with self.lock:
                self.calls += 1
            self.entered.set()
            assert self.release.wait(5)
            return JobHandle(
                task=job.task,
                recipe_hash=job.recipe_hash,
                backend="litellm",
                ref=f"deferred:{job.recipe_hash}",
            )

    ctx = _ctx(tmp_path)
    backend = _BlockingDispatchingBackend()
    ctx.tag_backend = backend
    ctx.tag_max_dispatches = 1
    stage = TagsStage()
    episodes = []
    for index in range(2):
        ep = _ep(f"concurrent-{index}")
        ep.source_chapters = [{"start": 0, "title": "Intro"}]
        key = f"doc-concurrent-{index}"
        ep.links = {"agenda_text_artifact_key": key}
        ctx.storage.put_file(
            key,
            _write_temp(tmp_path, f"{key}.txt", b"Item: housing"),
            "text/plain",
        )
        episodes.append(ep)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(stage.process, None, _city(), [episodes[0]], ctx)
        assert backend.entered.wait(5)
        second = pool.submit(stage.process, None, _city(), [episodes[1]], ctx)
        second_stats = second.result(timeout=5)
        assert second_stats.defer_reasons.get("tag-llm-no-quota") == 1
        assert backend.calls == 1
        backend.release.set()
        first.result(timeout=5)

    assert ctx.tag_dispatches_count == 1
    assert ctx.tag_dispatches_reserved == 0


def test_tag_stage_passes_none_deadline_at(tmp_path, monkeypatch):
    """TagsStage passes deadline_at=None to llm_tag_suggestions so dispatch is unpaced and
    does not timeout on the worker."""
    import citypods.tags as tags_mod
    from citypods.stages import TagsStage

    captured = {}

    def _fake_suggestions(*args, **kwargs):
        captured["deadline_at"] = kwargs.get("deadline_at")
        return [], {}, False, "model"

    monkeypatch.setattr(tags_mod, "llm_tag_suggestions", _fake_suggestions)

    class _Backend:
        name = "litellm"

        class config:
            model = "gemini/gemini-3.1-flash-lite"

    ctx = _ctx(tmp_path)
    ctx.tag_backend = _Backend()
    ctx.tag_llm_deadline = None

    ep = _ep("guid-dl")
    ep.source_chapters = [{"start": 0, "title": "Intro"}]
    ep.links = {"agenda_text_artifact_key": "doc-dl"}
    ctx.storage.put_file(
        "doc-dl", _write_temp(tmp_path, "doc-dl.txt", b"Item: zoning"), "text/plain"
    )

    TagsStage().process(None, _city(), [ep], ctx)
    assert "deadline_at" in captured
    assert captured["deadline_at"] is None


def _write_temp(tmp_path, name, content: bytes):
    path = tmp_path / "_uploads" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_native_diarize_defers_an_episode_with_no_served_duration(tmp_path):
    """An unknown-length episode estimates at 0s, so it "fits" any remaining budget and reserves
    only the base memory footprint -- and since admission sorts longest-first it lands late,
    exactly when the budget is tightest. That is run 51's failure mode (an unbounded item admitted
    because its cost was unknown) with the cost hidden behind a default rather than a slow model.
    """
    import json as _json

    city = City(
        slug="denton-tx-city-council",
        city_entity="denton-tx",
        provider="granicus",
        source={"feed_url": "x"},
        podcast_title="Denton City Council",
        podcast_author="City of Denton",
        podcast_email="",
        podcast_description="d",
    )
    ctx = _ctx(tmp_path)
    ctx.speaker_config = {
        "enabled": True,
        "pilot_bodies": [
            {"city": "denton-tx", "body": "City Council", "capture_context": "council-v1"}
        ],
    }
    words = tmp_path / "words.json"
    words.write_text(_json.dumps({"words": [{"w": "hello", "s": 0.0, "e": 0.5}]}))
    ctx.storage.put_file("words/ep.json", words, "application/json")

    ep = _ep("no-duration")
    ep.body = "City Council"
    ep.hosted_audio_url = "https://cdn/audio.m4a"
    ep.transcript_synced = True
    ep.transcript_words_key = "words/ep.json"
    assert episode_served_duration_seconds(ep) in (None, 0, 0.0)

    stats = NativeDiarizeStage().process(None, city, [ep], ctx)
    assert stats.defer_reasons.get("unknown-duration") == 1
    assert stats.ran == 0
    assert ep.speakers_key is None


def test_single_worker_still_gets_a_real_process_pool():
    """The backstop is `future.result(timeout=...)`, which an inline executor makes unreachable by
    resolving its Future before returning. Every diarize test replaces this factory, so nothing
    else pins the production contract: one worker must still be a real, spawn-context pool, with
    a fresh process per candidate (`max_tasks_per_child=1`) so `run_diarize_job`'s peak-RSS log
    line means "this candidate's own peak," not "the highest peak any candidate this worker has
    ever processed reached" (`ru_maxrss`/`VmHWM` are both monotonic for a process's lifetime;
    review/31 §A.4 addendum)."""
    from concurrent.futures import ProcessPoolExecutor

    import citypods.stages as stages_mod

    for workers in (1, 4):
        executor = stages_mod._diarize_executor(workers)
        try:
            assert isinstance(executor, ProcessPoolExecutor)
            assert executor._mp_context.get_start_method() == "spawn"
            assert executor._max_tasks_per_child == 1
        finally:
            executor.shutdown(wait=False, cancel_futures=True)


class _EvaluatorBackend:
    """Answers pre-labeler jobs like the queue-only dispatch backend: each request is deferred
    (a JobHandle) on first submission and returns its result when resubmitted on a later run.
    The CAS-capable storage makes `llm_prelabel_candidates` attach its real LLMRequestPolicy, so
    the fake reads the evaluator model and ingress purpose from it."""

    name = "litellm"

    class config:  # noqa: N801 — mirrors the real backend's `.config.model` attribute shape
        model = "gemini/gemini-3.1-flash-lite"

    def __init__(self, decisions):
        from tests._cas_fake import MemStorage

        self.storage = MemStorage()
        self.decisions = decisions  # model -> decision
        self.submitted: set[str] = set()
        self.calls: list[tuple[str, str, str]] = []  # (model, purpose, "deferred"|"result")

    def run_inference(self, job):
        import json as _json

        from citypods.compute.base import JobHandle, JobResult

        policy = job.inputs["llm_policy"]
        model = policy.allowed_models[0]
        if job.recipe_hash not in self.submitted:
            self.submitted.add(job.recipe_hash)
            self.calls.append((model, policy.purpose, "deferred"))
            return JobHandle(
                task=job.task, recipe_hash=job.recipe_hash, backend="llm-dispatch-v2", ref="r"
            )
        self.calls.append((model, policy.purpose, "result"))
        payload = _json.loads(job.inputs["messages"][-1]["content"])
        content = _json.dumps(
            {
                "assessments": [
                    {
                        "candidate_id": item["candidate_id"],
                        "decision": self.decisions[model],
                        "confidence": 0.9,
                        "reason": "checked",
                        "evidence_supported": True,
                    }
                    for item in payload["candidates"]
                ]
            }
        )
        return JobResult(
            task=job.task,
            recipe_hash=job.recipe_hash,
            output={"choices": [{"message": {"content": content}}]},
            model=model,
        )


def test_all_stage_classes_satisfy_runtime_checkable_protocol():
    """All 16 concrete stage classes implement the @runtime_checkable EnrichmentStage protocol."""
    from citypods.stages import (
        AgendaChapterCandidatesStage,
        AgendaTextStage,
        AudioStage,
        ChapterBoundaryLocatorStage,
        ChaptersStage,
        EnrichmentStage,
        LinksStage,
        MinutesTextStage,
        MomentAdmissionStage,
        MomentsStage,
        NativeDiarizeStage,
        RemapStage,
        SpeakerIdentityStage,
        TagsStage,
        TimelineStage,
        TranscriptStage,
        VideoClipsStage,
    )

    stage_classes = [
        AgendaChapterCandidatesStage,
        AgendaTextStage,
        AudioStage,
        ChapterBoundaryLocatorStage,
        ChaptersStage,
        LinksStage,
        MinutesTextStage,
        MomentAdmissionStage,
        MomentsStage,
        NativeDiarizeStage,
        RemapStage,
        SpeakerIdentityStage,
        TagsStage,
        TimelineStage,
        TranscriptStage,
        VideoClipsStage,
    ]

    assert len(stage_classes) == 16
    for cls in stage_classes:
        instance = cls()
        assert isinstance(instance, EnrichmentStage), (
            f"{cls.__name__} does not satisfy EnrichmentStage"
        )
        assert isinstance(instance.name, str) and instance.name
        assert isinstance(instance.version, str) and instance.version
        assert callable(getattr(instance, "process", None))


def test_pending_tagger_episode_does_not_spend_new_work_cap(tmp_path, monkeypatch):
    from citypods.compute.base import InferenceJob, JobHandle
    from citypods.compute.llm import BatchingDispatchBackend, LiteLLMBackend, LLMBackendConfig
    from citypods.compute.llm_deferred import write_deferred
    from citypods.compute.llm_policy import LLMRequestPolicy
    from citypods.stages import TagsStage
    from tests._cas_fake import MemStorage

    storage = MemStorage()
    ctx = _ctx(tmp_path)
    ctx.tag_backend = BatchingDispatchBackend(
        LiteLLMBackend(
            LLMBackendConfig(
                model="gemini/gemini-3.1-flash-lite", dispatch_v2_url="https://dispatch.example"
            ),
            storage=storage,
        )
    )
    ctx.tag_max_dispatches = 1
    calls = 0

    def suggestions(backend, **kwargs):
        nonlocal calls
        recipe = kwargs["recipe_hash"]
        if calls == 0:
            write_deferred(
                storage,
                recipe,
                JobHandle(
                    task="tag", ref="already-queued", recipe_hash=recipe, backend="llm-dispatch-v2"
                ),
            )
        calls += 1
        backend.run_inference(
            InferenceJob(
                task="tag",
                recipe_hash=recipe,
                inputs={
                    "messages": [{"role": "user", "content": "Tag this chapter"}],
                    "llm_policy": LLMRequestPolicy(
                        purpose="topic-tags:tagger",
                        queue_only=True,
                        allowed_models=("gemini/gemini-3.1-flash-lite",),
                    ),
                },
            )
        )
        return [], {}, True, None

    monkeypatch.setattr("citypods.tags.llm_tag_suggestions", suggestions)
    for i in range(2):
        ep = _ep(f"pending-cap-{i}")
        ep.source_chapters = [{"start": 0, "title": f"Intro {i}"}]
        ep.links = {"agenda_text_artifact_key": f"doc-{i}"}
        ctx.storage.put_file(
            f"doc-{i}", _write_temp(tmp_path, f"doc-{i}.txt", b"Item: housing"), "text/plain"
        )
        stats = TagsStage().process(None, _city(), [ep], ctx)
        assert not stats.errors
        assert ctx.tag_dispatches_count == i
    assert calls == 2
    assert ctx.tag_backend.queued_count == 1


def test_tags_stage_output_pointer():
    ep = _ep("one")
    assert stage_output_pointer("tags", ep) is None
    ep.tags = [{"tag": "housing"}]
    assert stage_output_pointer("tags", ep) == "rule-only"
    ep.tags_llm_recipe_hash = "recipe-hash-123"
    assert stage_output_pointer("tags", ep) == "recipe-hash-123"


def test_tags_stage_is_dirty_when_llm_enabled():
    from citypods.stages import TagsStage

    city = _city()
    stage = TagsStage()
    ep = _ep("one")
    ep.chapters = [{"start": 0, "title": "Intro"}]
    ep.tags = [{"tag": "housing"}]
    # Mark complete with rule-only / legacy output pointer
    ep.stage_completion["tags"] = {
        "state": "complete",
        "version": stage.version,
        "input_fingerprint": stage_input_fingerprint(stage, ep, city),
        "output": "rule-only",
    }
    # When tag_llm_enabled is False, clean record is not dirty
    assert not stage_is_dirty(stage, ep, city, tag_llm_enabled=False)
    # When tag_llm_enabled is True and episode has chapters without tags_llm_recipe_hash: dirty!
    assert stage_is_dirty(stage, ep, city, tag_llm_enabled=True)
    # Once tags_llm_recipe_hash is populated, it is no longer dirty
    ep.tags_llm_recipe_hash = "recipe-hash-123"
    ep.stage_completion["tags"]["output"] = "recipe-hash-123"
    assert not stage_is_dirty(stage, ep, city, tag_llm_enabled=True)


def test_tags_stage_not_dirty_without_chapters_even_with_null_marker():
    from citypods.stages import TagsStage

    city = _city()
    stage = TagsStage()
    ep = _ep("one")
    ep.chapters = []
    ep.tags = [{"tag": "housing"}]
    ep.stage_completion["tags"] = {
        "state": "complete",
        "version": stage.version,
        "input_fingerprint": stage_input_fingerprint(stage, ep, city),
        "output": None,  # Legacy marker from rule-only tag runs
    }
    # Chapterless episodes do not participate in LLM tagging and stay clean
    assert not stage_is_dirty(stage, ep, city, tag_llm_enabled=True)


def test_admit_r6_dispatch_unbounded_when_moment_max_dispatches_is_none(tmp_path):
    from citypods.stages import _admit_r6_dispatch

    ctx = _ctx(tmp_path)
    ctx.moment_max_dispatches = None
    stats = StageStats("moments")
    # Multiple dispatches should be admitted without hitting cap
    for i in range(50):
        result = _admit_r6_dispatch(ctx, stats, f"recipe-{i}", f"ep-{i}")
        assert result == "admitted"
    assert ctx.moment_dispatches == 50
    assert "rollout-dispatch-cap" not in stats.defer_reasons


class _MinutesTextStorage:
    def __init__(self, payload: dict):
        self.payload = payload

    def exists(self, key):
        return True

    def get_file(self, key, local_path):
        import pathlib

        pathlib.Path(local_path).write_bytes(json.dumps(self.payload).encode())
        return True


def _minutes_payload(text, *, version="2", page_count=3, source_url=None):
    from citypods.stages import MINUTES_TEXT_PIPELINE_VERSION

    return {
        "version": MINUTES_TEXT_PIPELINE_VERSION if version == "2" else version,
        "source_url": source_url,
        "page_count": page_count,
        "text": text,
    }


def _minutes_ctx(storage):
    from types import SimpleNamespace

    return SimpleNamespace(storage=storage)


def _minutes_episode():
    from types import SimpleNamespace

    return SimpleNamespace(links={"minutes_text_artifact_key": "documents/x/minutes-text"})


def test_stored_minutes_text_returns_the_real_document():
    from citypods.stages import _stored_minutes_text

    text = "City Council Meeting MINUTES. Present: Mayor Smith, Council Member Jones. " * 20
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(text)))
    assert _stored_minutes_text(ctx, _minutes_episode()) == text


def test_stored_minutes_text_discards_a_viewer_shell_so_the_document_is_refetched(monkeypatch):
    import citypods.agenda_text as agenda_text
    from citypods.stages import _stored_minutes_text

    filler = " Please wait while the document loads in the viewer on this page."
    # Long enough, on one page, to clear the sparseness check: only the placeholder check rejects.
    shells = (
        "3804_M_City_Council_Minutes_-_Final.pdf\nLoading\u2026" + filler * 3,
        "DocumentViewer.php\nLoading\u2026" + filler * 3,
    )
    for shell in shells:
        ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(shell, page_count=1)))
        assert _stored_minutes_text(ctx, _minutes_episode()) is None
    # Proof that the placeholder check is what rejected them: stub it out and the text is reused.
    monkeypatch.setattr(agenda_text, "classify_agenda_text", lambda text: "complete")
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(shells[0], page_count=1)))
    assert _stored_minutes_text(ctx, _minutes_episode()) == shells[0]


def test_minutes_text_completion_markers_from_before_the_viewer_fix_are_dirty():
    from citypods.stages import MinutesTextStage, stage_input_fingerprint, stage_is_dirty

    stage = MinutesTextStage()
    city = _city()
    ep = _ep("m1")
    ep.links = {"minutes": "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=2"}
    fingerprint = stage_input_fingerprint(stage, ep, city)
    marker = {"state": "complete", "input_fingerprint": fingerprint, "output": None}
    ep.stage_completion = {stage.name: {**marker, "version": "1"}}
    assert stage_is_dirty(stage, ep, city) is True


def test_stored_minutes_text_discards_a_sparse_scan_text_layer_so_ocr_can_run():
    from citypods.stages import _stored_minutes_text

    sparse = "City Council Minutes\nPage 1"
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(sparse)))
    assert _stored_minutes_text(ctx, _minutes_episode()) is None


def _run_minutes_stage_with_text(monkeypatch, text, outcome):
    import citypods.agenda_text as agenda_text

    stats, ep, _ = _run_minutes_stage(monkeypatch, outcome, extracted_text=text)
    return stats, ep, agenda_text


def _run_minutes_stage(monkeypatch, outcome, *, stop_after_fetch=False, extracted_text=""):
    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    monkeypatch.setattr(http, "make_session", lambda: object())
    monkeypatch.setattr(
        http, "fetch_document_bytes", lambda *a, **k: (b"%PDF-1.4", "application/pdf")
    )
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    seen = {}

    def fake_extract(content, **kwargs):
        seen["ocr_allowed"] = kwargs["ocr_allowed"]()
        return extracted_text, [], outcome

    monkeypatch.setattr(agenda_text, "extract_minutes_document", fake_extract)
    # The stage's own per-episode check passes; the budget is spent during the fetch.
    calls = iter([False] + [stop_after_fetch] * 5)
    ctx = StageContext(
        storage=object(), ffmpeg=None, max_kbps=96, dry_run=False, stop=lambda: next(calls)
    )
    ep = _ep("m1")
    ep.links = {"minutes": "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=2"}
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    return stats, ep, seen


def test_minutes_stage_defers_an_episode_whose_ocr_must_be_retried(monkeypatch):
    stats, ep, _ = _run_minutes_stage(monkeypatch, "retry")
    assert stats.skipped == 1 and stats.errors == []
    assert ep.minutes_roster_status is None  # nothing was persisted as an empty roster


def test_minutes_stage_tells_the_extractor_whether_the_run_budget_is_spent(monkeypatch):
    _, _, seen = _run_minutes_stage(monkeypatch, "deferred", stop_after_fetch=True)
    assert seen["ocr_allowed"] is False
    _, _, seen = _run_minutes_stage(monkeypatch, "deferred", stop_after_fetch=False)
    assert seen["ocr_allowed"] is True


def test_stored_minutes_text_discards_repeated_page_headers_so_ocr_can_run():
    from citypods.stages import _stored_minutes_text

    headers = "City Council Meeting Minutes - Regular Meeting\n" * 8
    # One page keeps the density floor below the header text, so only repetition can reject it.
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(headers, page_count=1)))
    assert _stored_minutes_text(ctx, _minutes_episode()) is None
    varied = "".join(
        f"Item {i}: the council discussed a different matter at length.\n" for i in range(8)
    )
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(varied, page_count=1)))
    assert _stored_minutes_text(ctx, _minutes_episode()) is not None


def test_minutes_stage_keeps_a_usable_native_roster_when_ocr_must_retry(monkeypatch):
    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    monkeypatch.setattr(http, "make_session", lambda: object())
    monkeypatch.setattr(http, "fetch_document_bytes", lambda *a, **k: (b"%PDF", "application/pdf"))
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    monkeypatch.setattr(
        agenda_text,
        "extract_minutes_document",
        lambda *a, **k: ("PRESENT: Mayor Ann Lee, Bob Roe", [], "retry"),
    )
    stored = {}
    monkeypatch.setattr(
        stages,
        "_store_document",
        lambda ctx, src, uid, kind, payload, mime: stored.update({kind: payload}) or kind,
    )
    ctx = StageContext(storage=object(), ffmpeg=None, max_kbps=96, dry_run=False)
    ep = _ep("m1")
    ep.links = {"minutes": "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=2"}
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    assert stats.skipped == 0  # not deferred: the native text is the document
    assert "minutes-roster" in stored


def test_stored_minutes_text_from_an_older_extractor_is_refetched():
    from citypods.stages import _stored_minutes_text

    real = "The council discussed the budget and approved the consent agenda items. " * 60
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(real, version="1")))
    assert _stored_minutes_text(ctx, _minutes_episode()) is None


def test_stored_minutes_text_uses_the_recorded_page_count_to_spot_a_mostly_blank_scan():
    from citypods.stages import _stored_minutes

    one_page = "The council discussed the budget and approved the consent agenda items. " * 30
    assert len(one_page) > 2000  # clears the cached floor on its own
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(one_page, page_count=40)))
    assert _stored_minutes(ctx, _minutes_episode()) is None  # one text page over 40 pages
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(one_page, page_count=2)))
    assert _stored_minutes(ctx, _minutes_episode()) == (one_page, 2, "native")


def test_stored_minutes_that_ocr_produced_are_reused_when_short_but_confident():
    from citypods.stages import _stored_minutes

    short_scan = "The council met briefly, took no action on any item, and adjourned early. " * 3
    payload = {**_minutes_payload(short_scan, page_count=4), "method": "ocr"}
    ctx = _minutes_ctx(_MinutesTextStorage(payload))
    assert _stored_minutes(ctx, _minutes_episode()) == (short_scan, 4, "ocr")
    native = _minutes_payload(short_scan, page_count=4)  # same text, but a native text layer
    ctx = _minutes_ctx(_MinutesTextStorage(native))
    assert _stored_minutes(ctx, _minutes_episode()) is None  # sparse over 4 pages: re-fetched


def test_sparse_native_text_that_states_the_roll_call_is_reused():
    from citypods.stages import _stored_minutes

    roll_call = "PRESENT: Mayor Ann Lee, Bob Roe. The council met briefly and adjourned early. " * 2
    ctx = _minutes_ctx(_MinutesTextStorage(_minutes_payload(roll_call, page_count=3)))
    assert _stored_minutes(ctx, _minutes_episode()) == (roll_call, 3, "native")


def test_a_retried_scan_backs_off_instead_of_taking_the_ocr_budget_every_run(monkeypatch):
    from datetime import UTC, datetime

    from citypods.records import minutes_text_backoff_until

    stats, ep, _ = _run_minutes_stage(monkeypatch, "retry")
    assert stats.skipped == 1
    assert ep.minutes_text_attempts == 1
    assert minutes_text_backoff_until(ep) > datetime.now(UTC)  # the next run skips it for a while
    stats, ep, _ = _run_minutes_stage(monkeypatch, "deferred")
    assert ep.minutes_text_attempts == 0  # a budget stop is not a failure


def test_stored_minutes_ignores_a_malformed_method_instead_of_aborting_the_stage():
    from citypods.stages import _stored_minutes

    real = "The council discussed the budget and approved the consent agenda items. " * 60
    payload = {**_minutes_payload(real, page_count=2), "method": []}
    ctx = _minutes_ctx(_MinutesTextStorage(payload))
    assert _stored_minutes(ctx, _minutes_episode()) == (real, 2, "native")


def test_minutes_stage_keeps_a_staff_only_scan_eligible_for_ocr_after_a_retry(monkeypatch):
    stats, ep, _ = _run_minutes_stage_with_text(
        monkeypatch, "STAFF PRESENT: Jane Doe, City Clerk", "retry"
    )
    assert stats.skipped == 1  # deferred: the member roll call still needs OCR
    assert ep.minutes_roster_status is None


def test_minutes_text_stage_marks_an_old_parser_version_dirty():
    from citypods.stages import (
        MINUTES_ROSTER_PARSER_VERSION,
        MinutesTextStage,
        stage_input_fingerprint,
        stage_is_dirty,
    )

    stage = MinutesTextStage()
    city = _city()
    ep = _ep("m1")
    ep.links = {"minutes": "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=2"}
    ep.minutes_roster_status = "parsed@4"
    fingerprint = stage_input_fingerprint(stage, ep, city)
    ep.stage_completion = {
        stage.name: {
            "state": "complete",
            "version": stage.version,
            "input_fingerprint": fingerprint,
            "output": None,
        }
    }
    assert stage_is_dirty(stage, ep, city) is True
    ep.minutes_roster_status = f"parsed@{MINUTES_ROSTER_PARSER_VERSION}"
    assert stage_is_dirty(stage, ep, city) is False


def _archived_minutes_episode():
    ep = _ep("archived")
    ep.links = {
        "minutes": "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=2",
        "minutes_text_artifact_key": "documents/x/minutes-text",
    }
    ep.minutes_roster_status = "parsed@4"
    ep.minutes_roster = [{"name": "Wrong Person", "status": "present"}]
    return ep


def test_minutes_stage_reparses_an_archived_stale_roster_from_stored_text(monkeypatch):
    import citypods.http as http
    import citypods.stages as stages

    monkeypatch.setattr(stages, "_materialize_set", lambda *a, **k: [])

    real = (
        "City Council Meeting MINUTES\nPRESENT: Mayor Ann Lee, Bob Roe, Cara Poe, Dan Moe, "
        "Eve Low, Finn Toe, Gus Row, Hal Coe\n"
    )
    ep = _archived_minutes_episode()
    ctx = StageContext(
        storage=_MinutesTextStorage(
            _minutes_payload(real, page_count=3, source_url=ep.links["minutes"])
        ),
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        stop=lambda: False,
    )
    stored = {}

    def fake_store(_ctx, _src, _uid, kind, payload, _mime):
        stored[kind] = payload
        return f"https://cdn/{kind}"

    monkeypatch.setattr(http, "make_session", lambda: object())
    monkeypatch.setattr(http, "fetch_document_bytes", lambda *a, **k: pytest.fail("no fetch"))
    monkeypatch.setattr(stages, "_store_document", fake_store)
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 1 and stats.errors == []
    assert ep.minutes_roster_status == f"parsed@{stages.MINUTES_ROSTER_PARSER_VERSION}"
    assert [row["name"] for row in ep.minutes_roster] == [
        "Ann Lee",
        "Bob Roe",
        "Cara Poe",
        "Dan Moe",
        "Eve Low",
        "Finn Toe",
        "Gus Row",
        "Hal Coe",
    ]
    assert set(stored) == {"minutes-votes", "minutes-roster", "minutes-text"}
    assert json.loads(stored["minutes-text"])["method"] == "native"
    assert json.loads(stored["minutes-text"])["text"] == real


def test_minutes_stage_marks_an_archived_stale_roster_unverified_without_fetch(monkeypatch):
    import citypods.http as http
    import citypods.stages as stages

    monkeypatch.setattr(stages, "_materialize_set", lambda *a, **k: [])

    real = "PRESENT: Mayor Ann Lee, Bob Roe\n"
    ctx = StageContext(
        storage=_MinutesTextStorage(_minutes_payload(real, version="1")),
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        stop=lambda: False,
    )
    ep = _archived_minutes_episode()
    ep.minutes_votes = [{"member": "Wrong Person", "vote": "yes"}]
    monkeypatch.setattr(http, "make_session", lambda: object())
    monkeypatch.setattr(http, "fetch_document_bytes", lambda *a, **k: pytest.fail("no fetch"))
    monkeypatch.setattr(stages, "_store_document", lambda *a, **k: pytest.fail("no writes"))
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 0 and stats.errors == []
    assert stats.quality_counts["minutes-archive-text-unavailable"] == 1
    assert ep.minutes_roster == []
    assert ep.minutes_votes == []
    assert ep.minutes_roster_status == (f"unverified@{stages.MINUTES_ROSTER_PARSER_VERSION}")


def test_minutes_stage_refuses_archived_text_for_a_changed_minutes_url(monkeypatch):
    import citypods.http as http
    import citypods.stages as stages

    monkeypatch.setattr(stages, "_materialize_set", lambda *a, **k: [])

    real = "PRESENT: Mayor Ann Lee, Bob Roe\n"
    ep = _archived_minutes_episode()
    ctx = StageContext(
        storage=_MinutesTextStorage(
            _minutes_payload(real, source_url="https://city.granicus.com/old-minutes.pdf")
        ),
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        stop=lambda: False,
    )
    monkeypatch.setattr(http, "make_session", lambda: object())
    monkeypatch.setattr(http, "fetch_document_bytes", lambda *a, **k: pytest.fail("no fetch"))
    monkeypatch.setattr(stages, "_store_document", lambda *a, **k: pytest.fail("no writes"))
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    assert stats.ran == 0 and stats.errors == []
    assert stats.quality_counts["minutes-archive-text-unavailable"] == 1
    assert ep.minutes_roster == []
    assert ep.minutes_roster_status == (f"unverified@{stages.MINUTES_ROSTER_PARSER_VERSION}")


def test_minutes_stage_recent_stale_roster_refetches_a_changed_minutes_document(monkeypatch):
    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    monkeypatch.setattr(http, "make_session", lambda: object())
    fetched = []

    def fake_fetch(*args, **kwargs):
        fetched.append(args[1])
        return b"%PDF-1.4", "application/pdf"

    monkeypatch.setattr(http, "fetch_document_bytes", fake_fetch)
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    monkeypatch.setattr(
        agenda_text,
        "extract_minutes_document",
        lambda *a, **k: ("PRESENT: Mayor Ann Lee, Bob Roe", [], "native"),
    )
    stored = {}
    monkeypatch.setattr(
        stages,
        "_store_document",
        lambda ctx, src, uid, kind, payload, mime: (
            stored.update({kind: payload}) or f"https://cdn/{kind}"
        ),
    )
    minutes_url = "https://city.granicus.com/MinutesViewer.php?view_id=1&clip_id=2"
    ep = _archived_minutes_episode()
    ep.minutes_roster_status = "parsed@4"
    ep.minutes_roster = [{"name": "Wrong Person", "status": "present"}]
    ep.minutes_votes = [{"member": "Wrong Person", "vote": "yes"}]
    ep.minutes_text_url = minutes_url
    ep.minutes_votes_url = "https://cdn/old-votes"
    ep.minutes_roster_url = "https://cdn/old-roster"
    ctx = StageContext(
        storage=_MinutesTextStorage(
            _minutes_payload("PRESENT: Mayor Stale", source_url="https://city.granicus.com/old.pdf")
        ),
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        stop=lambda: False,
    )
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    assert fetched == [minutes_url]
    assert stats.ran == 1 and stats.errors == []
    assert ep.minutes_roster_status == f"parsed@{stages.MINUTES_ROSTER_PARSER_VERSION}"
    assert [row["name"] for row in ep.minutes_roster] == ["Ann Lee", "Bob Roe"]
    assert ep.minutes_votes == []
    assert set(stored) == {"minutes-votes", "minutes-roster", "minutes-text"}


def test_minutes_stage_keeps_roster_when_stored_read_fails_and_later_episode_runs(monkeypatch):
    import citypods.http as http
    import citypods.stages as stages

    monkeypatch.setattr(http, "make_session", lambda: object())
    stored = {}
    monkeypatch.setattr(
        stages,
        "_store_document",
        lambda ctx, src, uid, kind, payload, mime: (
            stored.update({kind: payload}) or f"https://cdn/{kind}"
        ),
    )
    first = _archived_minutes_episode()
    second = _archived_minutes_episode()
    second.uid = "uid-second"
    for ep in (first, second):
        ep.minutes_text_url = ep.links["minutes"]
        ep.minutes_votes_url = "https://cdn/old-votes"
        ep.minutes_roster_url = "https://cdn/old-roster"

    def fake_stored(_ctx, ep, *, expected_url=None):
        if ep.uid == first.uid:
            raise RuntimeError("storage read failed")
        return "PRESENT: Mayor Ann Lee, Bob Roe", 1, "native"

    monkeypatch.setattr(stages, "_stored_minutes", fake_stored)
    ctx = StageContext(
        storage=object(), ffmpeg=None, max_kbps=96, dry_run=False, stop=lambda: False
    )
    stats = stages.MinutesTextStage().process(None, _city(), [first, second], ctx)
    assert stats.ran == 1 and len(stats.errors) == 1
    assert first.minutes_roster == [{"name": "Wrong Person", "status": "present"}]
    assert first.minutes_roster_status == "parsed@4"
    assert [row["name"] for row in second.minutes_roster] == ["Ann Lee", "Bob Roe"]
    assert set(stored) == {"minutes-votes", "minutes-roster", "minutes-text"}


def test_minutes_stage_archive_reparse_respects_the_run_budget(monkeypatch):
    import citypods.stages as stages

    ctx = StageContext(
        storage=_MinutesTextStorage(_minutes_payload("PRESENT: Mayor Ann Lee")),
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        stop=lambda: True,
    )
    ep = _archived_minutes_episode()
    monkeypatch.setattr(stages, "_materialize_set", lambda *a, **k: [])
    monkeypatch.setattr(stages, "_stored_minutes", lambda *a, **k: pytest.fail("over budget"))
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    assert stats.skipped == 1 and "wall-clock-budget" in stats.defer_reasons
    assert ep.minutes_roster_status == "parsed@4"


@pytest.mark.parametrize("enabled", [False, True])
def test_agenda_stage_reference_overlay_is_opt_in(tmp_path, monkeypatch, enabled):
    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    ep = _ep("g1")
    ep.links = {"agenda": "https://example.test/agenda.pdf"}
    ep.source_chapters = [{"start": 1, "title": "Item 3A"}]
    ep.reference_chapter_overlays = {"old": "stale title"}
    before = [dict(ch) for ch in ep.source_chapters]
    monkeypatch.setattr(http, "fetch_document_bytes", lambda *args, **kwargs: (b"agenda", "txt"))
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    monkeypatch.setattr(
        agenda_text,
        "assess_agenda_document",
        lambda *args, **kwargs: (
            AgendaTextAssessment(
                "3. Business\na. Election of Officers",
                kwargs["source_url"],
                "txt",
                "native",
                "accepted",
                "agenda",
                "complete",
            ),
            [],
        ),
    )
    monkeypatch.setattr(stages, "_store_document", lambda *args, **kwargs: "https://cdn/agenda")
    ctx = _ctx(tmp_path)
    ctx.reference_chapter_overlays_enabled = enabled
    AgendaTextStage().process(None, _city(), [ep], ctx)
    assert bool(ep.reference_chapter_overlays) is enabled
    assert ep.source_chapters == before


def test_agenda_stage_withdrawal_clears_reference_overlays(tmp_path, monkeypatch):
    import hashlib

    import citypods.agenda_text as agenda_text
    import citypods.http as http
    import citypods.stages as stages

    ep = _ep("g1")
    url = "https://example.test/agenda.pdf"
    ep.links = {"agenda": url, "agenda_text_artifact_key": "old-key"}
    ep.agenda_text_url = url
    ep.agenda_text_quality = {
        "status": "accepted",
        "source_url": url,
        "document_hash": hashlib.sha256(b"shell").hexdigest(),
    }
    ep.reference_chapter_overlays = {"ch": "Item 1 · Old agenda"}
    monkeypatch.setattr(http, "fetch_document_bytes", lambda *args, **kwargs: (b"shell", "pdf"))
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, value: value)
    monkeypatch.setattr(
        agenda_text,
        "assess_agenda_document",
        lambda *args, **kwargs: (
            AgendaTextAssessment("", url, "pdf", "none", "rejected", "unknown", "ambiguous"),
            [],
        ),
    )
    AgendaTextStage().process(None, _city(), [ep], _ctx(tmp_path))
    assert not ep.reference_chapter_overlays
    assert "agenda_text_artifact_key" not in ep.links


def _run_minutes_stage_http_miss(
    monkeypatch, status, *, attempts, miss=0, dead_url=None, minutes_url="https://a.example/m"
):
    import requests

    import citypods.http as http
    import citypods.stages as stages

    def boom(*a, **k):
        resp = requests.Response()
        resp.status_code = status
        raise requests.HTTPError(f"{status} Client Error", response=resp)

    monkeypatch.setattr(http, "make_session", lambda: object())
    monkeypatch.setattr(http, "fetch_document_bytes", boom)
    monkeypatch.setattr(stages, "_validated_document_url", lambda city, url: url)
    ctx = StageContext(
        storage=object(), ffmpeg=None, max_kbps=96, dry_run=False, stop=lambda: False
    )
    ep = _ep("m1")
    ep.links = {"minutes": minutes_url}
    ep.minutes_text_attempts = attempts
    ep.minutes_text_dead_url = dead_url
    if miss:
        ep.minutes_text_miss = {"url": minutes_url, "count": miss}
    ep.minutes_text_last_attempt = "2020-01-01T00:00:00+00:00"  # long past: not in backoff
    stats = stages.MinutesTextStage().process(None, _city(), [ep], ctx)
    return stats, ep


def test_minutes_link_that_keeps_404ing_becomes_a_terminal_dead_link(monkeypatch):
    stats, ep = _run_minutes_stage_http_miss(monkeypatch, 404, attempts=2, miss=2)
    assert ep.minutes_text_dead_url == "https://a.example/m"
    assert stats.errors == [] and stats.quality_counts.get("minutes-link-dead") == 1
    # Next run: terminal -- no fetch, so the attempt counter does not move.
    stats, ep = _run_minutes_stage_http_miss(
        monkeypatch, 404, attempts=3, dead_url="https://a.example/m"
    )
    assert ep.minutes_text_attempts == 3 and stats.quality_counts["minutes-link-dead"] == 1
    # A different URL is retried immediately.
    _, ep = _run_minutes_stage_http_miss(
        monkeypatch, 503, attempts=1, dead_url="https://a.example/old"
    )
    assert ep.minutes_text_attempts == 2


def test_early_404_and_server_errors_are_not_declared_dead(monkeypatch):
    _, ep = _run_minutes_stage_http_miss(monkeypatch, 404, attempts=0)
    assert ep.minutes_text_dead_url is None and ep.minutes_text_attempts == 1
    _, ep = _run_minutes_stage_http_miss(monkeypatch, 503, attempts=5, miss=2)
    assert ep.minutes_text_dead_url is None and ep.minutes_text_miss == {}
    # Timeouts earlier do not count: attempts is high but only one 404 was seen.
    _, ep = _run_minutes_stage_http_miss(monkeypatch, 404, attempts=2)
    assert ep.minutes_text_dead_url is None and ep.minutes_text_miss["count"] == 1


def test_dead_minutes_marker_survives_a_record_round_trip_and_gates_the_fetch(monkeypatch):
    from citypods.records import episode_to_record, record_to_episode

    ep = _ep("m1")
    ep.links = {"minutes": "https://a.example/m"}
    ep.minutes_text_attempts = 3
    ep.minutes_text_dead_url = "https://a.example/m"
    assert record_to_episode(episode_to_record(ep)).minutes_text_dead_url == "https://a.example/m"


def test_timeline_repair_flag_dirties_timeline_and_audio_stages_once_per_cohort():
    """A persisted repair flag must reach TimelineStage/AudioStage (it was never consumed)."""
    from citypods.integrity import set_timeline_audio_integrity
    from citypods.stages import AudioStage, TimelineStage

    city = _city()
    episode = _ep("repair")
    healthy = {
        name: stage_input_fingerprint(name, episode, city)
        for name in ("timeline", "audio", "links")
    }
    set_timeline_audio_integrity(
        episode,
        {
            "status": "rendered-duration-mismatch",
            "repair": ["timeline-replan", "audio-rematerialize"],
            "repair_cohort": "issue-1-20260101",
        },
    )
    flagged = {name: stage_input_fingerprint(name, episode, city) for name in healthy}
    assert flagged["timeline"] != healthy["timeline"]
    assert flagged["audio"] != healthy["audio"]
    assert flagged["links"] == healthy["links"]

    for stage in (TimelineStage, AudioStage):
        name = stage.name
        episode.stage_completion[name] = {
            "state": "complete",
            "version": stage.version,
            "input_fingerprint": healthy[name],
            "output": None,
        }
    assert stage_is_dirty(TimelineStage(), episode, city)

    # Once processed under this cohort the stage is clean again; a new cohort re-dirties it.
    episode.stage_completion["timeline"]["input_fingerprint"] = flagged["timeline"]
    assert not stage_is_dirty(TimelineStage(), episode, city)
    set_timeline_audio_integrity(episode, {"repair_cohort": "issue-2-20260102"})
    assert stage_is_dirty(TimelineStage(), episode, city)


# ---------------------------------------------------------------------------------------------
# review/76: engine artifacts in the private store (adopt, fall back, write after compute)
# ---------------------------------------------------------------------------------------------
def _read_local(storage, key: str) -> str:
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "object"
        assert storage.get_file(key, path)
        return path.read_text()


def _private_ctx(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.private_storage = LocalStorage(root=tmp_path / "private", url_prefix="private://x")
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    return ctx


def _engine_keys_for(city, ep, engine):
    from citypods.diarize import DEFAULT_DIARIZE_MODEL, DEFAULT_EMBEDDING_MODEL
    from citypods.records import source_key
    from citypods.stages import _diarize_engine_keys

    return _diarize_engine_keys(
        ep,
        source_key(city),
        ep.uid or ep.guid,
        DEFAULT_DIARIZE_MODEL,
        DEFAULT_EMBEDDING_MODEL,
        engine,
    )


def _stored_engine_artifact(ctx, city, ep, engine="tpu-jax"):
    from citypods.diarize import DEFAULT_DIARIZE_MODEL, DEFAULT_EMBEDDING_MODEL
    from citypods.diarize_engine import build_engine_artifact, engine_recipe
    from citypods.diarize_store import EngineStore

    recipe = engine_recipe(
        model=DEFAULT_DIARIZE_MODEL,
        embedding_model=DEFAULT_EMBEDDING_MODEL,
        threshold=1.05,
        engine=engine,
    )
    turns = [
        {"start": 0.0, "end": 2.0, "cluster": "0", "overlap": False, "embedding": [0.1, 0.2]},
        {"start": 2.0, "end": 4.0, "cluster": "1", "overlap": False, "embedding": [0.3, 0.4]},
    ]
    keys = _engine_keys_for(city, ep, engine)
    EngineStore(ctx.private_storage).put(keys, build_engine_artifact(turns, recipe=recipe), None)
    return keys


def test_native_diarize_adopts_a_stored_engine_artifact_without_computing(tmp_path, monkeypatch):
    import json

    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod

    city = _pilot_city()
    ctx = _private_ctx(tmp_path)
    ep = _diarize_episode(ctx, tmp_path, "adopt", seconds=120.0)
    _stored_engine_artifact(ctx, city, ep)

    def _must_not_compute(*_a, **_k):
        raise AssertionError("an engine artifact exists: nothing may be computed")

    monkeypatch.setattr(diarize_mod, "run_diarize_job", _must_not_compute)
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 1
    assert ep.speakers_synced is True and ep.speakers_error is None
    assert ep.speakers_source == "native"
    assert ep.speakers_pipeline_version == stages_mod.DIARIZE_PIPELINE_VERSION
    published = _read_local(ctx.storage, ep.speakers_key)
    payload = json.loads(published)
    assert [t["cluster"] for t in payload["turns"]] == ["0", "1"]
    assert all("embedding" not in t for t in payload["turns"])  # voiceprints never go public
    assert payload["turns"][0]["transcript_word_count"] == 1  # the join ran on the stored turns
    assert payload["engine"] == "tpu-jax"


def test_a_private_write_failure_defers_adoption_without_recomputing(tmp_path, monkeypatch):
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod

    city = _pilot_city()
    ctx = _private_ctx(tmp_path)
    ep = _diarize_episode(ctx, tmp_path, "adopt-outage", seconds=120.0)
    _stored_engine_artifact(ctx, city, ep)

    def _outage(*_a, **_k):
        raise StorageReadUnavailable("private bucket down")

    def _must_not_compute(*_a, **_k):
        raise AssertionError("the artifact is good: nothing may be computed")

    monkeypatch.setattr(ctx.speaker_store, "save_meeting", _outage)
    monkeypatch.setattr(diarize_mod, "run_diarize_job", _must_not_compute)
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 0
    assert not ep.speakers_synced


def test_native_diarize_adopts_from_record_diarization_without_head_lookup(tmp_path, monkeypatch):
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.diarize_engine import engine_block

    city = _pilot_city()
    ctx = _private_ctx(tmp_path)
    ep = _diarize_episode(ctx, tmp_path, "rec-adopt", seconds=120.0)
    keys = _stored_engine_artifact(ctx, city, ep)
    ep.diarization = engine_block(
        keys,
        spec="spec-1",
        engine="tpu-jax",
        pipeline_version=stages_mod.DIARIZE_PIPELINE_VERSION,
        embedding_ver="1",
        at="2026-12-18T00:00:00+00:00",
        has_sidecar=False,
    )

    exists_calls: list[str] = []
    real_exists = ctx.private_storage.exists

    def _counting_exists(key):
        exists_calls.append(key)
        return real_exists(key)

    def _must_not_compute(*_a, **_k):
        raise AssertionError("an engine artifact exists: nothing may be computed")

    monkeypatch.setattr(ctx.private_storage, "exists", _counting_exists)
    monkeypatch.setattr(diarize_mod, "run_diarize_job", _must_not_compute)
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    stage = NativeDiarizeStage()
    candidates = stage._collect_candidates(
        city,
        [ep],
        ctx,
        stages_mod.StageStats(stage.name),
        model="m",
        embedding_model="e",
        config=ctx.speaker_config,
        canonical_city_slug=city.slug,
    )
    assert len(candidates) == 1 and candidates[0].adopt.artifact == keys.artifact
    assert exists_calls == []  # zero HEAD lookups during candidate collection

    stats = stage.process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 1
    assert ep.speakers_synced is True and ep.speakers_error is None


def test_native_diarize_falls_back_to_computing_when_the_engine_artifact_is_corrupt(
    tmp_path, monkeypatch
):
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.diarize import DiarizeArtifacts

    city = _pilot_city()
    ctx = _private_ctx(tmp_path)
    ep = _diarize_episode(ctx, tmp_path, "corrupt", seconds=120.0)
    keys = _engine_keys_for(city, ep, "tpu-jax")
    ctx.private_storage.put_file(
        keys.artifact, _write_temp(tmp_path, "bad.json", b'{"schema": 99}'), "application/json"
    )
    calls = []

    def _fake_job(audio_path, **_kwargs):
        calls.append(audio_path)
        return DiarizeArtifacts(
            turns=[{"start": 0.0, "end": 1.0, "cluster": "0", "overlap": False}],
            clusters=[{"cluster": "0", "turn_count": 1}],
            engine="sherpa-onnx",
            model="m",
        )

    monkeypatch.setattr(diarize_mod, "run_diarize_job", _fake_job)
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert len(calls) == 1 and stats.ran == 1 and ep.speakers_synced is True


def test_native_diarize_writes_its_engine_artifact_before_the_transcript_join(
    tmp_path, monkeypatch
):
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.diarize import DiarizeArtifacts
    from citypods.diarize_store import EngineStore

    city = _pilot_city()
    ctx = _private_ctx(tmp_path)
    ep = _diarize_episode(ctx, tmp_path, "write", seconds=120.0)

    def _fake_job(audio_path, **_kwargs):
        return DiarizeArtifacts(
            turns=[
                {"start": 0.0, "end": 1.0, "cluster": "0", "overlap": False, "embedding": [1.0]}
            ],
            clusters=[{"cluster": "0", "turn_count": 1}],
            engine="sherpa-onnx",
            model="m",
        )

    monkeypatch.setattr(diarize_mod, "run_diarize_job", _fake_job)
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    stored = EngineStore(ctx.private_storage).get(_engine_keys_for(city, ep, "sherpa-onnx"))
    assert stored is not None and stored.engine == "sherpa-onnx"
    assert stored.turns[0]["embedding"] == [1.0]  # the private artifact keeps the voiceprint
    assert "transcript_text_hash" not in stored.turns[0]  # and none of the transcript join


def test_native_diarize_without_a_private_store_computes_exactly_as_before(tmp_path, monkeypatch):
    import citypods.diarize as diarize_mod
    import citypods.stages as stages_mod
    from citypods.diarize import DiarizeArtifacts

    city = _pilot_city()
    ctx = _ctx(tmp_path)  # private_storage is None
    ctx.speaker_config = _pilot_speaker_config(workers=1)
    ep = _diarize_episode(ctx, tmp_path, "plain", seconds=120.0)
    assert ctx.private_storage is None

    monkeypatch.setattr(
        diarize_mod,
        "run_diarize_job",
        lambda *_a, **_k: DiarizeArtifacts(
            turns=[{"start": 0.0, "end": 1.0, "cluster": "0", "overlap": False}],
            clusters=[{"cluster": "0", "turn_count": 1}],
            engine="sherpa-onnx",
            model="m",
        ),
    )
    monkeypatch.setattr(
        stages_mod, "_diarize_executor", lambda workers: stages_mod._InlineExecutor()
    )
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 1 and ep.speakers_synced is True


@pytest.mark.parametrize("code", ["deferred", "concat-fetch", "concat-probe:s4", "concat-cache:s0"])
def test_a_completed_timeline_marker_does_not_hide_a_multi_part_failure(code):
    """A marker stamped before the meeting failed left the concat planner never running (#2781)."""
    city = _city()
    episode = _ep("one")
    stage = TimelineStage()
    _mark_stage_complete(stage, [episode], city, StageStats("timeline"))
    assert not stage_is_dirty(stage, episode, city)
    episode.materialize_error = code
    assert stage_is_dirty(stage, episode, city)


def test_an_old_single_source_timeline_does_not_hide_a_multi_part_meeting():
    episode = _ep("one")
    episode.materialize_error = "deferred"
    episode.sources = [
        SourceMedia(
            id="s0", provider="swagit", ref="x", media_kind="hls", duration=None, watch_url=None
        )
    ]
    assert _is_unplanned_multi_part(episode)
    episode.sources = episode.sources * 2
    assert not _is_unplanned_multi_part(episode)


@pytest.mark.parametrize(
    ("code", "replans"), [("corrupt-segment", True), ("ffmpeg-error", True), ("memory", False)]
)
def test_a_failed_multi_part_render_is_replanned(code, replans):
    episode = _ep("one")
    part = SourceMedia(
        id="s0", provider="swagit", ref="x", media_kind="direct", duration=1.0, watch_url=None
    )
    episode.sources = [part, part]
    episode.materialize_error = code
    assert _needs_part_replan(episode) is replans


def test_diarize_defers_a_meeting_larger_than_the_whole_memory_ceiling(capsys):
    """A 15h meeting was claimed first on every run and killed the runner each time (2026-12-29)."""
    from citypods.resources import MemoryReservation
    from citypods.stages import StageStats, _defer_oversized_diarize

    ctx = StageContext(
        storage=None,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        diarize_memory_reservation=MemoryReservation(budget_bytes=10 * 1024**3),
    )
    stats = StageStats("native_diarize")

    kept = _defer_oversized_diarize(
        [_bare_candidate("huge", 54000.0), _bare_candidate("large", 30000.0)], ctx, stats
    )

    assert [c.uid for c in kept] == ["large"]
    assert stats.defer_reasons == {"exceeds-memory-ceiling": 1}
    assert "::warning title=Diarization skipped" in capsys.readouterr().out


@pytest.mark.parametrize("private_store", [True, False])
def test_native_diarize_never_computes_when_stage_compute_is_off(
    tmp_path, monkeypatch, private_store
):
    import citypods.diarize as diarize_mod

    city = _pilot_city()
    ctx = _private_ctx(tmp_path)
    ctx.speaker_config["stage_compute_enabled"] = False
    if not private_store:
        ctx.private_storage = None
    ep = _diarize_episode(ctx, tmp_path, "waiting", seconds=120.0)

    def _must_not_compute(*_a, **_k):
        raise AssertionError("the stage must wait for a pull worker")

    monkeypatch.setattr(diarize_mod, "run_diarize_job", _must_not_compute)
    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 0
    assert not stats.errors
    assert ep.speakers_key is None


def test_native_diarize_still_adopts_when_stage_compute_is_off(tmp_path, monkeypatch):
    import citypods.stages as stages_mod

    city = _pilot_city()
    ctx = _private_ctx(tmp_path)
    ctx.speaker_config["stage_compute_enabled"] = False
    ep = _diarize_episode(ctx, tmp_path, "adopt-only", seconds=120.0)
    _stored_engine_artifact(ctx, city, ep)
    _stub_diarize_io(monkeypatch, tmp_path)

    stats = NativeDiarizeStage().process(FakeProvider(), city, [ep], ctx)

    assert stats.ran == 1
    assert ep.speakers_pipeline_version == stages_mod.DIARIZE_PIPELINE_VERSION


def test_repo_config_keeps_the_sherpa_stage_from_computing():
    from citypods.config import load_site_config

    speakers = load_site_config("config/site_config.yml")["speakers"]
    assert speakers["diarize_work_enabled"] is True
    assert speakers["stage_compute_enabled"] is False
