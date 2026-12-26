"""Tests for citypods/concat.py: SwagitConcatPlanner (#122)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from citypods.concat import SwagitConcatPlanner, _probe_duration_url
from citypods.http import StopRequested
from citypods.models import Episode
from citypods.security import SecurityError
from citypods.timeline import timeline_digest

SEG_URL_0 = "https://swagit-video.granicus.com/archive/2014/01/21/616.h264.mp4"
SEG_URL_1 = "https://swagit-video.granicus.com/archive/2014/01/21/617.h264.mp4"
SEG_OBJS = [(SEG_URL_0, "Call to Order"), (SEG_URL_1, "Item 1")]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ctx(ffmpeg_binary="ffmpeg", timeout=None, source_cache=None):
    ctx = MagicMock()
    ctx.ffmpeg.binary = ffmpeg_binary
    ctx.ffmpeg.timeout_seconds = timeout
    ctx.ffmpeg.threads = None
    # No source cache → header-probe durations under the legacy ``stream-sample`` basis.
    ctx.source_cache = source_cache
    ctx.native_work_gate = None
    ctx.silence_noise_db = -40.0
    ctx.silence_min_served_seconds = 5.0
    ctx.silence_min_served_fraction = 0.02
    return ctx


def _make_city(provider="swagit"):
    city = MagicMock()
    city.provider = provider
    city.source = {
        "list_url": "https://dallastx.new.swagit.com/views/default",
        "body": "City Council",
    }
    return city


def _make_ep(media_kind="hls"):
    ep = MagicMock()
    ep.media_kind = media_kind
    ep.sources = []
    ep.hosted_audio_url = None
    ep.media_availability = None
    ep.chapters = []
    ep.chapters_basis = "source:s0"
    ep.links = {"canonical_video": "https://dallastx.new.swagit.com/videos/201667"}
    return ep


def _make_provider(seg_objs=SEG_OBJS):
    provider = MagicMock()
    provider.fetch_segment_objects.return_value = seg_objs
    return provider


# ---------------------------------------------------------------------------
# Guard conditions
# ---------------------------------------------------------------------------


class TestGuards:
    def test_skips_non_swagit_provider(self):
        planner = SwagitConcatPlanner()
        city = _make_city(provider="civicplus")
        result = planner.plan(_make_provider(), city, _make_ep(), _make_ctx(), None)
        assert result is None

    def test_skips_non_hls_episode(self):
        planner = SwagitConcatPlanner()
        result = planner.plan(
            _make_provider(), _make_city(), _make_ep(media_kind="direct"), _make_ctx(), None
        )
        assert result is None

    def test_skips_when_ffmpeg_not_installed(self):
        planner = SwagitConcatPlanner()
        with patch("citypods.concat.shutil.which", return_value=None):
            result = planner.plan(_make_provider(), _make_city(), _make_ep(), _make_ctx(), None)
        assert result is None

    def test_skips_modern_meeting(self):
        """fetch_segment_objects returns None → modern keyed meeting → pass through."""
        planner = SwagitConcatPlanner()
        provider = _make_provider(seg_objs=None)
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch("citypods.concat._probe_duration_url", return_value=1800.0),
        ):
            result = planner.plan(provider, _make_city(), _make_ep(), _make_ctx(), None)
        assert result is None

    def test_skips_single_segment(self):
        """One segment → single-segment keyless → resolve_media_url handles it."""
        planner = SwagitConcatPlanner()
        provider = _make_provider(seg_objs=[(SEG_URL_0, "Full Meeting")])
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch("citypods.concat._probe_duration_url", return_value=3600.0),
        ):
            result = planner.plan(provider, _make_city(), _make_ep(), _make_ctx(), None)
        assert result is None

    def test_defers_when_probe_fails(self):
        """If any segment duration probe returns None, planner returns None (defer)."""
        planner = SwagitConcatPlanner()
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch("citypods.concat._probe_duration_url", return_value=None),
        ):
            result = planner.plan(_make_provider(), _make_city(), _make_ep(), _make_ctx(), None)
        assert result is None

    def test_probe_failure_records_segment_index(self):
        """The failure is recorded against the specific segment that failed to probe."""
        planner = SwagitConcatPlanner()
        ep = _make_ep()
        # First segment probes fine, second fails → code should identify segment 1.
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch("citypods.concat._probe_duration_url", side_effect=[1800.0, None]),
            patch("citypods.concat.record_materialize_failure") as mock_record,
        ):
            result = planner.plan(_make_provider(), _make_city(), ep, _make_ctx(), None)
        assert result is None
        assert mock_record.call_args.args == (ep, "concat-probe:s1")

    def test_defers_when_provider_raises(self):
        """Network failure in fetch_segment_objects → return None (defer, not error)."""
        from citypods.providers.base import ProviderError

        planner = SwagitConcatPlanner()
        provider = MagicMock()
        provider.fetch_segment_objects.side_effect = ProviderError("network down")
        with patch("citypods.concat.shutil.which", return_value="ffmpeg"):
            result = planner.plan(provider, _make_city(), _make_ep(), _make_ctx(), None)
        assert result is None

    def test_defers_without_recording_failure_when_probe_stop_requested(self):
        """The run's wall-clock budget expiring mid-probe is not a source failure: no backoff
        should be recorded for it (#120-style false penalty)."""
        planner = SwagitConcatPlanner()
        ep = _make_ep()
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch("citypods.concat._probe_duration_url", side_effect=StopRequested("stopped")),
            patch("citypods.concat.record_materialize_failure") as mock_record,
        ):
            result = planner.plan(_make_provider(), _make_city(), ep, _make_ctx(), None)
        assert result is None
        mock_record.assert_not_called()

    def test_probe_called_with_ctx_stop(self):
        planner = SwagitConcatPlanner()
        ctx = _make_ctx()
        ctx.stop = lambda: False
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch("citypods.concat._probe_duration_url", return_value=1800.0) as mock_probe,
        ):
            planner.plan(_make_provider(), _make_city(), _make_ep(), ctx, None)
        assert mock_probe.call_args.kwargs["stop"] is ctx.stop

    def test_provider_raises_records_fetch_failure(self):
        from citypods.providers.base import ProviderError

        planner = SwagitConcatPlanner()
        provider = MagicMock()
        ep = _make_ep()
        provider.fetch_segment_objects.side_effect = ProviderError("network down")
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch("citypods.concat.record_materialize_failure") as mock_record,
        ):
            result = planner.plan(provider, _make_city(), ep, _make_ctx(), None)
        assert result is None
        mock_record.assert_called_once_with(ep, "concat-fetch")


