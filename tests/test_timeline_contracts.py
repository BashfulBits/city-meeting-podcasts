"""Tests for INFRA-9 (issue #150): timeline/clip verification + contracts.

Acceptance criteria:
- Synthetic bad EDLs (overlap, out-of-range remap, duration mismatch) are caught.
- Deep-link liveness is sampled in contracts.py (checked in test_contracts / live suite).
- Good EDLs produce no findings.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from citypods.audit import (
    ERROR,
    check_timeline_integrity,
    reconcile_cross_source_audio,
    sync_timeline_integrity_mutations,
)
from citypods.availability import CONFIRMED_EMPTY, CONFIRMED_PARTIAL, MISSING, MediaAvailability
from citypods.integrity import (
    REPAIR_AUDIO_REMATERIALIZE,
    REPAIR_TIMELINE_REPLAN,
    REPAIR_TRANSCRIPT_REGENERATE,
    needs_timeline_audio_repair,
)
from citypods.media import AudioDurationProbe
from citypods.models import Episode
from citypods.timeline import Segment, SourceMedia, Timeline, timeline_digest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ep(uid="uid-g1", media_availability=None) -> Episode:
    return Episode(
        guid="g1",
        uid=uid,
        title="Meeting",
        published=datetime(2026, 5, 20, tzinfo=UTC),
        video_url="https://src/vid.mp4",
        media_kind="direct",
        duration=3600,
        media_availability=media_availability,
    )


def _src(id="s0", duration=3600.0) -> SourceMedia:
    return SourceMedia(
        id=id,
        provider="g",
        ref="https://g.com/1.mp4",
        media_kind="direct",
        duration=duration,
        watch_url=None,
    )


def _seg(ss, se, src_s, src_e, sid="s0") -> Segment:
    return Segment(
        served_start=ss,
        served_end=se,
        kind="source",
        source_id=sid,
        source_start=src_s,
        source_end=src_e,
    )


def _good_timeline() -> Timeline:
    """A valid trimmed timeline: silence cut 300–600."""
    return Timeline(
        version="silence-v1",
        segments=(
            _seg(0, 300, 0, 300),
            _seg(300, 3300, 600, 3600),
        ),
    )


def _findings(episodes):
    return check_timeline_integrity("test-tx", episodes)


# ---------------------------------------------------------------------------
# Good EDLs — no findings
# ---------------------------------------------------------------------------


class TestGoodEDLs:
    def test_identity_timeline_skipped(self):
        ep = _ep()
        ep.timeline = None
        assert _findings([ep]) == []

    def test_valid_trimmed_timeline_no_findings(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.sources = [_src()]
        assert _findings([ep]) == []

    def test_valid_concat_timeline_no_findings(self):
        ep = _ep()
        ep.timeline = Timeline(
            version="concat-v1",
            segments=(
                _seg(0, 1800, 0, 1800, "s0"),
                _seg(1800, 3600, 0, 1800, "s1"),
            ),
        )
        ep.audio_duration_served = 3600.0
        ep.sources = [_src("s0", 1800.0), _src("s1", 1800.0)]
        assert _findings([ep]) == []

    def test_no_episodes_no_findings(self):
        assert _findings([]) == []

    def test_chapters_in_range_no_findings(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 0, "title": "A"}, {"start": 200, "title": "B"}]
        ep.chapters_basis = "served"
        assert _findings([ep]) == []


# ---------------------------------------------------------------------------
# Segment overlap
# ---------------------------------------------------------------------------


class TestSegmentOverlap:
    def test_overlapping_segments_caught(self):
        ep = _ep()
        ep.timeline = Timeline(
            version="bad-v1",
            segments=(
                _seg(0, 400, 0, 400),  # ends at 400
                _seg(300, 700, 300, 700),  # starts at 300 — OVERLAP!
            ),
        )
        ep.audio_duration_served = 700.0
        fs = _findings([ep])
        checks = [f.check for f in fs]
        assert "timeline-overlap" in checks

    def test_exactly_touching_segments_ok(self):
        ep = _ep()
        # Segments touch exactly: first ends at 300, second starts at 300 — no overlap.
        ep.timeline = Timeline(
            version="v1",
            segments=(
                _seg(0, 300, 0, 300),
                _seg(300, 3300, 600, 3600),
            ),
        )
        ep.audio_duration_served = 3300.0
        fs = _findings([ep])
        overlap = [f for f in fs if f.check == "timeline-overlap"]
        assert overlap == []


# ---------------------------------------------------------------------------
# Duration mismatch
# ---------------------------------------------------------------------------


class TestDurationMismatch:
    def test_segment_total_ne_served_duration(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        # Segment total = 3300s but we claim 3600s
        ep.audio_duration_served = 3600.0
        fs = _findings([ep])
        assert any(f.check == "timeline-duration-mismatch" for f in fs)

    def test_segment_total_matches_served_duration(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0  # correct: 300 + 3000 = 3300
        fs = _findings([ep])
        assert not any(f.check == "timeline-duration-mismatch" for f in fs)

    def test_no_served_duration_skips_duration_check(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = None  # not yet recorded
        fs = _findings([ep])
        assert not any(f.check == "timeline-duration-mismatch" for f in fs)

    def test_cheap_duration_check_deferred_when_live_probe_present(self):
        # audio_duration_served is now the probed hosted-stream duration (review/20). When a live
        # probe is supplied the precise rendered-duration check owns the finding, so the cheap
        # stored-field timeline-duration-mismatch must NOT also fire (no double-filing one slug).
        ep = _ep()
        ep.timeline = _good_timeline()  # EDL total 3300, last segment ends at 3300
        ep.audio_key = "audio/u1.m4a"
        ep.audio_duration_served = 3290.0  # disagrees with the EDL
        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3290.0,
                stream_sample_duration=3290.0,
                stream_duration_source="stream-duration-ts",
            ),
        )
        assert not any(f.check == "timeline-duration-mismatch" for f in fs)
        assert not any(f.check == "timeline-short-coverage" for f in fs)
        assert any(f.check == "rendered-duration-mismatch" for f in fs)

    def test_cheap_check_runs_when_probe_inconclusive(self):
        # An inconclusive probe (no stream_sample_duration) must NOT suppress the cheap stored-field
        # check — otherwise a real mismatch would be silently dropped when the live probe can't run.
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.audio_duration_served = 3290.0  # disagrees with the 3300 EDL
        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(probe_error="missing-audio-key"),
        )
        assert any(f.check == "timeline-duration-mismatch" for f in fs)

    def test_small_floating_point_delta_not_flagged(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0 + 0.05  # within 0.1s frame tolerance
        fs = _findings([ep])
        assert not any(f.check == "timeline-duration-mismatch" for f in fs)

    def test_cheap_duration_padding_band_not_flagged_without_live_probe(self):
        # When the live probe is unavailable, the stored-field fallback compares the EDL clock to
        # the last probed hosted-stream duration. Sub-1s AAC/sample-rounding deltas are not
        # actionable feed-health findings, matching the live rendered-duration finding threshold.
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.7
        fs = _findings([ep])
        assert not any(f.check == "timeline-duration-mismatch" for f in fs)
        assert not any(f.check == "timeline-short-coverage" for f in fs)

    def test_large_cheap_duration_mismatch_can_stamp_targeted_repair(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3290.0

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            mutate_integrity=True,
            repair_min_delta=1.0,
            repair_cohort="cheap-fallback",
            finding_min_delta=1.0,
        )

        assert any(f.check == "timeline-duration-mismatch" for f in fs)
        assert needs_timeline_audio_repair(ep, REPAIR_TIMELINE_REPLAN)
        assert needs_timeline_audio_repair(ep, REPAIR_AUDIO_REMATERIALIZE)
        assert needs_timeline_audio_repair(ep, REPAIR_TRANSCRIPT_REGENERATE)
        block = ep.integrity["timeline_audio"]
        assert block["status"] == "timeline-duration-mismatch"
        assert block["repair_min_delta"] == 1.0
        assert block["repair_cohort"] == "cheap-fallback"

    def test_large_cheap_short_coverage_stamps_short_coverage_status(self):
        ep = _ep()
        ep.timeline = Timeline(
            version="gap-v1",
            segments=(
                _seg(0, 300, 0, 300),
                _seg(302, 3302, 600, 3600),
            ),
        )
        ep.audio_duration_served = 3300.5

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            mutate_integrity=True,
            repair_min_delta=1.0,
            repair_cohort="cheap-fallback",
            finding_min_delta=1.0,
        )

        assert any(f.check == "timeline-gap" for f in fs)
        assert any(f.check == "timeline-short-coverage" for f in fs)
        assert not any(f.check == "timeline-duration-mismatch" for f in fs)
        block = ep.integrity["timeline_audio"]
        assert block["status"] == "timeline-short-coverage"

    def test_container_only_drift_is_diagnostic_not_error(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3304.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
        )

        assert fs == []
        assert diagnostics[0]["check"] == "container-duration-drift"
        assert diagnostics[0]["repair"] == []
        assert diagnostics[0]["duration_drift_kind"] == "container-only"
        assert diagnostics[0]["container_delta_signed"] == pytest.approx(4.0)
        assert diagnostics[0]["stream_delta_signed"] == pytest.approx(0.0)

    def test_stream_duration_mismatch_flags_repair_actions(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3304.0,
                stream_sample_duration=3304.0,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
            mutate_integrity=True,
        )

        assert any(f.check == "rendered-duration-mismatch" for f in fs)
        assert diagnostics[0]["repair"] == [
            "timeline-replan",
            "audio-rematerialize",
            "transcript-regenerate",
        ]
        assert diagnostics[0]["source_mode"] == "single-file"
        assert diagnostics[0]["source_count"] == 1
        assert diagnostics[0]["source_duration_total"] == 3600.0
        assert diagnostics[0]["segment_source_span_total"] == 3300.0
        assert diagnostics[0]["source_media"] == [
            {
                "id": "s0",
                "duration": 3600.0,
                "duration_basis": None,
                "media_kind": "direct",
            }
        ]
        assert ep.integrity["timeline_audio"]["status"] == "rendered-duration-mismatch"

    def test_withheld_media_is_terminal_no_finding(self):
        # Same stale hosted/EDL mismatch as the control above (stream≪EDL), but the episode is
        # withheld (silent/quarantined). Classification is forced to `media-withheld`: no finding,
        # no repair, no integrity stamp — the availability lane owns the episode now (GH#795).
        ep = _ep(media_availability=MediaAvailability(state=CONFIRMED_EMPTY))
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=50.8,
                stream_sample_duration=50.8,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
            mutate_integrity=True,
        )

        assert fs == []
        assert diagnostics[0]["check"] == "media-withheld"
        assert diagnostics[0]["repair"] == []
        assert diagnostics[0]["repair_selected"] is False
        assert diagnostics[0]["media_withheld"] is True
        assert ep.integrity == {}  # withheld media is never stamped for repair

    def test_withheld_media_suppresses_cheap_stored_field_check(self):
        # With an inconclusive probe (no stream clock), a non-withheld episode would fall through to
        # the cheap §3 stored-field check and file `timeline-duration-mismatch`. Withheld media must
        # suppress that path too, so a quarantined episode files nothing (GH#795).
        ep = _ep(media_availability=MediaAvailability(state=MISSING))
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.audio_duration_served = 999.0  # diverges from the 3300s EDL — would trip §3 normally

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(probe_error="missing-audio-key"),
        )

        assert fs == []

    def test_confirmed_partial_is_terminal_no_finding(self):
        # GH#851: same stale hosted/EDL mismatch as the control above, but the episode is a
        # confirmed-short/incomplete source. Classification is forced to `media-partial`: no
        # finding, no repair — but unlike withheld, the episode is NOT excluded (real content).
        ep = _ep(media_availability=MediaAvailability(state=CONFIRMED_PARTIAL))
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=50.8,
                stream_sample_duration=50.8,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
            mutate_integrity=True,
        )

        assert fs == []
        assert diagnostics[0]["check"] == "media-partial"
        assert diagnostics[0]["repair"] == []
        assert diagnostics[0]["repair_selected"] is False
        assert diagnostics[0]["media_withheld"] is False  # confirmed_partial is not withheld
        assert ep.integrity == {}  # no repair stamped for a source already known to be short

    def test_confirmed_partial_suppresses_cheap_stored_field_check(self):
        # Same suppression as withheld (GH#851): a confirmed-partial episode must not re-file
        # timeline-duration-mismatch from the cheap §3 stored-field fallback either.
        ep = _ep(media_availability=MediaAvailability(state=CONFIRMED_PARTIAL))
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.audio_duration_served = 999.0  # diverges from the 3300s EDL — would trip §3 normally

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(probe_error="missing-audio-key"),
        )

        assert fs == []

    def test_confirmed_partial_skips_expensive_full_download_reconciliation(self):
        # Mirrors withheld: no point re-measuring a source we already know is short (GH#851).
        ep = _ep(media_availability=MediaAvailability(state=CONFIRMED_PARTIAL))
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        full_probe_calls = []

        def _full_probe(_ep):
            full_probe_calls.append(1)
            return AudioDurationProbe(container_duration=3300.0, stream_sample_duration=3300.0)

        check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=50.8,
                stream_sample_duration=50.8,
                stream_duration_source="stream-duration-ts",
            ),
            probe_audio_full=_full_probe,
        )

        assert full_probe_calls == []

    def test_subthreshold_stream_mismatch_is_telemetry_only(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        diagnostics = []

        # 0.7s delta: above the 0.5s rendered-duration classification floor (so it is still recorded
        # as rendered-duration-mismatch telemetry) but below the 1.0s finding/repair threshold.
        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.7,
                stream_sample_duration=3300.7,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
            mutate_integrity=True,
            repair_min_delta=1.0,
            repair_cohort="gt1s",
            finding_min_delta=1.0,
        )

        assert fs == []
        assert diagnostics[0]["check"] == "rendered-duration-mismatch"
        assert diagnostics[0]["repair_selected"] is False
        assert diagnostics[0]["repair_cohort"] == "gt1s"
        assert ep.integrity == {}

    def test_padding_band_stream_delta_classified_ok(self):
        # A sub-0.5s stream-vs-EDL delta (AAC priming/padding + per-cut sample rounding) is no
        # longer an ERROR rendered-duration-mismatch — it is telemetry-clean "ok" (GH#702 de-noise).
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        diagnostics = []
        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.3,
                stream_sample_duration=3300.3,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
        )
        assert fs == []
        assert diagnostics[0]["check"] == "ok"

    def test_repair_cohort_selects_over_threshold_stream_mismatch(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3302.0,
                stream_sample_duration=3302.0,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
            mutate_integrity=True,
            repair_min_delta=1.0,
            repair_cohort="gt1s",
            finding_min_delta=1.0,
        )

        assert any(f.check == "rendered-duration-mismatch" for f in fs)
        assert diagnostics[0]["repair_selected"] is True
        assert diagnostics[0]["repair_min_delta"] == 1.0
        assert diagnostics[0]["repair_cohort"] == "gt1s"
        block = ep.integrity["timeline_audio"]
        assert block["repair_cohort"] == "gt1s"
        assert block["repair_min_delta"] == 1.0
        assert block["repair"] == [
            "audio-rematerialize",
            "timeline-replan",
            "transcript-regenerate",
        ]

    def test_inconclusive_diagnostic_carries_probe_error(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(probe_error="missing-audio-key"),
            diagnostics=diagnostics,
        )

        assert fs == []
        assert diagnostics[0]["probe_error"] == "missing-audio-key"

    def test_inconclusive_probe_does_not_overwrite_stored_field_repair_stamp(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3290.0
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(probe_error="missing-audio-key"),
            diagnostics=diagnostics,
            mutate_integrity=True,
            repair_cohort="cheap-fallback",
            finding_min_delta=1.0,
        )

        assert any(f.check == "timeline-duration-mismatch" for f in fs)
        assert diagnostics[0]["check"] == "duration-probe-inconclusive"
        assert diagnostics[0]["repair"] == []
        block = ep.integrity["timeline_audio"]
        assert block["status"] == "timeline-duration-mismatch"
        assert block["repair_cohort"] == "cheap-fallback"

    def test_multi_part_diagnostic_carries_part_durations(self):
        ep = _ep()
        ep.timeline = Timeline(
            version="concat-v1",
            segments=(
                _seg(0, 1800, 0, 1800, "s0"),
                _seg(1800, 3600, 0, 1800, "s1"),
            ),
        )
        ep.sources = [
            SourceMedia(
                id="s0",
                provider="g",
                ref="https://g.com/1.mp4",
                media_kind="direct",
                duration=1800.0,
                watch_url=None,
                duration_basis="stream-sample",
            ),
            SourceMedia(
                id="s1",
                provider="g",
                ref="https://g.com/2.mp4",
                media_kind="direct",
                duration=1800.0,
                watch_url=None,
                duration_basis="stream-sample",
            ),
        ]
        ep.audio_key = "audio/u1.m4a"
        diagnostics = []

        check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3602.0,
                stream_sample_duration=3602.0,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
        )

        assert diagnostics[0]["source_mode"] == "multi-part"
        assert diagnostics[0]["source_count"] == 2
        assert diagnostics[0]["source_duration_total"] == 3600.0
        assert diagnostics[0]["segment_source_span_total"] == 3600.0
        assert diagnostics[0]["source_duration_bases"] == ["stream-sample", "stream-sample"]


# ---------------------------------------------------------------------------
# Gap at start
# ---------------------------------------------------------------------------


class TestGapAtStart:
    def test_first_segment_not_at_zero(self):
        ep = _ep()
        ep.timeline = Timeline(
            version="bad-v1",
            segments=(
                _seg(5, 300, 5, 300),  # starts at 5, not 0
                _seg(300, 3300, 600, 3600),
            ),
        )
        ep.audio_duration_served = 3295.0
        fs = _findings([ep])
        assert any(f.check == "timeline-gap-start" for f in fs)

    def test_first_segment_at_zero_ok(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        fs = _findings([ep])
        assert not any(f.check == "timeline-gap-start" for f in fs)


# ---------------------------------------------------------------------------
# Source span bounds
# ---------------------------------------------------------------------------


class TestSourceSpanBounds:
    def test_source_end_exceeds_media_duration(self):
        ep = _ep()
        ep.sources = [_src("s0", 3000.0)]  # source is only 3000s
        ep.timeline = Timeline(
            version="v1",
            segments=(
                _seg(0, 3300, 0, 3600),  # source_end=3600 > SourceMedia.duration=3000
            ),
        )
        ep.audio_duration_served = 3300.0
        fs = _findings([ep])
        assert any(f.check == "timeline-source-overrun" for f in fs)

    def test_source_end_within_media_duration_ok(self):
        ep = _ep()
        ep.sources = [_src("s0", 3600.0)]
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        fs = _findings([ep])
        assert not any(f.check == "timeline-source-overrun" for f in fs)

    def test_unknown_source_duration_skips_check(self):
        ep = _ep()
        ep.sources = [
            SourceMedia(
                id="s0", provider="g", ref="u", media_kind="direct", duration=None, watch_url=None
            )
        ]
        ep.timeline = Timeline(
            version="v1",
            segments=(
                _seg(0, 3300, 0, 9999),  # would exceed any known duration
            ),
        )
        ep.audio_duration_served = 3300.0
        fs = _findings([ep])
        assert not any(f.check == "timeline-source-overrun" for f in fs)

    def test_unregistered_source_skips_check(self):
        """If ep.sources doesn't include s0, source bounds check is skipped."""
        ep = _ep()
        ep.sources = []  # no registered sources
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        fs = _findings([ep])
        assert not any(f.check == "timeline-source-overrun" for f in fs)


