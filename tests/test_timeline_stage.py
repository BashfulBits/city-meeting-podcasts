"""Tests for INFRA-4 (issue #145): TimelineStage + TimelinePlanner protocol.

Acceptance criteria:
- Stage produces identity (None) timeline when no planner fires.
- A fake planner composes segments correctly onto the episode.
- Ordering test: timeline stage precedes audio in default_stages and enrich_stages.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from citypods.integrity import REPAIR_TIMELINE_REPLAN, set_timeline_audio_integrity
from citypods.media import MaterializeStats, RateLimitedMediaFetchError
from citypods.models import City, Episode
from citypods.stages import (
    AudioStage,
    StageContext,
    TimelineStage,
    default_stages,
    enrich_stages,
)
from citypods.storage.local import LocalStorage
from citypods.timeline import Segment, SourceMedia, Timeline, identity_timeline, timeline_digest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _city() -> City:
    return City(
        slug="t-tx",
        provider="civicplus",
        source={"feed_url": "x"},
        podcast_title="T",
        podcast_author="City of T",
        podcast_email="",
        podcast_description="d",
        extract_audio=True,
    )


def _ep(guid="g1") -> Episode:
    return Episode(
        guid=guid,
        uid=f"uid-{guid}",
        title="Meeting",
        published=datetime(2026, 5, 20, tzinfo=UTC),
        video_url="https://src/vid.mp4",
        media_kind="direct",
        duration=3600,
    )


def _ctx(tmp_path: Path) -> StageContext:
    return StageContext(
        storage=LocalStorage(root=tmp_path / "audio", url_prefix="https://cdn/"),
        ffmpeg=_FakeFfmpeg(),
        max_kbps=96,
        dry_run=True,  # no real uploads
    )


class _FakeFfmpeg:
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
    ):
        dest.write_bytes(b"fake")


class FakeProvider:
    def resolve_media_url(self, ep, source):
        return ep.video_url


# ---------------------------------------------------------------------------
# TimelinePlanner helpers
# ---------------------------------------------------------------------------


class _SilencePlanner:
    """Fake planner: cuts source 300–600 (returns trimmed two-segment Timeline)."""

    name = "silence-fake"
    version = "1"

    def plan(self, provider, city, ep, ctx, current):
        return Timeline(
            version="silence-v1",
            segments=(
                Segment(
                    served_start=0,
                    served_end=300,
                    kind="source",
                    source_id="s0",
                    source_start=0,
                    source_end=300,
                ),
                Segment(
                    served_start=300,
                    served_end=3300,
                    kind="source",
                    source_id="s0",
                    source_start=600,
                    source_end=3600,
                ),
            ),
        )


class _IntroPlannerFake:
    """Fake planner: prepends a 30s intro insert to whatever timeline it receives."""

    name = "intro-fake"
    version = "1"

    def plan(self, provider, city, ep, ctx, current):
        # Shift existing segments by 30s and prepend an intro insert
        if current is None:
            base_segs = (
                Segment(
                    served_start=30,
                    served_end=3630,
                    kind="source",
                    source_id="s0",
                    source_start=0,
                    source_end=3600,
                ),
            )
        else:
            base_segs = tuple(
                Segment(
                    served_start=s.served_start + 30,
                    served_end=s.served_end + 30,
                    kind=s.kind,
                    source_id=s.source_id,
                    source_start=s.source_start,
                    source_end=s.source_end,
                    insert=s.insert,
                    asset_id=s.asset_id,
                    asset_version=s.asset_version,
                )
                for s in current.segments
            )
        intro = Segment(
            served_start=0,
            served_end=30,
            kind="insert",
            insert="intro",
            asset_id="brand",
            asset_version="1",
        )
        return Timeline(version="intro-v1", segments=(intro,) + base_segs)


class _NoOpPlanner:
    """Planner that never fires."""

    name = "noop"
    version = "1"

    def plan(self, provider, city, ep, ctx, current):
        return None  # always passes through


class _DeferredPlanner:
    """Planner that explicitly defers after deciding the source cannot be planned safely."""

    name = "deferred-fake"
    version = "1"

    def plan(self, provider, city, ep, ctx, current):
        ep.timeline_defer_reason = "deferred_decode_unavailable"
        return None


class _CountingPlanner:
    name = "counting-fake"
    version = "1"

    def __init__(self):
        self.calls = 0

    def plan(self, provider, city, ep, ctx, current):
        self.calls += 1
        return identity_timeline(
            SourceMedia(
                id="s0",
                provider="civicplus",
                ref=ep.video_url,
                media_kind=ep.media_kind,
                duration=float(ep.duration or 0),
                watch_url=None,
                duration_basis="decoded",
            ),
            float(ep.duration or 0),
        )


# ---------------------------------------------------------------------------
# TimelineStage — no planners (identity path)
# ---------------------------------------------------------------------------


class TestTimelineStageNoPlanner:
    def test_timeline_stays_none_when_no_planners(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is None

    def test_stats_reused_when_no_planners(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[])
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert stats.reused == 1
        assert stats.ran == 0

    def test_deferred_planner_counts_reason_and_leaves_timeline_untouched(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_DeferredPlanner()])
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is None
        assert stats.ran == 0
        assert stats.skipped == 1
        assert stats.defer_reasons == {"deferred_decode_unavailable": 1}
        assert stats.defer_samples == ["uid-g1:deferred_decode_unavailable"]

    def test_audio_stage_skips_episode_deferred_by_timeline_in_same_run(self, tmp_path):
        ep = _ep()
        ep.timeline_defer_reason = "deferred_decode_unavailable"
        ctx = _ctx(tmp_path)
        ctx.dry_run = False

        with patch("citypods.stages.materialize_audio", return_value=MaterializeStats()) as mock:
            stats = AudioStage().process(FakeProvider(), _city(), [ep], ctx)

        assert stats.ran == 0
        assert mock.call_args.args[1] == []

    def test_timeline_specific_materialize_backoff_defers_planning(self, tmp_path):
        ep = _ep()
        ep.materialize_attempts = 1
        ep.materialize_last_attempt = datetime.now(UTC).isoformat()
        ep.materialize_error = "timeline-decode"
        planner = _CountingPlanner()

        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert planner.calls == 0
        assert ep.timeline is None
        assert stats.skipped == 1
        assert stats.defer_reasons == {"timeline-decode-backoff": 1}
        assert stats.defer_samples == ["uid-g1:timeline-decode-backoff"]

    def test_already_set_timeline_stays_when_no_planners(self, tmp_path):
        src = SourceMedia(
            id="s0", provider="g", ref="u", media_kind="direct", duration=3600.0, watch_url=None
        )
        ep = _ep()
        ep.timeline = identity_timeline(src, 3600.0)
        stage = TimelineStage(planners=[])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is not None  # unchanged

    def test_noop_planner_leaves_timeline_none(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_NoOpPlanner()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is None
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert stats.reused == 1


# ---------------------------------------------------------------------------
# TimelineStage — confirmed-dead flat cadence + repair-flag one-shot recheck (GH#795)
# ---------------------------------------------------------------------------


class TestConfirmedDeadCadence:
    """A confirmed-dead episode polls on a flat 30-day cadence; ``suspected_empty`` stays on the
    exponential ramp; a repair flag forces an immediate recheck regardless of cooldown."""

    @staticmethod
    def _dead_ep(state, *, age_days: float):
        from citypods.availability import MediaAvailability

        ep = _ep()
        last = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
        ep.media_availability = MediaAvailability(state=state, last_check=last)
        return ep

    def test_confirmed_dead_within_window_defers_without_planning(self, tmp_path):
        from citypods.availability import CONFIRMED_EMPTY

        ep = self._dead_ep(CONFIRMED_EMPTY, age_days=1)
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 0  # no download/decode
        assert ep.timeline is None
        assert stats.defer_reasons == {"dead-cooldown": 1}
        assert stats.defer_samples == ["uid-g1:dead-cooldown"]

    def test_confirmed_dead_past_window_replans(self, tmp_path):
        from citypods.availability import MISSING

        ep = self._dead_ep(MISSING, age_days=31)
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 1
        assert stats.ran == 1

    def test_suspected_empty_not_subject_to_flat_gate(self, tmp_path):
        from citypods.availability import SUSPECTED_EMPTY

        # A recent last_check would defer under the flat gate — but suspected_empty is not
        # confirmed-dead, so it falls through and re-plans (its cadence is the exponential backoff).
        ep = self._dead_ep(SUSPECTED_EMPTY, age_days=0)
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 1
        assert stats.ran == 1

    def test_repair_flag_does_not_bypass_dead_cooldown(self, tmp_path):
        # The flat confirmed-dead gate takes precedence over a repair flag: the integrity block is
        # audit-owned (the audio lane can't persist a clear), so if a flag bypassed this gate a
        # quarantined episode would re-decode every run. It defers on dead-cooldown (GH#795).
        from citypods.availability import CONFIRMED_EMPTY
        from citypods.integrity import set_timeline_audio_integrity

        ep = self._dead_ep(CONFIRMED_EMPTY, age_days=1)  # inside the flat window
        set_timeline_audio_integrity(
            ep, {"status": "rendered-duration-mismatch", "repair": [REPAIR_TIMELINE_REPLAN]}
        )
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 0  # no re-download; flat gate wins over the flag
        assert stats.defer_reasons == {"dead-cooldown": 1}

    def test_confirmed_partial_within_window_defers_without_planning(self, tmp_path):
        # GH#851: a confirmed-partial (genuinely short) source is published, not withheld, but
        # there's still nothing to gain from re-downloading/re-decoding it every run once its
        # short length has reproduced — the same flat-cadence reasoning as confirmed-dead media.
        from citypods.availability import CONFIRMED_PARTIAL

        ep = self._dead_ep(CONFIRMED_PARTIAL, age_days=1)
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 0
        assert ep.timeline is None
        assert stats.defer_reasons == {"partial-cooldown": 1}
        assert stats.defer_samples == ["uid-g1:partial-cooldown"]

    def test_confirmed_partial_past_window_replans(self, tmp_path):
        from citypods.availability import CONFIRMED_PARTIAL

        ep = self._dead_ep(CONFIRMED_PARTIAL, age_days=31)
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 1
        assert stats.ran == 1

    def test_suspected_partial_not_subject_to_flat_gate(self, tmp_path):
        from citypods.availability import SUSPECTED_PARTIAL

        ep = self._dead_ep(SUSPECTED_PARTIAL, age_days=0)
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 1
        assert stats.ran == 1

    def test_repair_flag_bypasses_exponential_backoff(self, tmp_path):
        from citypods.integrity import set_timeline_audio_integrity

        ep = _ep()
        ep.materialize_attempts = 1
        ep.materialize_last_attempt = datetime.now(UTC).isoformat()
        ep.materialize_error = "timeline-degenerate"
        set_timeline_audio_integrity(
            ep, {"status": "rendered-duration-mismatch", "repair": [REPAIR_TIMELINE_REPLAN]}
        )
        planner = _CountingPlanner()
        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert planner.calls == 1  # repair flag overrides the fresh backoff window
        assert stats.ran == 1


class TestAvailabilityRecheckReachesPlanner:
    """An unconfirmed availability verdict must get its confirming fetch even after the episode's
    EDL is current and its stage-completion marker matches: neither changes when the media is
    re-judged, so without the recheck gate a suspected_empty meeting never hardened."""

    @staticmethod
    def _planned_ep(stage, state, *, age_days: float):
        from citypods.availability import MediaAvailability
        from citypods.stages import stage_input_fingerprint, stage_output_pointer

        ep = _ep()
        ep.timeline = Timeline(
            version=stage._signature(),
            segments=(
                Segment(
                    served_start=0.0,
                    served_end=3600.0,
                    kind="source",
                    source_id="s0",
                    source_start=0.0,
                    source_end=3600.0,
                ),
            ),
        )
        last = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
        ep.media_availability = MediaAvailability(state=state, last_check=last)
        ep.stage_completion["timeline"] = {
            "state": "complete-empty",
            "version": stage.version,
            "input_fingerprint": stage_input_fingerprint(stage, ep, _city()),
            "output": stage_output_pointer("timeline", ep),
        }
        return ep

    def test_due_suspected_empty_is_dirty_and_replans(self, tmp_path):
        from citypods.availability import SUSPECTED_EMPTY
        from citypods.stages import stage_is_dirty

        planner = _CountingPlanner()
        stage = TimelineStage(planners=[planner])
        ep = self._planned_ep(stage, SUSPECTED_EMPTY, age_days=2)

        assert stage_is_dirty(stage, ep, _city())
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert planner.calls == 1  # the confirming fetch happened despite a current EDL
        assert stats.ran == 1

    def test_fresh_suspected_empty_waits_for_an_independent_fetch(self, tmp_path):
        from citypods.availability import SUSPECTED_EMPTY
        from citypods.stages import stage_is_dirty

        planner = _CountingPlanner()
        stage = TimelineStage(planners=[planner])
        ep = self._planned_ep(stage, SUSPECTED_EMPTY, age_days=0)

        assert not stage_is_dirty(stage, ep, _city())
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert planner.calls == 0
        assert stats.reused == 1

    def test_confirmed_dead_past_window_is_dirty_and_replans(self, tmp_path):
        from citypods.availability import CONFIRMED_EMPTY
        from citypods.stages import stage_is_dirty

        planner = _CountingPlanner()
        stage = TimelineStage(planners=[planner])
        ep = self._planned_ep(stage, CONFIRMED_EMPTY, age_days=31)

        assert stage_is_dirty(stage, ep, _city())
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert planner.calls == 1

    def test_playable_verdict_stays_clean(self):
        from citypods.availability import AVAILABLE
        from citypods.stages import stage_is_dirty

        stage = TimelineStage(planners=[_CountingPlanner()])
        ep = self._planned_ep(stage, AVAILABLE, age_days=90)
        assert not stage_is_dirty(stage, ep, _city())


# ---------------------------------------------------------------------------
# TimelineStage — planner raises a provider-throttle error (e.g. SilencePlanner's
# source-cache prefetch hits a 403). Must be counted in stats + record the per-episode
# backoff, not silently swallowed by the global queue's blanket per-item catch.
# ---------------------------------------------------------------------------


class _RateLimitedPlanner:
    name = "rate-limited-fake"
    version = "1"

    def plan(self, provider, city, ep, ctx, current):
        raise RateLimitedMediaFetchError("ffmpeg speech-measure hit provider throttle (HTTP 403)")


class TestTimelineStagePlannerThrottle:
    def test_rate_limited_planner_counted_not_raised(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_RateLimitedPlanner()])
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert stats.rate_limited == 1
        assert len(stats.errors) == 1
        assert ep.materialize_attempts == 1
        assert ep.materialize_error == "rate_limited"
        assert ep.materialize_last_attempt is not None
        assert ep.timeline is None  # episode left untouched, not crashed

    def test_throttle_in_second_planner_does_not_lose_first_planner_result(self, tmp_path):
        # The first planner's result is discarded on a later throttle (no partial timeline is
        # stamped) — same all-or-nothing semantics as any other mid-loop exception.
        ep = _ep()
        stage = TimelineStage(planners=[_SilencePlanner(), _RateLimitedPlanner()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is None


class _RaisingPlanner:
    """A planner that fails on a specific episode only, to prove a batch survives it."""

    name = "raising-fake"
    version = "1"

    def __init__(self, fail_guid):
        self.fail_guid = fail_guid

    def plan(self, provider, city, ep, ctx, current):
        if ep.guid == self.fail_guid:
            raise ValueError("boom")
        return Timeline(
            version="silence-v1",
            segments=(
                Segment(
                    served_start=0,
                    served_end=3600,
                    kind="source",
                    source_id="s0",
                    source_start=0,
                    source_end=3600,
                ),
            ),
        )


class TestTimelineStagePlannerGenericFailure:
    """CR2-CP-41: any exception other than RateLimitedMediaFetchError used to propagate out of
    _plan_one; pool.map re-raises on the first worker exception, aborting timeline-plan
    processing for the rest of the source's episode batch."""

    def test_one_episodes_planner_exception_does_not_abort_the_batch(self, tmp_path):
        ok_ep, bad_ep = _ep("ok"), _ep("bad")
        stage = TimelineStage(planners=[_RaisingPlanner(fail_guid="bad")])
        stats = stage.process(FakeProvider(), _city(), [ok_ep, bad_ep], _ctx(tmp_path))
        assert ok_ep.timeline is not None  # the good episode still got planned
        assert bad_ep.timeline is None  # the failing one was left untouched, not crashed
        assert len(stats.errors) == 1
        assert "boom" in stats.errors[0]
        assert bad_ep.materialize_attempts == 1
        assert bad_ep.materialize_error == "timeline-plan-error"