# ---------------------------------------------------------------------------
# Timeline construction
# ---------------------------------------------------------------------------


class TestTimelineConstruction:
    def _run(self, seg_objs=SEG_OBJS, durations=(1800.0, 2700.0)):
        planner = SwagitConcatPlanner()
        ep = _make_ep()
        dur_iter = iter(durations)
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch(
                "citypods.concat._probe_duration_url", side_effect=lambda *a, **kw: next(dur_iter)
            ),
        ):
            tl = planner.plan(_make_provider(seg_objs), _make_city(), ep, _make_ctx(), None)
        return tl, ep

    def test_returns_non_identity_timeline(self):
        tl, _ = self._run()
        assert tl is not None
        assert timeline_digest(tl) != ""  # non-identity → will encode via filter_complex

    def test_timeline_has_correct_segment_count(self):
        tl, _ = self._run()
        assert len(tl.segments) == 2

    def test_served_offsets_are_cumulative(self):
        tl, _ = self._run(durations=(1800.0, 2700.0))
        s0, s1 = tl.segments
        assert s0.served_start == 0.0
        assert s0.served_end == 1800.0
        assert s1.served_start == 1800.0
        assert s1.served_end == 4500.0

    def test_each_source_spans_full_duration(self):
        """source_start=0, source_end=duration for each segment (full copy, no trim)."""
        tl, _ = self._run(durations=(1800.0, 2700.0))
        for seg, dur in zip(tl.segments, (1800.0, 2700.0), strict=True):
            assert seg.source_start == 0.0
            assert seg.source_end == dur

    def test_source_ids_are_sequential(self):
        tl, _ = self._run()
        assert [s.source_id for s in tl.segments] == ["s0", "s1"]

    def test_ep_sources_populated(self):
        _, ep = self._run()
        assert len(ep.sources) == 2
        assert ep.sources[0].id == "s0"
        assert ep.sources[0].ref == SEG_URL_0
        assert ep.sources[0].provider == "swagit"
        assert ep.sources[0].media_kind == "direct"
        assert ep.sources[0].duration == 1800.0
        assert ep.sources[1].id == "s1"
        assert ep.sources[1].ref == SEG_URL_1

    def test_ep_sources_watch_url_from_links(self):
        _, ep = self._run()
        assert ep.sources[0].watch_url == "https://dallastx.new.swagit.com/videos/201667"