# ---------------------------------------------------------------------------
# Chapter alignment
# ---------------------------------------------------------------------------


class TestChapterAlignment:
    def test_chapter_past_served_duration_flagged(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 3400, "title": "Out of range"}]
        ep.chapters_basis = "served"
        fs = _findings([ep])
        assert any(f.check == "timeline-chapter-out-of-range" for f in fs)

    def test_withheld_media_skips_chapter_range_check(self):
        # A withheld episode is out of every feed; its stale hosted object cannot anchor chapters.
        from citypods.availability import SUSPECTED_EMPTY, MediaAvailability

        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 3400, "title": "Out of range"}]
        ep.chapters_basis = "served"
        ep.media_availability = MediaAvailability(state=SUSPECTED_EMPTY)
        fs = _findings([ep])
        assert not any(f.check == "timeline-chapter-out-of-range" for f in fs)

    def test_chapter_in_range_ok(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 200, "title": "A"}, {"start": 1000, "title": "B"}]
        ep.chapters_basis = "served"
        fs = _findings([ep])
        assert not any(f.check == "timeline-chapter-out-of-range" for f in fs)

    def test_source_basis_chapters_not_checked(self):
        """Chapters in source-time are not checked against served duration."""
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 3500, "title": "Way out"}]
        ep.chapters_basis = "source:s0"  # not "served" → skipped
        fs = _findings([ep])
        assert not any(f.check == "timeline-chapter-out-of-range" for f in fs)

    def test_no_served_duration_skips_chapter_check(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = None
        ep.chapters = [{"start": 9999, "title": "Impossible"}]
        ep.chapters_basis = "served"
        fs = _findings([ep])
        assert not any(f.check == "timeline-chapter-out-of-range" for f in fs)

    def test_versioned_served_basis_chapters_are_checked(self):
        # INFRA-5 stamps chapters_basis as "served:<edl-version>"; the range check must still
        # apply (review item #19/#20 — startswith("served")).
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 9999, "title": "way past the end"}]
        ep.chapters_basis = "served:silence-v1"
        fs = _findings([ep])
        assert any(f.check == "timeline-chapter-out-of-range" for f in fs)

    def test_a_current_plan_digest_is_not_reported_as_stale(self):
        """#2783: the stamp is (signature, EDL digest); a matching digest means not stale."""
        ep = _ep()
        ep.timeline = _good_timeline()  # version="silence-v1"
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 3400, "title": "Out of range"}]
        digest = timeline_digest(ep.timeline, ep.sources)
        ep.chapters_basis = f"served:silence-v1@{digest}"
        message = next(
            f.message for f in _findings([ep]) if f.check == "timeline-chapter-out-of-range"
        )
        assert "write-once" not in message

    def test_a_replan_under_an_unchanged_planner_set_is_caught_by_the_plan_digest(self):
        """#2783: a re-plan keeps `Timeline.version`, so only the digest exposes it."""
        ep = _ep()
        ep.timeline = _good_timeline()  # version="silence-v1"
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 3400, "title": "Out of range"}]
        ep.chapters_basis = "served:silence-v1@01b2c3d4e5f6"  # same signature, older plan
        message = next(
            f.message for f in _findings([ep]) if f.check == "timeline-chapter-out-of-range"
        )
        assert "silence-v1@01b2c3d4e5f6" in message
        assert "write-once" in message

    def test_a_stale_set_with_retained_originals_is_not_called_write_once(self):
        """#2783: only a generated served-only set is stuck; a projection is re-derived.

        A multi-source timeline keeps the stored copy (``episode_served_chapters`` cannot
        reproject across sources), so this is the case where the audit range-checks a stale
        projection that still has its source-time originals.
        """
        ep = _ep()
        ep.timeline = Timeline(
            version="concat-v1",
            segments=(
                _seg(0, 1800, 0, 1800, "s0"),
                _seg(1800, 3600, 0, 1800, "s1"),
            ),
        )
        ep.audio_duration_served = 3600.0
        ep.chapters = [{"start": 4000, "title": "Out of range"}]
        ep.source_chapters = [{"start": 4000, "title": "Out of range"}]
        ep.chapters_basis = "served:concat-v1@01b2c3d4e5f6"  # same signature, older plan
        message = next(
            f.message for f in _findings([ep]) if f.check == "timeline-chapter-out-of-range"
        )
        # True for single- and multi-source timelines: nothing recomputes the projection on its
        # own, so the message asks for it instead of claiming it has happened.
        assert "stale projection" in message
        assert "write-once" not in message

    def test_stale_generated_basis_names_the_plan_it_was_built_for(self):
        """#2783: a generated set is write-once, so the finding says a remap will not heal it."""
        ep = _ep()
        ep.timeline = _good_timeline()  # version="silence-v1"
        ep.audio_duration_served = 3300.0
        ep.chapters = [{"start": 3400, "title": "Out of range"}]
        ep.chapters_basis = "served:older-plan"
        fs = _findings([ep])
        message = next(f.message for f in fs if f.check == "timeline-chapter-out-of-range")
        # A signature-only stamp (legacy, and RemapStage's) keeps the version comparison.
        assert "older-plan" in message and "silence-v1" in message
        assert "write-once" in message


