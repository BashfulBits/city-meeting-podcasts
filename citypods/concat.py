"""Concat planner for legacy multi-segment Swagit meetings (#122).

Older Swagit meetings whose ``/download`` redirect is keyless expose multiple direct-MP4 segment
URLs (``dfile`` fields in the video-page inline JSON).  Each segment is one agenda item; together
they form one full meeting.  :class:`SwagitConcatPlanner` detects these, probes each segment's
duration, and emits a multi-source :class:`~citypods.timeline.Timeline` that the generalized
encoder (INFRA-3) renders via its existing ``filter_complex`` concat path.

The planner also builds served-time chapter markers directly from the segment titles and
cumulative offsets, bypassing the per-segment timestamp ambiguity that would arise if
``RemapStage`` tried to remap source-time ``playerControl`` anchors across multiple sources.

Chapter limitation (TODO #122-v2): sub-chapter granularity within a segment (e.g. individual
motions timestamped inside a single agenda-item video) is not captured here.  The planner sets
one chapter per segment at its served-time start.  Richer per-segment chapter scraping requires
knowing which ``playerControl`` anchors belong to which source, which in turn requires inspecting
a live multi-segment Swagit page to determine whether their ``data-ts`` values are per-segment
or cumulative.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from fractions import Fraction

from citypods.http import HOST_LIMITER, USER_AGENT, StopRequested
from citypods.media import (
    _validate_segment_decodes,
    clear_materialize_failure,
    record_materialize_failure,
)
from citypods.models import City, Episode
from citypods.provider_leases import DISTRIBUTED_PROVIDER_LEASES
from citypods.security import SecurityError, validate_source_url
from citypods.timeline import Segment, SourceMedia, Timeline


def _probe_duration_url(
    url: str,
    ffprobe: str = "ffprobe",
    timeout: float | None = None,
    *,
    stop: Callable[[], bool] | None = None,
) -> float | None:
    """Return a remote URL's stream-clock duration in seconds via ffprobe, or ``None`` on failure.

    Raises :class:`~citypods.http.StopRequested` (rather than returning ``None``) if the run's
    wall-clock budget expires while queued on the rate-limit/lease wait — the caller distinguishes
    that from a genuine probe failure so it doesn't record a materialize-failure backoff for it.
    """
    # This is the one ffprobe call in the tree that previously had no SSRF gate at all — url is
    # a page-scraped Swagit ``dfile`` URL, not implicitly trusted (MR-CP-01/C3). Treat a blocked
    # URL the same as any other probe failure (the caller records a materialize-failure and defers).
    try:
        validate_source_url(url, resolve=True)
    except SecurityError:
        return None
    # Keep the acquisition order identical to every other media subprocess path (#342). Acquiring
    # the distributed lease first can deadlock against a source-cache worker that already holds the
    # process-local slot while waiting for that lease.
    with HOST_LIMITER.slot(url, stop=stop), DISTRIBUTED_PROVIDER_LEASES.slots([url], stop=stop):
        try:
            out = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-user_agent",
                    USER_AGENT,
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "format=duration:stream=duration_ts,time_base,duration",
                    "-of",
                    "json",
                    url,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout,
            ).stdout.strip()
            if not out:
                return None
            # Unit tests historically patched ffprobe with a plain duration line. Keep accepting
            # that while production uses JSON so stream duration_ts wins over format.duration.
            if not out.startswith("{"):
                return float(out)
            data = json.loads(out)
            streams = data.get("streams") or []
            # A video-only part has a container duration but nothing to concatenate: planning it
            # fails every render with "matches no streams".
            if "streams" in data and not streams:
                return None
            if streams and isinstance(streams[0], dict):
                stream = streams[0]
                duration_ts = stream.get("duration_ts")
                time_base = stream.get("time_base")
                if duration_ts is not None and time_base:
                    duration = int(duration_ts) * Fraction(str(time_base))
                    if duration > 0:
                        return float(duration)
                stream_duration = stream.get("duration")
                if stream_duration:
                    duration = float(stream_duration)
                    return duration if duration > 0 else None
            raw = (data.get("format") or {}).get("duration")
            if raw:
                duration = float(raw)
                return duration if duration > 0 else None
            return None
        except (
            subprocess.TimeoutExpired,
            subprocess.CalledProcessError,
            OSError,
            ValueError,
            TypeError,
            json.JSONDecodeError,
        ):
            return None


def _read_segment(ep: Episode, i: int, url: str, header: float, ctx) -> tuple[float, str] | str:
    """One probed part's ``(duration, basis)``, or why it cannot be used.

    The header probe only proves the part is reachable and well-formed; it is not the playable
    length. With a source cache the part is fetched under the same ``f"{uid}:{source_id}"`` key
    :meth:`~citypods.media.SourceCache.get_or_fetch_concat` uses (so AudioStage renders from these
    exact copies), measured on the decoded sample clock ``SilencePlanner`` plans on (GH#702), and
    decode-validated the way the render will be. Header durations alone made the EDL claim audio a
    truncated upstream part does not contain (Austin Parks 2009-11-24: 9150.112s vs 8772.192s).

    Raises :class:`~citypods.http.StopRequested` when the run's budget expires.
    """
    cache = getattr(ctx, "source_cache", None)
    uid = str(ep.uid or ep.guid or "")
    if cache is None or not uid:
        return header, "stream-sample"
    from citypods.silence import measure_decoded_duration

    ffmpeg_binary = getattr(ctx.ffmpeg, "binary", "ffmpeg")
    stop = getattr(ctx, "stop", None)
    local = cache.get_or_fetch(f"{uid}:s{i}", url)
    if local is None:
        return "cache"
    gate = getattr(ctx, "native_work_gate", None)
    if gate is not None and not gate.acquire(kind="audio", label=uid, stop=stop):
        raise StopRequested("concat planner: no native-work slot")  # budget, not the source
    try:
        dur = measure_decoded_duration(
            str(local),
            ffmpeg_binary,
            timeout=getattr(ctx.ffmpeg, "timeout_seconds", None),
            threads=getattr(ctx.ffmpeg, "threads", None),
        )
        if (
            dur is None
            or dur <= 0
            or not _validate_segment_decodes(local, ffmpeg_binary, stop=stop)
        ):
            return "decode"
    finally:
        if gate is not None:
            gate.release(kind="audio")
    if abs(dur - header) > 1.0:
        print(
            f"[enrich] concat segment decoded length differs from header "
            f"uid={uid} segment=s{i} header={header:.3f}s decoded={dur:.3f}s",
            flush=True,
        )
    return dur, "decoded"


def _publishable(readable: int, total: int) -> bool:
    """Whether enough of a meeting reads to publish it without the rest.

    At least half the parts, and at least two: a one-part timeline is planned by ``SilencePlanner``,
    which would not know parts were left out. Below that it looks like an outage, not a bad part.
    """
    return readable >= 2 and 2 * readable >= total


def _judge_parts(ep: Episode, unreadable: dict[int, str], short: list[str], ctx) -> bool:
    """Stamp the availability verdict for this run's parts; ``True`` when the plan may be written.

    Missing or too-short audio is publishable (with the partial notice) only once a second run
    finds the same parts wrong (GH#851).
    """
    from citypods.silence import (
        DEFER_PARTIAL_SOURCE,
        _availability_profile,
        _defer_timeline_plan,
        _stamp_availability,
    )

    profile = _availability_profile(ctx)
    if not unreadable and not short:
        if getattr(ctx, "source_cache", None) is not None:
            _stamp_availability(ep, "playable", profile)
        return True
    problems = []
    if unreadable:
        problems.append("parts left out: " + ", ".join(f"s{i}" for i in sorted(unreadable)))
    if short:
        problems.append("concat segment short: " + "; ".join(short))
    reason = "; ".join(problems)
    prior = ep.media_availability
    # A confirmation only counts for the same problem seen again.
    if prior is not None and prior.partial_confirmations and prior.reason != reason:
        ep.media_availability = None
    verdict = _stamp_availability(ep, "partial", profile, reason=reason)
    if verdict is not None and verdict.is_confirmed_partial():
        return True
    code = "timeline-partial-source"
    if unreadable:
        first = min(unreadable)
        code = f"concat-{unreadable[first]}:s{first}"
    _defer_timeline_plan(ep, DEFER_PARTIAL_SOURCE, failure_code=code, detail=reason)
    return False


class SwagitConcatPlanner:
    """TimelinePlanner that materializes legacy multi-segment Swagit meetings (#122).

    Registered before :class:`~citypods.silence.SilencePlanner` in
    :class:`~citypods.stages.TimelineStage`.  ``SilencePlanner`` skips any episode with
    ``len(ep.sources) > 1`` so the two planners don't conflict.

    Detection is Swagit-specific (keyless ``/download`` redirect + ``dfile`` page scrape).  All
    downstream rendering — ``filter_complex``, :func:`~citypods.media.materialize_audio`, the clip
    service — is provider-agnostic and already handles multi-source timelines.
    """

    name = "swagit-concat"
    version = "1"

    def plan(
        self,
        provider,
        city: City,
        ep: Episode,
        ctx,
        current: Timeline | None,
    ) -> Timeline | None:
        """Return a concat Timeline for keyless multi-segment Swagit meetings, or ``None``.

        Returns ``None`` (pass-through) when:
          - not a Swagit source;
          - not an HLS episode (nothing to re-host);
          - ffmpeg/ffprobe not installed (e.g. PR-preview CI);
          - the meeting is modern (keyed ``/download``) or has ≤1 segment;
          - any duration probe fails (deferred; backoff handles retry).

        A part that cannot be read (missing, no audio stream, corrupt) is left out once a second
        run confirms it, if :func:`_publishable` still holds; the meeting is then published with
        the partial notice.

        On success, mutates ``ep.sources`` and ``ep.chapters``/``ep.chapters_basis`` in place
        and returns the concat Timeline.  :class:`~citypods.stages.TimelineStage` stamps the
        planner-set version onto it before persisting.
        """
        if city.provider != "swagit":
            return None
        if ep.media_kind != "hls":
            return None

        ffmpeg_binary = getattr(ctx.ffmpeg, "binary", "ffmpeg")
        if not shutil.which(ffmpeg_binary):
            return None

        try:
            seg_objs = provider.fetch_segment_objects(ep, city.source)
        except Exception as exc:  # noqa: BLE001
            record_materialize_failure(ep, "concat-fetch")
            print(f"[enrich] concat planner fetch failed for {ep.uid or ep.guid}: {exc}")
            return None

        if seg_objs is None or len(seg_objs) <= 1:
            return None  # modern meeting or single-segment: normal path handles it

        ffprobe = (
            "ffprobe" if ffmpeg_binary == "ffmpeg" else ffmpeg_binary.replace("ffmpeg", "ffprobe")
        )
        timeout = getattr(ctx.ffmpeg, "timeout_seconds", None)

        unreadable: dict[int, str] = {}
        parts: dict[int, tuple[float, float, str]] = {}  # index -> header, duration, basis
        total = len(seg_objs)
        try:
            for i, (url, _) in enumerate(seg_objs):
                header = _probe_duration_url(url, ffprobe, timeout=timeout, stop=ctx.stop)
                if header is None:
                    unreadable[i] = "probe"
                else:
                    read = _read_segment(ep, i, url, header, ctx)
                    if isinstance(read, str):
                        unreadable[i] = read
                    else:
                        parts[i] = (header, *read)
                if unreadable and not _publishable(total - len(unreadable), total):
                    # Record which segment failed so diagnostics target the actual failure.
                    first = min(unreadable)
                    record_materialize_failure(
                        ep,
                        f"concat-{unreadable[first]}:s{first}",
                        detail=f"{len(unreadable)} of {total} parts unreadable: {url}",
                    )
                    return None
        except StopRequested:
            # The run's wall-clock budget expired while queued, not a source failure — defer
            # without recording a backoff (#120).
            return None

        from citypods.silence import (
            _SOURCE_TRUNCATION_MIN_RATIO,
            _availability_profile,
            _stamp_availability,
        )

        previous = [src.id for src in ep.sources]
        kept = [f"s{i}" for i in parts]
        # Hosted audio never loses a part on a later check: that would swap a fuller recording for
        # a shorter one because of one bad fetch.
        if ep.hosted_audio_url and len(previous) > 1 and not set(previous) <= set(kept):
            # Not evidence either way; only move the recheck clock on.
            _stamp_availability(ep, "transport_failed", _availability_profile(ctx))
            return None

        # GH#851: a decode far short of the part's own header is a truncated fetch or an
        # incomplete upstream file.
        short = [
            f"s{i} decoded {dur:.1f}s of {header:.1f}s"
            for i, (header, dur, _) in parts.items()
            if dur < _SOURCE_TRUNCATION_MIN_RATIO * header
        ]
        # A recheck of a meeting already published without these parts is not a new finding.
        prior = ep.media_availability
        if previous == kept and len(kept) < total and prior and prior.is_confirmed_partial():
            _stamp_availability(ep, "partial", _availability_profile(ctx), reason=prior.reason)
        elif not _judge_parts(ep, unreadable, short, ctx):
            return None

        sources = [
            SourceMedia(
                id=f"s{i}",
                provider="swagit",
                ref=seg_objs[i][0],
                media_kind="direct",
                duration=dur,
                watch_url=(ep.links or {}).get("canonical_video"),
                duration_basis=basis,
            )
            for i, (_, dur, basis) in parts.items()
        ]
        # A changed set of parts answers the failure that was stored, so encode without waiting
        # out its backoff. The same set keeps the count, or a failing render would never settle.
        if previous != kept:
            clear_materialize_failure(ep)
        ep.sources = sources
        ep.source_chapters = []

        # Build served-time chapters: each segment is itself an agenda item whose title
        # starts at the cumulative offset where that segment's audio begins.
        chapters = []
        offset = 0.0
        titles = [seg_objs[i][1] for i in parts]
        durations = [src.duration for src in sources]
        for title, dur in zip(titles, durations, strict=True):
            if title:
                chapters.append({"start": offset, "end": offset + dur, "title": title})
            offset += dur
        if chapters:
            ep.chapters = chapters
            ep.chapters_basis = "served"  # already in served time; RemapStage skips

        # Build the concat Timeline: N consecutive full-source segments.
        segs: list[Segment] = []
        offset = 0.0
        for src, dur in zip(sources, durations, strict=True):
            segs.append(
                Segment(
                    served_start=offset,
                    served_end=offset + dur,
                    kind="source",
                    source_id=src.id,
                    source_start=0.0,
                    source_end=dur,
                )
            )
            offset += dur

        return Timeline(version="", segments=tuple(segs))