# ---------------------------------------------------------------------------
# Chapter construction
# ---------------------------------------------------------------------------


class TestChapterConstruction:
    def _run(self, seg_objs=SEG_OBJS, durations=(1800.0, 2700.0)):
        planner = SwagitConcatPlanner()
        ep = _make_ep()
        dur_iter = iter(durations)
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch(
                "citypods.concat._probe_duration_url", side_effect=lambda *a, **kw: next(dur_iter)
            ),
        ):
            planner.plan(_make_provider(seg_objs), _make_city(), ep, _make_ctx(), None)
        return ep

    def test_chapters_set_from_segment_titles(self):
        ep = self._run()
        assert [c["title"] for c in ep.chapters] == ["Call to Order", "Item 1"]

    def test_chapters_at_cumulative_served_offsets(self):
        ep = self._run(durations=(1800.0, 2700.0))
        assert ep.chapters[0]["start"] == 0.0
        assert ep.chapters[0]["end"] == 1800.0
        assert ep.chapters[1]["start"] == 1800.0
        assert ep.chapters[1]["end"] == 4500.0

    def test_chapters_basis_marked_served(self):
        ep = self._run()
        assert ep.chapters_basis == "served"
        assert ep.source_chapters == []

    def test_no_chapters_when_titles_empty(self):
        """Segments with empty titles produce no chapters."""
        seg_objs = [(SEG_URL_0, ""), (SEG_URL_1, "")]
        planner = SwagitConcatPlanner()
        ep = _make_ep()
        dur_iter = iter([1800.0, 2700.0])
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch(
                "citypods.concat._probe_duration_url", side_effect=lambda *a, **kw: next(dur_iter)
            ),
        ):
            planner.plan(_make_provider(seg_objs), _make_city(), ep, _make_ctx(), None)
        # ep.chapters should not have been overwritten (stays as MagicMock default or [])
        assert ep.chapters_basis != "served"


# ---------------------------------------------------------------------------
# _probe_duration_url (unit)
# ---------------------------------------------------------------------------