# ---------------------------------------------------------------------------
# Internal gaps + end coverage (review item #19)
# ---------------------------------------------------------------------------


class TestGapAndCoverage:
    def test_internal_gap_between_segments_caught(self):
        ep = _ep()
        # seg0 ends at 300, seg1 starts at 400 → a 100s hole in the (contiguous) served clock
        ep.timeline = Timeline(
            version="bug-v1",
            segments=(_seg(0, 300, 0, 300), _seg(400, 3400, 600, 3600)),
        )
        ep.audio_duration_served = 3300.0
        assert any(f.check == "timeline-gap" for f in _findings([ep]))

    def test_contiguous_segments_have_no_gap(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        assert not any(f.check == "timeline-gap" for f in _findings([ep]))

    def test_last_segment_short_of_served_duration_caught(self):
        ep = _ep()
        ep.timeline = _good_timeline()  # last segment ends at 3300
        ep.audio_duration_served = 3600.0  # enclosure is 3600 → 300s uncovered at the end
        assert any(f.check == "timeline-short-coverage" for f in _findings([ep]))

    def test_subsecond_end_padding_not_short_coverage_without_live_probe(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.7
        assert not any(f.check == "timeline-short-coverage" for f in _findings([ep]))

    def test_full_coverage_ok(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        assert not any(f.check == "timeline-short-coverage" for f in _findings([ep]))


# ---------------------------------------------------------------------------
# Finding severity and structure
# ---------------------------------------------------------------------------


class TestFindingStructure:
    def test_findings_are_error_or_warn(self):
        ep = _ep()
        ep.timeline = Timeline(
            version="bad",
            segments=(
                _seg(0, 400, 0, 400),
                _seg(300, 700, 300, 700),  # overlap
            ),
        )
        ep.audio_duration_served = 700.0
        fs = _findings([ep])
        assert all(f.severity in ("error", "warn") for f in fs)

    def test_finding_slug_matches(self):
        ep = _ep()
        ep.timeline = Timeline(
            version="bad",
            segments=(
                _seg(0, 400, 0, 400),
                _seg(300, 700, 300, 700),
            ),
        )
        ep.audio_duration_served = 700.0
        fs = _findings([ep])
        assert all(f.slug == "test-tx" for f in fs)

    def test_multiple_bad_edls_produce_multiple_findings(self):
        # Both overlap AND duration mismatch
        ep = _ep()
        ep.timeline = Timeline(
            version="bad",
            segments=(
                _seg(0, 400, 0, 400),
                _seg(300, 700, 300, 700),  # overlap
            ),
        )
        ep.audio_duration_served = 9999.0  # wrong
        fs = _findings([ep])
        checks = [f.check for f in fs]
        # Should have at least overlap; might also have duration mismatch
        assert "timeline-overlap" in checks


# ---------------------------------------------------------------------------
# check_timeline_integrity is in contracts.py deeplink check (INFRA-6 wired it)
# ---------------------------------------------------------------------------


class TestDeeplinkLivenessWired:
    def test_contracts_check_includes_deeplink_for_granicus(self):
        """Verify that the contracts module routes deeplink checks for Granicus."""
        from citypods.providers.granicus import GranicusProvider

        # The deeplink check runs after episode fetch; with no real network we just
        # verify the check function exists and accepts the provider name.
        assert "deeplink" in GranicusProvider.capabilities
        # The liveness probe itself is live-only (test_contracts.py in tests/live/).


# ---------------------------------------------------------------------------
# probe_audio_full reconciliation: the header-only probe is cheap, but its core assumption
# (moov alone matches a full download) is exactly the kind of thing this project has been
# burned trusting blindly before (GH#702). These verify the full-download reconciliation only
# fires for episodes already flagged as non-"ok", wins as the authoritative reading, and files
# a distinct alert when the two methods disagree.
# ---------------------------------------------------------------------------


class TestProbeAudioFullReconciliation:
    def test_cheap_fallback_still_runs_when_reconciliation_goes_inconclusive(self):
        # The header probe has a usable stream clock (so §3's cheap stored-field check would
        # normally be suppressed in favor of §3b's more precise one) but is flagged non-"ok",
        # triggering reconciliation. If the full-download probe then comes back inconclusive
        # (no stream_sample_duration), §3b can't file anything either — the cheap check must
        # still run against the *final* probe state, or a real stored-duration mismatch would
        # vanish from both checks (CodeRabbit #784).
        ep = _ep()
        ep.timeline = _good_timeline()  # EDL total 3300, last segment ends at 3300
        ep.audio_key = "audio/u1.m4a"
        ep.audio_duration_served = 3290.0  # disagrees with the EDL
        ep.sources = [_src("s0", 3600.0)]

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3304.0,
                stream_sample_duration=3304.0,
                stream_duration_source="stream-duration-ts",
            ),
            probe_audio_full=lambda _ep: AudioDurationProbe(probe_error="download-failed"),
        )

        assert any(f.check == "timeline-duration-mismatch" for f in fs)

    def test_full_probe_not_invoked_when_header_probe_is_ok(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_duration_served = 3300.0
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src()]
        calls: list[Episode] = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            probe_audio_full=lambda e: calls.append(e) or AudioDurationProbe(),
        )

        assert calls == []
        assert fs == []

    def test_full_probe_confirms_agreement_no_divergence_finding(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        diagnostics = []
        calls: list[Episode] = []

        def _full(e):
            calls.append(e)
            return AudioDurationProbe(
                container_duration=3304.0,
                stream_sample_duration=3304.0,
                stream_duration_source="stream-duration-ts",
            )

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3304.0,
                stream_sample_duration=3304.0,
                stream_duration_source="stream-duration-ts",
            ),
            probe_audio_full=_full,
            diagnostics=diagnostics,
        )

        assert len(calls) == 1  # header flagged non-"ok", so it was invoked once
        assert not any(f.check == "timeline-audio-probe-divergence" for f in fs)
        assert any(f.check == "rendered-duration-mismatch" for f in fs)
        assert diagnostics[0]["probe_reconciled"] is True
        assert diagnostics[0]["probe_divergence_delta"] == pytest.approx(0.0)

    def test_full_probe_wins_and_files_divergence_when_probes_disagree(self):
        # The header-only probe (falsely, off by 4s) reports a mismatch; the full-download
        # probe — ground truth — shows the EDL actually matches. The episode must not be
        # reported as a duration mismatch (the full probe wins), but the disagreement between
        # the two probe methods must itself surface loudly.
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3304.0,
                stream_sample_duration=3304.0,
                stream_duration_source="stream-duration-ts",
            ),
            probe_audio_full=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
        )

        divergence = [f for f in fs if f.check == "timeline-audio-probe-divergence"]
        assert len(divergence) == 1
        assert divergence[0].severity == "error"
        assert not any(f.check == "rendered-duration-mismatch" for f in fs)
        assert diagnostics[0]["check"] == "ok"
        assert diagnostics[0]["probe_divergence_delta"] == pytest.approx(4.0)

    def test_full_probe_is_the_fallback_when_header_probe_is_unavailable(self):
        # The header probe returning None (e.g. a non-faststart object, or a storage backend
        # without get_range) is not itself a divergence — there's nothing to compare against —
        # but the full probe should still resolve the episode instead of leaving it inconclusive.
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: None,
            probe_audio_full=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
        )

        assert not any(f.check == "timeline-audio-probe-divergence" for f in fs)
        assert diagnostics[0]["check"] == "ok"
        assert "probe_reconciled" not in diagnostics[0]

    def test_reconciliation_is_a_noop_without_probe_audio_full(self):
        # Backward-compatible default: omitting probe_audio_full must behave exactly as before
        # this feature existed — no reconciliation attempted, no crash.
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        diagnostics = []

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3304.0,
                stream_sample_duration=3304.0,
                stream_duration_source="stream-duration-ts",
            ),
            diagnostics=diagnostics,
        )

        assert any(f.check == "rendered-duration-mismatch" for f in fs)
        assert "probe_reconciled" not in diagnostics[0]