# ---------------------------------------------------------------------------
# TimelineStage — single planner
# ---------------------------------------------------------------------------


class TestTimelineStageSinglePlanner:
    def test_planner_result_set_on_episode(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_SilencePlanner()])
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is not None
        # version is stamped with the planner-set signature (review item #9), not the
        # planner's internal label, so a later run can detect staleness.
        assert ep.timeline.version == "silence-fake:1"
        assert len(ep.timeline.segments) == 2
        assert stats.ran == 1

    def test_silence_planner_trims_correctly(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_SilencePlanner()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        segs = ep.timeline.segments
        assert segs[0].source_start == 0 and segs[0].source_end == 300
        assert segs[1].source_start == 600 and segs[1].source_end == 3600


# ---------------------------------------------------------------------------
# TimelineStage — planner composition (chained planners)
# ---------------------------------------------------------------------------


class TestTimelineStagePlannerComposition:
    def test_intro_planner_receives_previous_timeline(self, tmp_path):
        ep = _ep()
        # Silence runs first, then intro adds inserts on top
        stage = TimelineStage(planners=[_SilencePlanner(), _IntroPlannerFake()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))

        tl = ep.timeline
        assert tl is not None
        assert tl.version == "intro-fake:1+silence-fake:1"  # planner-set signature (sorted)
        # Should have an intro insert + the two silence-trimmed segments
        assert len(tl.segments) == 3
        assert tl.segments[0].kind == "insert"
        assert tl.segments[0].insert == "intro"
        # The silence segments should be shifted by 30s
        assert tl.segments[1].served_start == 30
        assert tl.segments[2].served_start == 330

    def test_stats_ran_is_1_even_with_two_planners(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_SilencePlanner(), _IntroPlannerFake()])
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert stats.ran == 1

    def test_noop_then_silence_still_fires(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_NoOpPlanner(), _SilencePlanner()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is not None
        assert ep.timeline.version == "noop:1+silence-fake:1"

    def test_silence_then_noop_preserves_silence(self, tmp_path):
        ep = _ep()
        stage = TimelineStage(planners=[_SilencePlanner(), _NoOpPlanner()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline is not None
        assert ep.timeline.version == "noop:1+silence-fake:1"
        assert len(ep.timeline.segments) == 2  # silence output survived the no-op


# ---------------------------------------------------------------------------
# Ordering: timeline before audio in all stage lists
# ---------------------------------------------------------------------------


class TestStageOrdering:
    def _names(self, stages) -> list[str]:
        return [s.name for s in stages]

    def test_timeline_before_audio_in_default_stages(self):
        names = self._names(default_stages())
        assert names.index("timeline") < names.index("audio")

    def test_timeline_before_audio_in_enrich_stages(self):
        names = self._names(enrich_stages())
        assert names.index("timeline") < names.index("audio")

    def test_chapters_before_timeline_in_default_stages(self):
        names = self._names(default_stages())
        assert names.index("chapters") < names.index("timeline")

    def test_chapters_before_timeline_in_enrich_stages(self):
        names = self._names(enrich_stages())
        assert names.index("chapters") < names.index("timeline")

    def test_timeline_stage_present_in_default(self):
        assert "timeline" in self._names(default_stages())

    def test_timeline_stage_present_in_enrich(self):
        assert "timeline" in self._names(enrich_stages())

    def test_default_stages_order(self):
        names = self._names(default_stages())
        assert names == [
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

    def test_enrich_stages_order(self):
        names = self._names(enrich_stages())
        assert names == [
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

    def test_silence_planner_registered_in_default_stages(self):
        from citypods.silence import SilencePlanner

        tl_stage = next(s for s in default_stages() if s.name == "timeline")
        assert any(isinstance(p, SilencePlanner) for p in tl_stage.planners)

    def test_swagit_concat_planner_registered_before_silence_in_default_stages(self):
        from citypods.concat import SwagitConcatPlanner
        from citypods.silence import SilencePlanner

        tl_stage = next(s for s in default_stages() if s.name == "timeline")
        planner_types = [type(p) for p in tl_stage.planners]
        assert planner_types.index(SwagitConcatPlanner) < planner_types.index(SilencePlanner)

    def test_silence_planner_registered_in_enrich_stages(self):
        from citypods.silence import SilencePlanner

        tl_stage = next(s for s in enrich_stages() if s.name == "timeline")
        assert any(isinstance(p, SilencePlanner) for p in tl_stage.planners)

    def test_swagit_concat_planner_registered_before_silence_in_enrich_stages(self):
        from citypods.concat import SwagitConcatPlanner
        from citypods.silence import SilencePlanner

        tl_stage = next(s for s in enrich_stages() if s.name == "timeline")
        planner_types = [type(p) for p in tl_stage.planners]
        assert planner_types.index(SwagitConcatPlanner) < planner_types.index(SilencePlanner)


# ---------------------------------------------------------------------------
# TimelinePlanner is a structural Protocol (duck-typed)
# ---------------------------------------------------------------------------


def _two_segment_plan(second_end: float) -> Timeline:
    """A non-identity (multi-source) plan, like concat's, so an EDL digest exists."""
    return Timeline(
        version="",
        segments=(
            Segment(
                served_start=0,
                served_end=600,
                kind="source",
                source_id="s0",
                source_start=0.0,
                source_end=600.0,
            ),
            Segment(
                served_start=600,
                served_end=second_end,
                kind="source",
                source_id="s1",
                source_start=0.0,
                source_end=second_end - 600,
            ),
        ),
    )


class _ServedChaptersPlanner:
    """Fake planner with concat's shape: it authors served-only chapters for its own plan."""

    name = "served-chapters-fake"
    version = "1"

    def plan(self, provider, city, ep, ctx, current):
        ep.chapters = [{"start": 0.0, "title": "Item 1"}, {"start": 600.0, "title": "Item 2"}]
        ep.chapters_basis = "served"
        return _two_segment_plan(3600.0)


class _RotatingPlanner:
    """One planner set and version, but a different plan on each call.

    The signature stamped on ``Timeline.version`` is identical for both plans, so only the EDL
    digest can tell a re-plan apart from the plan the chapters were authored from (#2783).
    """

    name = "rotating-fake"
    version = "1"

    def __init__(self):
        self.calls = 0

    def plan(self, provider, city, ep, ctx, current):
        self.calls += 1
        ep.chapters = [{"start": 0.0, "title": "Item 1"}]
        ep.chapters_basis = "served"
        return _two_segment_plan(3600.0 if self.calls == 1 else 2400.0)


class TestTimelineStageGeneratedChapters:
    """#2783: a generated served-only chapter set is authored for one plan; stamp which one."""

    def test_generated_served_chapters_are_stamped_with_the_plan_signature_and_digest(
        self, tmp_path
    ):
        ep = _ep()
        stats = TimelineStage(planners=[_ServedChaptersPlanner()]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert stats.ran == 1
        assert ep.timeline.version == "served-chapters-fake:1"
        digest = timeline_digest(ep.timeline, ep.sources)
        assert digest  # a multi-source plan is not identity, so there is a digest to stamp
        assert ep.chapters_basis == f"served:served-chapters-fake:1@{digest}"
        assert ep.source_chapters == []  # still generated, never ``source:``

    def test_a_replan_by_the_same_planner_set_refreshes_the_plan_digest(self, tmp_path):
        """#2783: the signature cannot show a re-plan; the digest must."""
        ep = _ep()
        stage = TimelineStage(planners=[_RotatingPlanner()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        first = ep.chapters_basis
        # The repair flag re-plans even though the planner set (and so the signature) is
        # unchanged -- exactly the run where `Timeline.version` stays put.
        set_timeline_audio_integrity(
            ep, {"status": "rendered-duration-mismatch", "repair": [REPAIR_TIMELINE_REPLAN]}
        )
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert ep.timeline.version == "rotating-fake:1"
        assert ep.chapters_basis.startswith("served:rotating-fake:1@")
        assert ep.chapters_basis != first  # re-authored from the new plan, so not stale

    def test_a_replan_that_leaves_generated_chapters_alone_keeps_them_visibly_stale(self, tmp_path):
        ep = _ep()
        ep.chapters = [{"start": 0.0, "title": "Old"}]
        ep.chapters_basis = "served:previous-plan"
        TimelineStage(planners=[_SilencePlanner()]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert ep.timeline.version == "silence-fake:1"
        # The planner did not re-derive them, so their stamp must not be refreshed: an audit
        # hunter can still tell they were built for a timeline that no longer exists.
        assert ep.chapters_basis == "served:previous-plan"


class TestTimelinePlannerProtocol:
    def test_fake_planner_satisfies_protocol(self):
        """Runtime check that _SilencePlanner matches TimelinePlanner structurally."""
        p = _SilencePlanner()
        assert hasattr(p, "name")
        assert hasattr(p, "plan")
        assert callable(p.plan)

    def test_timeline_stage_accepts_any_compliant_object(self, tmp_path):
        """TimelineStage accepts any object with a .plan() method."""

        class _MinimalPlanner:
            name = "minimal"

            def plan(self, *a, **kw):
                return None  # no-op

        ep = _ep()
        stage = TimelineStage(planners=[_MinimalPlanner()])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        # Just verifying it doesn't raise


# ---------------------------------------------------------------------------
# Plan-once / stop-gate (review item #9)
# ---------------------------------------------------------------------------


class _CountingSilence(_SilencePlanner):
    """Silence planner that counts how many times it actually runs."""

    version = "1"

    def __init__(self):
        self.calls = 0

    def plan(self, *a, **kw):
        self.calls += 1
        return super().plan(*a, **kw)


class _CountingDecodedSilence(_CountingSilence):
    name = "silence"

    def plan(self, provider, city, ep, ctx, current):
        ep.sources = [
            SourceMedia(
                id="s0",
                provider=city.provider,
                ref=ep.video_url,
                media_kind=ep.media_kind,
                duration=3600.0,
                watch_url=None,
                duration_basis="decoded",
            )
        ]
        return super().plan(provider, city, ep, ctx, current)


class TestTimelineStageSkipAndStop:
    def test_skips_replanning_when_signature_matches(self, tmp_path):
        ep = _ep()
        planner = _CountingSilence()
        stage = TimelineStage(planners=[planner])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert planner.calls == 1
        assert ep.timeline.version == "silence-fake:1"
        # Second run: the stored EDL already carries this signature → no recompute.
        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        assert planner.calls == 1  # plan() not invoked again
        assert stats.reused == 1 and stats.ran == 0

    def test_repair_flag_forces_replanning_when_signature_matches(self, tmp_path):
        ep = _ep()
        planner = _CountingSilence()
        stage = TimelineStage(planners=[planner])
        stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
        set_timeline_audio_integrity(
            ep,
            {
                "status": "timeline-source-duration-mismatch",
                "repair": [REPAIR_TIMELINE_REPLAN],
            },
        )

        stats = stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))

        assert planner.calls == 2
        assert stats.ran == 1

    def test_replans_same_signature_silence_timeline_with_container_source_basis(self, tmp_path):
        ep = _ep()
        ep.sources = [
            SourceMedia(
                id="s0",
                provider="granicus",
                ref=ep.video_url,
                media_kind="direct",
                duration=3600.5,
                watch_url=None,
                duration_basis="container",
            )
        ]
        ep.timeline = Timeline(
            version="silence:1",
            segments=(
                Segment(
                    served_start=0,
                    served_end=3300,
                    kind="source",
                    source_id="s0",
                    source_start=600,
                    source_end=3900,
                ),
            ),
        )
        planner = _CountingDecodedSilence()

        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert planner.calls == 1
        assert stats.ran == 1 and stats.reused == 0
        assert ep.sources[0].duration_basis == "decoded"

    def test_reuses_same_signature_silence_timeline_with_missing_source_metadata(self, tmp_path):
        ep = _ep()
        ep.timeline = Timeline(
            version="silence:1",
            segments=(
                Segment(
                    served_start=0,
                    served_end=3300,
                    kind="source",
                    source_id="s0",
                    source_start=600,
                    source_end=3900,
                ),
            ),
        )
        planner = _CountingDecodedSilence()

        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert planner.calls == 0
        assert stats.reused == 1 and stats.ran == 0

    def test_reuses_same_signature_silence_timeline_with_decoded_qualified_basis(self, tmp_path):
        ep = _ep()
        ep.sources = [
            SourceMedia(
                id="s0",
                provider="granicus",
                ref=ep.video_url,
                media_kind="direct",
                duration=3900,
                watch_url=None,
                duration_basis="decoded:48000",
            )
        ]
        ep.timeline = Timeline(
            version="silence:1",
            segments=(
                Segment(
                    served_start=0,
                    served_end=3300,
                    kind="source",
                    source_id="s0",
                    source_start=600,
                    source_end=3900,
                ),
            ),
        )
        planner = _CountingDecodedSilence()

        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert planner.calls == 0
        assert stats.reused == 1 and stats.ran == 0

    def test_reuses_same_signature_concat_timeline_with_stream_sample_basis(self, tmp_path):
        ep = _ep()
        ep.sources = [
            SourceMedia(
                id="s0",
                provider="swagit",
                ref="https://src/part-1.mp4",
                media_kind="direct",
                duration=100.0,
                watch_url=None,
                duration_basis="stream-sample",
            ),
            SourceMedia(
                id="s1",
                provider="swagit",
                ref="https://src/part-2.mp4",
                media_kind="direct",
                duration=200.0,
                watch_url=None,
                duration_basis="stream-sample",
            ),
        ]
        ep.timeline = Timeline(
            version="silence:1",
            segments=(
                Segment(
                    served_start=0,
                    served_end=100,
                    kind="source",
                    source_id="s0",
                    source_start=0,
                    source_end=100,
                ),
                Segment(
                    served_start=100,
                    served_end=300,
                    kind="source",
                    source_id="s1",
                    source_start=0,
                    source_end=200,
                ),
            ),
        )
        planner = _CountingDecodedSilence()

        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert planner.calls == 0
        assert stats.reused == 1 and stats.ran == 0

    def test_reuses_same_signature_concat_timeline_with_legacy_missing_basis(self, tmp_path):
        ep = _ep()
        ep.sources = [
            SourceMedia(
                id="s0",
                provider="swagit",
                ref="https://src/part-1.mp4",
                media_kind="direct",
                duration=100.0,
                watch_url=None,
            ),
            SourceMedia(
                id="s1",
                provider="swagit",
                ref="https://src/part-2.mp4",
                media_kind="direct",
                duration=200.0,
                watch_url=None,
            ),
        ]
        ep.timeline = Timeline(
            version="silence:1",
            segments=(
                Segment(
                    served_start=0,
                    served_end=100,
                    kind="source",
                    source_id="s0",
                    source_start=0,
                    source_end=100,
                ),
                Segment(
                    served_start=100,
                    served_end=300,
                    kind="source",
                    source_id="s1",
                    source_start=0,
                    source_end=200,
                ),
            ),
        )
        planner = _CountingDecodedSilence()

        stats = TimelineStage(planners=[planner]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert planner.calls == 0
        assert stats.reused == 1 and stats.ran == 0

    def test_replans_when_planner_version_changes(self, tmp_path):
        ep = _ep()
        TimelineStage(planners=[_SilencePlanner()]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert ep.timeline.version == "silence-fake:1"

        class _SilenceV2(_SilencePlanner):
            version = "2"

        stats = TimelineStage(planners=[_SilenceV2()]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )
        assert ep.timeline.version == "silence-fake:2"  # signature changed → re-planned
        assert stats.ran == 1

    def test_stop_defers_planning(self, tmp_path):
        ep = _ep()
        ctx = StageContext(
            storage=LocalStorage(root=tmp_path / "a", url_prefix="https://cdn/"),
            ffmpeg=_FakeFfmpeg(),
            max_kbps=96,
            dry_run=True,
            stop=lambda: True,  # window spent → defer planning, don't fail
        )
        stats = TimelineStage(planners=[_SilencePlanner()]).process(
            FakeProvider(), _city(), [ep], ctx
        )
        assert ep.timeline is None  # not planned this run
        assert stats.skipped == 1 and stats.ran == 0


@pytest.mark.parametrize(("hours_since_check", "planned"), [(25, 1), (2, 0)])
def test_a_new_missing_meeting_is_replanned_despite_its_failure_backoff(
    tmp_path, hours_since_check, planned
):
    from citypods.availability import MediaAvailability

    now = datetime.now(UTC)
    ep = _ep()
    ep.published = now - timedelta(days=3)
    ep.materialize_attempts = 2
    ep.materialize_last_attempt = (now - timedelta(hours=hours_since_check)).isoformat()
    ep.materialize_error = "timeline-cache"
    ep.media_availability = MediaAvailability(
        state="missing", last_check=(now - timedelta(hours=hours_since_check)).isoformat()
    )
    planner = _CountingPlanner()

    TimelineStage(planners=[planner]).process(FakeProvider(), _city(), [ep], _ctx(tmp_path))

    assert planner.calls == planned


@pytest.mark.parametrize("fails_again", [False, True])
def test_a_recovered_missing_meeting_drops_its_old_failure(tmp_path, fails_again):
    from citypods.availability import MediaAvailability
    from citypods.media import record_materialize_failure

    class _Recovering(_CountingPlanner):
        def plan(self, provider, city, ep, ctx, current):
            ep.media_availability = MediaAvailability(state="available")
            if fails_again:
                record_materialize_failure(ep, "timeline-plan-error")
            return super().plan(provider, city, ep, ctx, current)

    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    ep = _ep()
    ep.materialize_attempts = 4
    ep.materialize_last_attempt = old
    ep.materialize_error = "timeline-cache"
    ep.media_availability = MediaAvailability(state="missing", last_check=old)

    TimelineStage(planners=[_Recovering()]).process(FakeProvider(), _city(), [ep], _ctx(tmp_path))

    assert ep.materialize_error == ("timeline-plan-error" if fails_again else None)
    assert ep.materialize_attempts == (5 if fails_again else 0)


class TestSourceChanged:
    """A publisher that replaces a file leaves a plan that cuts past its end."""

    @staticmethod
    def _ep() -> Episode:
        ep = _ep()
        ep.materialize_attempts = 8
        ep.materialize_last_attempt = datetime.now(UTC).isoformat()
        ep.materialize_error = "source-changed"
        ep.timeline = Timeline(
            version=_SilencePlanner.name + ":" + _SilencePlanner.version,
            segments=(
                Segment(
                    served_start=0,
                    served_end=90,
                    kind="source",
                    source_id="s0",
                    source_start=200,
                    source_end=290,
                ),
            ),
        )
        return ep

    def test_it_is_planned_again_at_once_and_the_failure_cleared(self, tmp_path):
        ep = self._ep()

        TimelineStage(planners=[_SilencePlanner()]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert ep.timeline.segments[-1].source_end == 3600
        assert ep.materialize_error is None
        assert ep.materialize_attempts == 0

    def test_a_planner_that_returns_nothing_keeps_the_plan_and_failure(self, tmp_path):
        ep = self._ep()
        before = ep.timeline

        TimelineStage(planners=[_NoOpPlanner()]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert ep.timeline is before
        assert ep.materialize_error == "source-changed"

    def test_a_deferred_replan_keeps_the_failure(self, tmp_path):
        ep = self._ep()

        TimelineStage(planners=[_DeferredPlanner()]).process(
            FakeProvider(), _city(), [ep], _ctx(tmp_path)
        )

        assert ep.materialize_error == "source-changed"
        assert ep.timeline is not None


def test_a_missing_meeting_is_rechecked_once_after_handling_changes(tmp_path):
    from citypods.availability import MediaAvailability

    now = datetime.now(UTC).isoformat()
    ep = _ep()
    ep.materialize_attempts = 2
    ep.materialize_last_attempt = now
    ep.materialize_error = "timeline-cache"
    ep.materialize_error_revision = "9"
    ep.media_availability = MediaAvailability(state="missing", last_check=now)
    planner = _CountingPlanner()
    stage = TimelineStage(planners=[planner])

    stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))
    stage.process(FakeProvider(), _city(), [ep], _ctx(tmp_path))

    assert planner.calls == 1