class TestProbeDurationUrl:
    @pytest.fixture(autouse=True)
    def _bypass_ssrf_gate(self):
        """These tests exercise the ffprobe-invocation/output-parsing logic in isolation; the
        SSRF gate (validate_source_url) has its own dedicated tests below."""
        with patch("citypods.concat.validate_source_url"):
            yield

    def test_acquires_host_slot_before_distributed_lease(self):
        """Match the global media lock order so concat probes cannot deadlock source-cache work."""
        events = []

        @contextmanager
        def held(name):
            """Record context-manager acquisition and release order."""
            events.append(f"enter:{name}")
            try:
                yield
            finally:
                events.append(f"exit:{name}")

        def host_slot(*_args, **_kwargs):
            """Return the recorded process-local host slot."""
            return held("host")

        def distributed_slots(*_args, **_kwargs):
            """Return the recorded cross-shard distributed lease."""
            return held("distributed")

        host_limiter = MagicMock()
        host_limiter.slot.side_effect = host_slot
        lease_pool = MagicMock()
        lease_pool.slots.side_effect = distributed_slots

        with (
            patch("citypods.concat.HOST_LIMITER", host_limiter),
            patch("citypods.concat.DISTRIBUTED_PROVIDER_LEASES", lease_pool),
            patch("citypods.concat.subprocess.run") as mock_run,
        ):
            mock_run.return_value.stdout = "3600\n"
            assert _probe_duration_url(SEG_URL_0) == 3600.0

        assert events == [
            "enter:host",
            "enter:distributed",
            "exit:distributed",
            "exit:host",
        ]

    def test_returns_float_on_success(self):
        with patch("citypods.concat.subprocess.run") as mock_run:
            mock_run.return_value.stdout = "3600.123456\n"
            result = _probe_duration_url("http://example.com/file.mp4")
        assert result == pytest.approx(3600.123456)

    def test_probe_sends_browser_user_agent(self):
        from citypods.http import USER_AGENT

        with patch("citypods.concat.subprocess.run") as mock_run:
            mock_run.return_value.stdout = "3600\n"
            _probe_duration_url("https://swagit-video.granicus.com/archive/x.mp4")

        argv = mock_run.call_args.args[0]
        assert "-user_agent" in argv
        assert argv[argv.index("-user_agent") + 1] == USER_AGENT

    def test_returns_none_on_empty_output(self):
        with patch("citypods.concat.subprocess.run") as mock_run:
            mock_run.return_value.stdout = ""
            result = _probe_duration_url("http://example.com/file.mp4")
        assert result is None

    def test_returns_none_on_subprocess_error(self):
        import subprocess

        err = subprocess.CalledProcessError(1, "ffprobe")
        with patch("citypods.concat.subprocess.run", side_effect=err):
            result = _probe_duration_url("http://example.com/file.mp4")
        assert result is None

    def test_returns_none_on_timeout(self):
        import subprocess

        err = subprocess.TimeoutExpired("ffprobe", 30)
        with patch("citypods.concat.subprocess.run", side_effect=err):
            result = _probe_duration_url("http://example.com/file.mp4", timeout=30)
        assert result is None

    def test_uses_ffprobe_binary_from_ffmpeg_path(self):
        """When ffmpeg_binary is 'ffmpeg', ffprobe binary is 'ffprobe'."""
        with patch("citypods.concat.subprocess.run") as mock_run:
            mock_run.return_value.stdout = "100.0"
            _probe_duration_url("http://x.com/f.mp4", ffprobe="ffprobe")
            cmd = mock_run.call_args[0][0]
        assert cmd[0] == "ffprobe"

    def test_stop_firing_raises_before_running_ffprobe(self):
        """A stop predicate that's already true must abort a queued host-rate-limit wait (and
        never call ffprobe) rather than block until the holder releases the slot."""
        import threading

        from citypods.http import HOST_LIMITER

        url = "https://archive-video.granicus.com/x.mp4"
        HOST_LIMITER.configure({"granicus.com": 1})
        holder_released = threading.Event()

        def hold():
            with HOST_LIMITER.slot(url):
                holder_released.wait(timeout=2.0)

        t = threading.Thread(target=hold)
        t.start()
        try:
            with patch("citypods.concat.subprocess.run") as mock_run:
                with pytest.raises(StopRequested):
                    _probe_duration_url(url, stop=lambda: True)
            mock_run.assert_not_called()
        finally:
            holder_released.set()
            t.join()
            HOST_LIMITER.configure({})


class TestProbeDurationUrlSsrfGate:
    """MR-CP-01/C3: this was previously the one ffprobe call in the tree with no SSRF gate at
    all — url is a page-scraped Swagit dfile URL, not implicitly trusted."""

    def test_validates_url_before_running_ffprobe(self):
        with (
            patch("citypods.concat.validate_source_url") as mock_validate,
            patch("citypods.concat.subprocess.run") as mock_run,
        ):
            mock_run.return_value.stdout = "3600\n"
            assert _probe_duration_url(SEG_URL_0) == 3600.0
        mock_validate.assert_called_once_with(SEG_URL_0, resolve=True)

    def test_blocked_url_returns_none_without_running_ffprobe(self):
        with (
            patch("citypods.concat.validate_source_url", side_effect=SecurityError("blocked")),
            patch("citypods.concat.subprocess.run") as mock_run,
        ):
            result = _probe_duration_url("https://169.254.169.254/x.mp4")
        assert result is None
        mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# Decoded segment durations (Austin Parks 2009-11-24: truncated upstream segment)
# ---------------------------------------------------------------------------


def _verdict(confirmed: bool):
    verdict = MagicMock()
    verdict.is_confirmed_partial.return_value = confirmed
    return verdict