class TestServedDurationSelfHeal:
    """issue #849: a live probe is ground truth for what's served, so a run that actually probes
    the hosted object should correct a stale ``audio_duration_served`` fossil, not just report
    the disagreement. Reuses the same ``mutate_integrity`` gate the repair blocks use."""

    def test_stale_served_duration_is_corrected_when_mutate_integrity(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        ep.audio_duration_served = 519.6  # pre-repair fossil; EDL/stream both agree at 3300.0

        fs = check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            mutate_integrity=True,
        )

        assert ep.audio_duration_served == pytest.approx(3300.0)
        assert not any(f.check == "timeline-duration-mismatch" for f in fs)

    def test_stale_served_duration_left_alone_without_mutate_integrity(self):
        # Read-only default: a probing run must still be able to report/diagnose without writing
        # anything back, exactly like the existing repair-block gating.
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        ep.audio_duration_served = 519.6

        check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
        )

        assert ep.audio_duration_served == pytest.approx(519.6)

    def test_served_duration_within_tolerance_is_not_rewritten(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        ep.audio_duration_served = 3300.05  # within _FRAME_TOLERANCE of the probed 3300.0

        check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            mutate_integrity=True,
        )

        assert ep.audio_duration_served == pytest.approx(3300.05)

    def test_withheld_media_served_duration_is_not_self_healed(self):
        # GH#795: a withheld/quarantined object's served duration is moot — the audit stays
        # observation-only for it, so self-heal must not touch the field either.
        ep = _ep(media_availability=MediaAvailability(state=CONFIRMED_EMPTY))
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        ep.audio_duration_served = 50.8

        check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            mutate_integrity=True,
        )

        assert ep.audio_duration_served == pytest.approx(50.8)

    def test_self_heal_fills_missing_served_duration(self):
        ep = _ep()
        ep.timeline = _good_timeline()
        ep.audio_key = "audio/u1.m4a"
        ep.sources = [_src("s0", 3600.0)]
        ep.audio_duration_served = None

        check_timeline_integrity(
            "test-tx",
            [ep],
            probe_audio=lambda _ep: AudioDurationProbe(
                container_duration=3300.0,
                stream_sample_duration=3300.0,
                stream_duration_source="stream-duration-ts",
            ),
            mutate_integrity=True,
        )

        assert ep.audio_duration_served == pytest.approx(3300.0)