class TestDecodedSegmentDurations:
    """With a source cache the EDL is planned on each segment's decoded length, not its header."""

    def _run(self, *, header=(1800.0, 2700.0), decoded=(1800.0, 2700.0), verdict=None, local=True):
        planner = SwagitConcatPlanner()
        ep = _make_ep()
        ep.uid = "uid1"
        ep.timeline_defer_reason = ""
        cache = MagicMock()
        cache.get_or_fetch.side_effect = lambda key, url, **kw: (
            f"/tmp/{key.replace(':', '-')}.mka" if local else None
        )
        ctx = _make_ctx(source_cache=cache)
        header_iter = iter(header)
        decoded_iter = iter(decoded)
        with (
            patch("citypods.concat.shutil.which", return_value="ffmpeg"),
            patch(
                "citypods.concat._probe_duration_url",
                side_effect=lambda *a, **kw: next(header_iter),
            ),
            patch(
                "citypods.silence.measure_decoded_duration",
                side_effect=lambda *a, **kw: next(decoded_iter),
            ),
            patch("citypods.silence._stamp_availability", return_value=verdict) as mock_stamp,
            patch("citypods.concat._validate_segment_decodes", return_value=True),
            patch("citypods.media.record_materialize_failure") as mock_record_media,
            patch("citypods.concat.record_materialize_failure") as mock_record,
        ):
            tl = planner.plan(_make_provider(), _make_city(), ep, ctx, None)
        return tl, ep, cache, mock_stamp, mock_record, mock_record_media

    def test_segments_fetched_under_audio_stage_concat_cache_keys(self):
        _, _, cache, *_ = self._run()
        keys = [call.args[0] for call in cache.get_or_fetch.call_args_list]
        assert keys == ["uid1:s0", "uid1:s1"]

    def test_healthy_segments_plan_on_decoded_basis(self):
        tl, ep, _, mock_stamp, *_ = self._run(decoded=(1799.98, 2700.02))
        assert [src.duration_basis for src in ep.sources] == ["decoded", "decoded"]
        assert [src.duration for src in ep.sources] == [1799.98, 2700.02]
        assert tl.segments[-1].served_end == pytest.approx(4500.0)
        assert mock_stamp.call_args.args[1] == "playable"

    def test_unconfirmed_short_segment_defers_without_touching_sources(self):
        tl, ep, _, mock_stamp, _, mock_record_media = self._run(
            header=(55.008, 429.76), decoded=(55.008, 51.84), verdict=_verdict(False)
        )
        assert tl is None
        assert ep.sources == []
        assert ep.timeline_defer_reason == "deferred_partial_source"
        assert mock_stamp.call_args.args[1] == "partial"
        assert mock_record_media.call_args.args == (ep, "timeline-partial-source")

    def test_confirmed_short_segment_plans_on_decoded_length(self):
        """The EDL, chapters and render must all agree on the 51.84s the file actually holds."""
        tl, ep, *_ = self._run(
            header=(55.008, 429.76), decoded=(55.008, 51.84), verdict=_verdict(True)
        )
        assert tl is not None
        assert tl.segments[1].source_end == 51.84
        assert tl.segments[-1].served_end == pytest.approx(55.008 + 51.84)
        assert ep.chapters[-1]["end"] == pytest.approx(55.008 + 51.84)

    def test_cache_miss_defers_and_records_segment(self):
        tl, ep, _, _, mock_record, _ = self._run(local=False)
        assert tl is None
        assert mock_record.call_args.args == (ep, "concat-cache:s0")

    def test_decode_failure_defers_and_records_segment(self):
        tl, ep, _, _, mock_record, _ = self._run(decoded=(1800.0, None))
        assert tl is None
        assert mock_record.call_args.args == (ep, "concat-decode:s1")


def test_measure_decoded_duration_sees_through_truncated_mp4_header(tmp_path):
    """Integration: an MP4 whose mdat is cut short keeps a full-length header; only a decode
    reveals the real length (the Austin Parks failure mode)."""
    import shutil
    import subprocess

    from citypods.silence import measure_decoded_duration

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg/ffprobe not installed")
    full = tmp_path / "full.mp4"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=f=440:r=32000:d=60",
            "-c:a", "aac", "-movflags", "+faststart", str(full),
        ],
        check=True,
    )  # fmt: skip
    data = full.read_bytes()
    truncated = tmp_path / "truncated.mp4"
    truncated.write_bytes(data[: len(data) // 4])
    header = float(
        subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=duration", "-of", "csv=p=0", str(truncated)],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    )  # fmt: skip
    decoded = measure_decoded_duration(str(truncated))
    assert header == pytest.approx(60.0, abs=0.1)
    assert decoded is not None
    assert decoded < 0.5 * header
    assert measure_decoded_duration(str(full)) == pytest.approx(60.0, abs=0.1)


def test_a_video_only_part_is_a_probe_failure():
    """A container duration without an audio stream cannot be concatenated."""
    run = MagicMock()
    run.return_value.stdout = '{"streams": [], "format": {"duration": "2288.05"}}'
    with (
        patch("citypods.concat.validate_source_url"),
        patch("citypods.concat.subprocess.run", run),
    ):
        assert _probe_duration_url(SEG_URL_0, "ffprobe") is None


# ---------------------------------------------------------------------------
# Publishing a meeting without its unreadable parts (#2781)
# ---------------------------------------------------------------------------

THREE_PARTS = [(f"https://swagit-video.granicus.com/{n}.mp4", f"Item {n}") for n in (1, 2, 3)]


def _episode():
    return Episode(
        guid="201857",
        uid="uid1",
        title="Town hall",
        published=datetime(2016, 12, 14, tzinfo=UTC),
        video_url="https://dallastx.new.swagit.com/videos/201857/download",
        media_kind="hls",
    )


def _plan(ep, durations, parts=THREE_PARTS):
    """Plan once; ``durations`` maps a part URL to its probed length (``None`` = unreadable)."""
    with (
        patch("citypods.concat.shutil.which", return_value="ffmpeg"),
        patch(
            "citypods.concat._probe_duration_url",
            side_effect=lambda url, *a, **kw: durations.get(url, 600.0),
        ),
    ):
        return SwagitConcatPlanner().plan(
            _make_provider(parts), _make_city(), ep, _make_ctx(), None
        )


def test_an_unreadable_part_is_left_out_once_a_second_run_confirms_it():
    ep = _episode()
    bad = {THREE_PARTS[1][0]: None}

    assert _plan(ep, bad) is None
    assert ep.media_availability.is_suspected_partial()
    assert ep.materialize_error == "concat-probe:s1"
    assert ep.sources == []

    timeline = _plan(ep, bad)
    assert ep.media_availability.is_confirmed_partial()
    assert [src.id for src in ep.sources] == ["s0", "s2"]
    assert [seg.source_id for seg in timeline.segments] == ["s0", "s2"]
    assert timeline.segments[-1].served_end == 1200.0
    assert [chapter["title"] for chapter in ep.chapters] == ["Item 1", "Item 3"]
    assert ep.materialize_error is None and ep.materialize_attempts == 0


def test_a_different_bad_part_does_not_confirm_the_first():
    ep = _episode()
    assert _plan(ep, {THREE_PARTS[1][0]: None}) is None
    assert _plan(ep, {THREE_PARTS[2][0]: None}) is None
    assert ep.media_availability.is_suspected_partial()


def test_a_meeting_mostly_unreadable_is_not_published():
    ep = _episode()
    bad = {THREE_PARTS[0][0]: None, THREE_PARTS[1][0]: None}
    for _ in range(2):
        assert _plan(ep, bad) is None
    assert ep.media_availability is None
    assert ep.materialize_error.startswith("concat-probe:")


def test_hosted_audio_never_loses_a_part_on_a_recheck():
    ep = _episode()
    assert _plan(ep, {}) is not None
    ep.hosted_audio_url = "https://audio.example/x.mp3"
    for _ in range(2):
        assert _plan(ep, {THREE_PARTS[1][0]: None}) is None
    assert [src.id for src in ep.sources] == ["s0", "s1", "s2"]
    assert ep.media_availability is None  # nothing is concluded from the bad fetch


def test_a_recheck_keeps_the_confirmation_for_the_same_bad_part_only():
    ep = _episode()
    bad = {THREE_PARTS[1][0]: None}
    _plan(ep, bad)
    _plan(ep, bad)
    assert _plan(ep, bad) is not None
    assert ep.media_availability.is_confirmed_partial()
    assert _plan(ep, {THREE_PARTS[0][0]: None}) is None
    assert ep.media_availability.is_suspected_partial()