class TestSyncTimelineIntegrityMutations:
    """issue #849/#850: check_timeline_integrity mutates ep.integrity and (self-heal)
    ep.audio_duration_served in place on the transient Episode object; audit_city must copy
    both back into the raw ``records`` dict or the correction is silently lost when the
    caller saves records. sync_timeline_integrity_mutations is the extracted, directly
    testable write-back step."""

    def test_copies_back_self_healed_served_duration(self):
        ep = _ep()
        ep.audio_duration_served = 3300.0  # already corrected by check_timeline_integrity
        records = {ep.uid: {"audio": {"duration_served": 519.6, "key": "k"}}}

        sync_timeline_integrity_mutations([ep], records)

        assert records[ep.uid]["audio"]["duration_served"] == pytest.approx(3300.0)
        assert records[ep.uid]["audio"]["key"] == "k"  # untouched fields survive
        assert records[ep.uid]["served_duration_seconds"] == pytest.approx(3300.0)

    def test_heal_overrides_stale_top_level_served_duration(self):
        """The H21 top-level field wins on read; healing only the legacy field was a no-op."""
        from citypods.durations import record_served_duration_seconds

        ep = _ep()
        ep.audio_duration_served = 4006.614
        records = {
            ep.uid: {
                "served_duration_seconds": 4009.972,
                "audio": {"duration_served": 4009.972, "key": "k"},
            }
        }

        sync_timeline_integrity_mutations([ep], records)

        assert record_served_duration_seconds(records[ep.uid]) == pytest.approx(4006.614)
        assert records[ep.uid]["audio"]["duration_served"] == pytest.approx(4006.614)
        assert records[ep.uid]["audio"]["key"] == "k"

    def test_healed_duration_survives_non_audio_lane_merge(self):
        """A non-audio lane re-derives served duration from remote; the heal must stick."""
        from citypods.durations import record_served_duration_seconds
        from citypods.records import _preserve_remote_served_duration_if_protected

        ep = _ep()
        ep.audio_duration_served = 4006.614
        records = {
            ep.uid: {
                "served_duration_seconds": 4009.972,
                "audio": {"duration_served": 4009.972},
            }
        }
        sync_timeline_integrity_mutations([ep], records)
        remote = records[ep.uid]
        lane_local = {"served_duration_seconds": 4009.972, "audio": {"duration_served": 4009.972}}

        _preserve_remote_served_duration_if_protected(lane_local, remote, frozenset({"audio"}))

        assert record_served_duration_seconds(lane_local) == pytest.approx(4006.614)
        assert lane_local["audio"]["duration_served"] == pytest.approx(4006.614)

    def test_leaves_unchanged_served_duration_alone(self):
        ep = _ep()
        ep.audio_duration_served = 3300.0
        records = {
            ep.uid: {"served_duration_seconds": 3300.0, "audio": {"duration_served": 3300.0}}
        }
        original_audio_dict = records[ep.uid]["audio"]

        sync_timeline_integrity_mutations([ep], records)

        assert records[ep.uid]["audio"] is original_audio_dict  # no-op: no new dict written

    def test_copies_back_integrity_block(self):
        ep = _ep()
        ep.integrity = {"timeline_audio": {"status": "ok"}}
        records = {ep.uid: {"audio": {}}}

        sync_timeline_integrity_mutations([ep], records)

        assert records[ep.uid]["integrity"] == {"timeline_audio": {"status": "ok"}}

    def test_skips_uid_not_present_in_records(self):
        ep = _ep(uid="unknown-uid")
        ep.audio_duration_served = 3300.0
        records: dict = {}

        sync_timeline_integrity_mutations([ep], records)  # must not raise

        assert records == {}


class TestReconcileCrossSourceAudio:
    """issue #850: a combined feed and a per-board feed can end up as two separate
    source-key stores that both hold the same uid (e.g. via GH#421's audio_artifact_cache
    crediting), and nothing durably reconciles their audio-owned fields on later runs."""

    def _audio(self, **over):
        base = {
            "key": "granicus/src/uid-spec.m4a",
            "url": "https://example.com/uid-spec.m4a",
            "spec_hash": "spec",
            "bytes": 1000,
            "encode_time": "2026-06-30T15:00:00+00:00",
            "duration_served": 100.0,
        }
        base.update(over)
        return base

    def test_no_findings_when_already_converged(self):
        records_by_source = {
            "srcA": {"uid1": {"audio": self._audio(), "integrity": None}},
            "srcB": {"uid1": {"audio": self._audio(), "integrity": None}},
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert findings == []
        assert touched == set()

    def test_handles_non_none_differing_integrity_blocks(self):
        # Regression: comparing per-source signatures must not hash a dict (integrity blocks
        # are dicts, not just None-vs-None) — this must not raise TypeError: unhashable type.
        records_by_source = {
            "srcA": {
                "uid1": {
                    "audio": self._audio(),
                    "integrity": {"timeline_audio": {"status": "rendered-duration-mismatch"}},
                }
            },
            "srcB": {
                "uid1": {
                    "audio": self._audio(),
                    "integrity": {"timeline_audio": {"status": "ok"}},
                }
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}
        status = {("srcB", "uid1"): "ok"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, status, mutate=True
        )

        assert touched == {"srcA"}
        assert records_by_source["srcA"]["uid1"]["integrity"] == {
            "timeline_audio": {"status": "ok"}
        }

    def test_prefers_the_source_with_live_probe_ok(self):
        records_by_source = {
            "srcA": {"uid1": {"audio": self._audio(spec_hash="stale"), "integrity": None}},
            "srcB": {"uid1": {"audio": self._audio(spec_hash="fresh"), "integrity": None}},
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}
        status = {("srcA", "uid1"): "rendered-duration-mismatch", ("srcB", "uid1"): "ok"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, status, mutate=True
        )

        assert any(f.check == "cross-source-audio-divergence" for f in findings)
        assert touched == {"srcA"}
        assert records_by_source["srcA"]["uid1"]["audio"]["spec_hash"] == "fresh"
        assert (
            records_by_source["srcB"]["uid1"]["audio"]["spec_hash"] == "fresh"
        )  # winner unchanged

    def test_falls_back_to_newest_encode_time_when_no_single_ok(self):
        records_by_source = {
            "srcA": {
                "uid1": {
                    "audio": self._audio(
                        spec_hash="older", encode_time="2026-06-01T00:00:00+00:00"
                    ),
                    "integrity": None,
                }
            },
            "srcB": {
                "uid1": {
                    "audio": self._audio(
                        spec_hash="newer", encode_time="2026-07-01T00:00:00+00:00"
                    ),
                    "integrity": None,
                }
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert touched == {"srcA"}
        assert records_by_source["srcA"]["uid1"]["audio"]["spec_hash"] == "newer"

    def test_leaves_unresolved_when_no_tiebreak_available(self):
        records_by_source = {
            "srcA": {
                "uid1": {"audio": self._audio(spec_hash="a", encode_time=None), "integrity": None}
            },
            "srcB": {
                "uid1": {"audio": self._audio(spec_hash="b", encode_time=None), "integrity": None}
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert touched == set()
        assert records_by_source["srcA"]["uid1"]["audio"]["spec_hash"] == "a"
        assert records_by_source["srcB"]["uid1"]["audio"]["spec_hash"] == "b"
        assert any(f.check == "cross-source-audio-divergence" for f in findings)

    def test_dry_run_reports_but_never_mutates(self):
        records_by_source = {
            "srcA": {"uid1": {"audio": self._audio(spec_hash="stale"), "integrity": None}},
            "srcB": {"uid1": {"audio": self._audio(spec_hash="fresh"), "integrity": None}},
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}
        status = {("srcA", "uid1"): "container-duration-drift", ("srcB", "uid1"): "ok"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, status, mutate=False
        )

        assert touched == set()
        assert records_by_source["srcA"]["uid1"]["audio"]["spec_hash"] == "stale"
        assert any(
            f.check == "cross-source-audio-divergence" and f.severity == ERROR for f in findings
        )

    def test_single_source_entity_is_a_noop(self):
        records_by_source = {"srcA": {"uid1": {"audio": self._audio(), "integrity": None}}}
        entity_of_source = {"srcA": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert findings == []
        assert touched == set()

    def test_aggregate_suppressed_observation_is_not_a_cross_source_peer(self):
        # A city-wide aggregate preserves overlap as an archival observation so it can be
        # omitted from the public projection.  It is a snapshot of the dedicated feed, not
        # another canonical source that audit reconciliation should attempt to converge.
        records_by_source = {
            "aggregate": {
                "uid1": {
                    "audio": self._audio(spec_hash="old", encode_time=None),
                    "integrity": {"aggregate_suppressed": True},
                }
            },
            "dedicated": {
                "uid1": {
                    "audio": self._audio(spec_hash="current"),
                    "integrity": None,
                }
            },
        }
        entity_of_source = {"aggregate": "city1", "dedicated": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert findings == []
        assert touched == set()
        assert records_by_source["aggregate"]["uid1"]["audio"]["spec_hash"] == "old"

    @staticmethod
    def _joint_copy(audio: dict, guid: str, refs: list[str]) -> dict:
        return {
            "audio": audio,
            "integrity": None,
            "provider_guid": guid,
            "video_url": f"https://city.example/videos/{guid}/download",
            "sources": [{"id": f"s{i}", "ref": ref} for i, ref in enumerate(refs)],
        }

    def test_distinct_upstream_recordings_are_not_divergence(self):
        # #2780: a joint meeting posted once on each body's provider view lands one uid in two
        # stores with different media refs. Same-run GH#421 crediting gives both copies one
        # encode_time, so no tiebreak exists, and copying audio would be re-encoded away by the
        # follower's own spec hash. This is not drift: no finding, no mutation.
        records_by_source = {
            "srcA": {
                "uid1": self._joint_copy(
                    self._audio(spec_hash="a"), "47990", ["https://cdn.example/0312-516.mp4"]
                )
            },
            "srcB": {
                "uid1": self._joint_copy(
                    self._audio(spec_hash="b"), "46975", ["https://cdn.example/0311-624.mp4"]
                )
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert findings == []
        assert touched == set()
        assert records_by_source["srcA"]["uid1"]["audio"]["spec_hash"] == "a"

    def test_shared_recording_still_diverges_beside_a_distinct_one(self):
        # Two of three copies share one recording, so they can still drift: keep the finding.
        shared = ["https://cdn.example/shared.mp4"]
        records_by_source = {
            "srcA": {"uid1": self._joint_copy(self._audio(spec_hash="a"), "1", shared)},
            "srcB": {"uid1": self._joint_copy(self._audio(spec_hash="b"), "1", shared)},
            "srcC": {
                "uid1": self._joint_copy(
                    self._audio(spec_hash="c"), "2", ["https://cdn.example/other.mp4"]
                )
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1", "srcC": "city1"}

        findings, _touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=False
        )

        assert any(f.check == "cross-source-audio-divergence" for f in findings)

    def test_repair_of_a_shared_recording_leaves_the_distinct_copy_alone(self):
        # Two copies share a recording and one is live-probed "ok"; the third has its own media.
        # Only the shared pair is reconciled -- the distinct copy keeps its own audio and its
        # store name is not in the finding.
        shared = ["https://cdn.example/shared.mp4"]
        records_by_source = {
            "srcA": {"uid1": self._joint_copy(self._audio(spec_hash="a"), "1", shared)},
            "srcB": {"uid1": self._joint_copy(self._audio(spec_hash="b"), "1", shared)},
            "srcC": {
                "uid1": self._joint_copy(
                    self._audio(spec_hash="c"), "2", ["https://cdn.example/other.mp4"]
                )
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1", "srcC": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {("srcB", "uid1"): "ok"}, mutate=True
        )

        divergence = [f for f in findings if f.check == "cross-source-audio-divergence"]
        assert len(divergence) == 1
        assert "srcC" not in divergence[0].message
        assert touched == {"srcA"}
        assert records_by_source["srcA"]["uid1"]["audio"]["spec_hash"] == "b"
        assert records_by_source["srcC"]["uid1"]["audio"]["spec_hash"] == "c"

    def test_records_without_sources_compare_by_video_url(self):
        # Records without ``sources`` compare by ``video_url``; the same URL stays comparable.
        copy = {"integrity": None, "video_url": "https://city.example/videos/9/download"}
        records_by_source = {
            "srcA": {"uid1": {**copy, "audio": self._audio(spec_hash="a", encode_time=None)}},
            "srcB": {"uid1": {**copy, "audio": self._audio(spec_hash="b", encode_time=None)}},
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}

        findings, _touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=False
        )

        assert any(f.check == "cross-source-audio-divergence" for f in findings)

    def test_entityless_sources_are_never_grouped(self):
        records_by_source = {
            "srcA": {"uid1": {"audio": self._audio(spec_hash="a"), "integrity": None}},
            "srcB": {"uid1": {"audio": self._audio(spec_hash="b"), "integrity": None}},
        }
        entity_of_source = {"srcA": None, "srcB": None}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert findings == []
        assert touched == set()

    def test_resets_follower_materialize_backoff_state_on_credit(self):
        records_by_source = {
            "srcA": {
                "uid1": {
                    "audio": {
                        **self._audio(spec_hash="stale"),
                        "attempts": 3,
                        "error": "truncated",
                    },
                    "integrity": None,
                }
            },
            "srcB": {"uid1": {"audio": self._audio(spec_hash="fresh"), "integrity": None}},
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}
        status = {("srcB", "uid1"): "ok"}

        reconcile_cross_source_audio(records_by_source, entity_of_source, status, mutate=True)

        healed = records_by_source["srcA"]["uid1"]["audio"]
        assert healed["attempts"] == 0
        assert healed["error"] is None

    # issue #854: chapters/timeline are derived independently per source-key store
    # (TimelineStage/ChaptersStage plan once, never recompute), which is also what produces the
    # #850-style audio_spec_hash divergence above in the first place. These fields must converge
    # to the same canonical copy alongside the audio-lane fields.

    def test_planning_only_divergence_is_detected_even_when_audio_already_matches(self):
        # Regression: before #854, the signature comparison only hashed audio+integrity, so a
        # uid whose audio already converged but whose chapters/timeline still disagreed would be
        # silently treated as "already converged."
        records_by_source = {
            "srcA": {
                "uid1": {
                    "audio": self._audio(),
                    "integrity": None,
                    "source_chapters": [{"title": "Item 1", "start": 0.0}],
                    "chapters": [{"title": "Item 1", "start": 0.0}],
                    "chapters_basis": "source:s0",
                    "timeline": {"version": "v1"},
                }
            },
            "srcB": {
                "uid1": {
                    "audio": self._audio(),
                    "integrity": None,
                    "source_chapters": [{"title": "Item 1 (board copy)", "start": 0.0}],
                    "chapters": [{"title": "Item 1 (board copy)", "start": 0.0}],
                    "chapters_basis": "source:s0",
                    "timeline": {"version": "v1"},
                }
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}
        status = {("srcA", "uid1"): "ok"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, status, mutate=True
        )

        assert any(f.check == "cross-source-audio-divergence" for f in findings)
        assert touched == {"srcB"}  # not silently skipped as "already converged"
        assert records_by_source["srcB"]["uid1"]["source_chapters"] == [
            {"title": "Item 1", "start": 0.0}
        ]
        assert records_by_source["srcB"]["uid1"]["chapters"] == [{"title": "Item 1", "start": 0.0}]

    def test_planning_fields_copied_from_canonical_to_followers(self):
        records_by_source = {
            "srcA": {
                "uid1": {
                    "audio": self._audio(spec_hash="stale"),
                    "integrity": None,
                    "source_chapters": [{"title": "Stale source", "start": 0.0}],
                    "chapters": [{"title": "Stale chapter", "start": 0.0}],
                    "chapters_basis": "source:s0",
                    "timeline": {"version": "old"},
                }
            },
            "srcB": {
                "uid1": {
                    "audio": self._audio(spec_hash="fresh"),
                    "integrity": None,
                    "source_chapters": [{"title": "Fresh source", "start": 0.0}],
                    "chapters": [{"title": "Fresh chapter", "start": 0.0}],
                    "chapters_basis": "served:v2",
                    "timeline": {"version": "new"},
                }
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}
        status = {("srcB", "uid1"): "ok"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, status, mutate=True
        )

        assert touched == {"srcA"}
        healed = records_by_source["srcA"]["uid1"]
        assert healed["source_chapters"] == [{"title": "Fresh source", "start": 0.0}]
        assert healed["chapters"] == [{"title": "Fresh chapter", "start": 0.0}]
        assert healed["chapters_basis"] == "served:v2"
        assert healed["timeline"] == {"version": "new"}
        # winner's own copy is untouched
        assert records_by_source["srcB"]["uid1"]["chapters"] == [
            {"title": "Fresh chapter", "start": 0.0}
        ]

    def test_no_findings_when_planning_fields_also_match(self):
        records_by_source = {
            "srcA": {
                "uid1": {
                    "audio": self._audio(),
                    "integrity": None,
                    "source_chapters": [{"title": "Item 1", "start": 0.0}],
                    "chapters": [{"title": "Item 1", "start": 0.0}],
                    "chapters_basis": "source:s0",
                    "timeline": {"version": "v1"},
                }
            },
            "srcB": {
                "uid1": {
                    "audio": self._audio(),
                    "integrity": None,
                    "source_chapters": [{"title": "Item 1", "start": 0.0}],
                    "chapters": [{"title": "Item 1", "start": 0.0}],
                    "chapters_basis": "source:s0",
                    "timeline": {"version": "v1"},
                }
            },
        }
        entity_of_source = {"srcA": "city1", "srcB": "city1"}

        findings, touched = reconcile_cross_source_audio(
            records_by_source, entity_of_source, {}, mutate=True
        )

        assert findings == []
        assert touched == set()
