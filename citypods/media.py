"""Audio materialization: source media -> M4A -> object storage.

Used for two cases:
  - CivicPlus/CivicMedia episodes (``media_kind == "hls"``): the only way to get a
    playable enclosure, since the source is tokenized/expiring HLS.
  - Granicus episodes when the city sets ``extract_audio: true``.

ffmpeg invocation is injectable (``FfmpegRunner``) so the pipeline is unit-testable
offline with a fake. A per-run ``budget`` caps how many *new* episodes are processed,
so a large first-time backfill is spread over successive scheduled runs rather than
blowing the Actions 6-hour job limit.

Timeline-aware rendering (INFRA-3, #144)
-----------------------------------------
``FfmpegRunner.extract_audio`` now accepts a ``Timeline | None`` and a ``sources_by_id``
dict (``source_id -> resolved_url``) instead of a bare ``source_url``.  The identity
path (``timeline is None`` or ``timeline_digest == ""``) uses the same copy/re-encode
args as before. Non-identity timelines are rendered via an ffmpeg ``filter_complex``
that assembles ``atrim``/``concat``/insert segments. The production speech profile
streams that program through high-pass/dynamic leveling/compression into a measured
FLAC, then applies final linear EBU R128 normalization in a bounded-memory second pass.
"""

from __future__ import annotations

import collections
import functools
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from citypods.chapters import episode_served_chapters
from citypods.durations import episode_source_duration_seconds, set_served_duration_seconds
from citypods.granicus_chunked import ChunkedDownloadError, download_verified
from citypods.granicus_proxy import redact_worker_endpoint, worker_fallback_command
from citypods.granicus_stream import (
    StreamRelayError,
    StreamTooLargeError,
    download_stream,
    relayable,
)
from citypods.http import (
    GRANICUS_STREAM_HOST,
    HOST_LIMITER,
    USER_AGENT,
    StopRequested,
    _redact_url,
    preflight_media_size,
    source_media_is_gone,
)
from citypods.integrity import REPAIR_AUDIO_REMATERIALIZE, needs_timeline_audio_repair
from citypods.models import City, Episode
from citypods.progress import PROGRESS
from citypods.provider_leases import DISTRIBUTED_PROVIDER_LEASES
from citypods.provider_transport import ProviderTransportTelemetry
from citypods.providers.base import ProviderError
from citypods.records import (
    AUDIO_HANDLING_REVISION,
    SOURCE_CHANGED_ERROR,
    _in_backoff,
    audio_spec_hash,
    source_key,
)
from citypods.resources import (
    MemoryReservation,
    NativeWorkGate,
    ResourceSnapshot,
    current_snapshot,
    format_bytes,
)
from citypods.security import (
    MediaSourceTooLargeError,
    SecurityError,
    redact_subprocess_command,
    redact_subprocess_text,
)
from citypods.storage.base import StorageBackend
from citypods.timeline import Segment, SourceMedia, Timeline, edl_duration, timeline_digest

CONTENT_TYPE = "audio/mp4"


class _Unset:
    """Sentinel distinguishing "argument not passed" from an explicit ``None`` (CodeRabbit review,
    2026-07-19). ``SourceCache.concat_timeout_seconds`` needs three distinct states — inherit the
    parent ``timeout_seconds`` budget, an explicit positive cap, or explicitly uncapped — and a
    plain ``None`` default can't tell "caller didn't pass this" apart from "caller passed None to
    mean uncapped"."""

    __slots__ = ()


_UNSET = _Unset()

# Truncation guard (issue #39). A throttled/rate-limited provider can return a short response that
# ffmpeg ``-c:a copy`` copies and exits 0 on — hosting a ~5-second clip of a multi-hour meeting that
# passes a naive "file size > 0" check (the H6b sharding regression: every sharded fetch "succeeded"
# in ~5s, zero real audio). When the source's duration is declared (Granicus itunes:duration,
# CivicClerk durationHrs/Min) we reject an encode shorter than this fraction of it — silence-trim +
# loudnorm never remove that much, so real meetings pass while a truncated stub is failed into the
# #120 backoff and retried (with the per-host cap now keeping the next fetch from being throttled).
# The ratio check needs a declared duration (Granicus itunes:duration, CivicClerk durationHrs/Min);
# the absolute byte floor below catches an empty/near-empty encode for ANY provider — including
# Swagit, which declares no duration (the first sharded cron run hosted 27 such 258-byte stubs).
_TRUNCATION_MIN_RATIO = 0.5
# A copy this far under its own source's audio track was cut off in transit. The margin covers
# priming packets and header rounding.
_CUT_OFF_MIN_SECONDS = 30.0
_CUT_OFF_MIN_FRACTION = 0.005
# Decoding a nine-hour meeting's audio takes a few minutes on a runner.
_STREAM_DECODE_TIMEOUT_S = 1800.0
# When a single-source timeline was measured on the decoded sample clock, the render is
# expected to reproduce the planned EDL to within a frame or two, so a larger shortfall means the
# fetched bytes ran out early. The ratio above cannot see that: a meeting cut 40s short of a 224s
# plan is 82% of it, was hosted, and then filed ``timeline-duration-mismatch`` (GH#3323/#3324).
# Kept above the ~1.0s tail shortfall seen on a few damaged 2016-17 Fort Worth recordings, which
# reproduces on every fetch and would otherwise back off forever.
_EDL_SHORTFALL_TOLERANCE_S = 2.0
# No real meeting encodes to fewer than this many bytes (a 1-minute 96kbps mono AAC is ~700 KB; the
# observed empties were 258 B). A floor this low can only ever reject a broken/empty container.
_MIN_PLAUSIBLE_AUDIO_BYTES = 4096

# Output options for every stream copy into the Matroska source cache. An MP4 source can carry
# AAC packets before time zero that its edit list says to skip (about 1s on some 2016-17 Granicus
# recordings). Matroska loses that instruction, so the cached copy played them: the planner measured
# 1s more than a render read from the source itself (GH#3323). Drop those packets while copying.
_DROP_PRIMING = ("-ss", "0")

# ffmpeg/ffprobe read the (remote) source directly, so a server that accepts the connection then
# stalls would block a worker forever — and the shared ``stop()`` can't preempt a thread parked in
# ``subprocess.run``, so one stalled source pins the whole build until GitHub's 6h job cap. Bound it
# two ways: ``-rw_timeout`` lets ffmpeg abort a stalled read itself (clean non-zero exit), and the
# subprocess ``timeout=`` is the hard backstop that guarantees the worker returns. Both surface as a
# materialization failure → the #120 backoff, so a chronically-stalling source stops being retried.
_STALL_TIMEOUT_US = 120_000_000  # ffmpeg aborts after 120s with zero I/O progress (microseconds)

# Media-specific size ceiling (issue #497): ffmpeg reads source media URLs directly via
# libavformat, bypassing every HTTP-layer byte cap in this codebase (``MAX_RESPONSE_BYTES`` is
# sized for small feed/JSON/HTML responses, not hours of audio/video — see citypods/security.py).
# Calibrated 2026-07-02 against the longest known/observed meeting class: the ASR pipeline already
# assumes up to ``asr_backstop_minutes`` = 350min (5h50m), and a real production Audio run log
# showed an episode whose 96kbps-capped output lower-bounds its served duration at ~5.2h. Given a
# very conservative 12h duration ceiling (well above both) and an assumed worst-case 10 Mbps source
# bitrate (providers serve video containers, not just the audio-only output this codebase can
# measure): 12h * 10 Mbps / 8 = 54,000,000,000 bytes. Overridable via ``source_media_max_bytes`` in
# site_config.yml; 0/blank disables the preflight guard entirely.
DEFAULT_SOURCE_MEDIA_MAX_BYTES = 54_000_000_000
_PROBE_TIMEOUT_S = 120.0  # ffprobe reads only stream headers; 2 min is generous

# Bounds `_validate_segment_decodes` (audio-workflow review, 2026-07-19): a full-file decode of a
# single already-local concat segment. Observed real segments (minutes to a couple hours of audio)
# decode in well under a minute even when fully corrupt (``-xerror`` aborts on the first bad
# packet); 5 min is generous headroom without waiting anywhere near the network-fetch budget.
_SEGMENT_DECODE_VALIDATION_TIMEOUT_S = 300.0

# Default wall-clock cap for ``_concat_local_sources`` (audio-workflow review, 2026-07-19),
# independent of ``audio_encode_timeout_minutes``/``SourceCache.timeout_seconds`` (up to 6h,
# calibrated for *network* fetches of a single huge meeting). The local concat step has no network
# I/O — every input is already on disk with a known duration — so real production runs complete it
# in seconds to a couple of minutes; even a legitimately enormous multi-segment meeting (~5h of
# audio) measured well under 5 minutes single-process. 20 min is generous headroom while still
# leaving real margin under the GitHub Actions hosted-runner hard ceiling (6h, unconfigurable) for
# whatever else the shard is doing. A hang here now fails fast into the normal #120 backoff instead
# of silently consuming the whole job budget.
DEFAULT_AUDIO_CONCAT_TIMEOUT_SECONDS = 1200.0

# How often the guard wakes to poll the child + sample memory. Kept short so reported ``seconds``
# reflects the child's *real* runtime: at 5s a fast/throttled fetch that exits in 0.3s was logged as
# "done seconds=5.0", which masked the H6b truncation regression (every fetch looked like ~5s). The
# per-iteration /proc reads are cheap (a couple per wake), so a fine cadence costs nothing.
_FFMPEG_GUARD_POLL_SECONDS = 0.5

# Production speech-mastering recipe. Keep the profile name/version in config and
# ``audio_spec_hash``: changing any value here requires a new profile id so existing objects are
# gradually re-encoded instead of silently claiming to match a different byte recipe.
PODCAST_SPEECH_PROFILE = "podcast-speech-v2"
_PODCAST_SPEECH_FILTERS = (
    "aresample=48000,aformat=channel_layouts=mono",
    "highpass=f=80",
    "dynaudnorm=f=500:g=21:p=0.80:m=6:r=0.08:t=0.015:o=0.5",
    "acompressor=threshold=0.125:ratio=2.5:attack=20:release=300:knee=4:makeup=1",
)
_LOUDNORM_LRA = 11.0
_LOUDNORM_TRUE_PEAK = -1.5
_LIMITER_CEILING_DB = -2.5
_TRUE_PEAK_SAMPLE_RATE = 192_000
_TIMELINE_SAMPLE_RATE = 48_000
_TIMELINE_FRAME_SAMPLES = 1024
_TIMELINE_BOUNDARY_GUARD_SECONDS = 0.05
_MIN_PROCESSABLE_AUDIO_SECONDS = 1.0


def _ua_args(url: str) -> list[str]:
    """ffmpeg/ffprobe ``-user_agent`` flag — but ONLY for remote inputs. It's an HTTP(S) protocol
    option, so ffmpeg errors ``Option user_agent not found`` if it's passed for a local-file input
    — and the source-cache hands the encode pass a *local* copy (`/tmp/citypods_src_*`). So gate it
    on the scheme: remote sources need the browser-compatible UA (Granicus CDN blocks others, see
    http.USER_AGENT); local files must not get it."""
    return ["-user_agent", USER_AGENT] if url.startswith(("http://", "https://")) else []


def _log_ffmpeg_event(log: Callable[[str], None] | None, message: str) -> None:
    if log is None:
        return
    try:
        log(message, flush=True)  # type: ignore[call-arg]
    except TypeError:
        log(message)


def _format_optional_bytes(value: int | None) -> str:
    return "unknown" if value is None else format_bytes(value)


def _stderr_tail(stderr: bytes | str | None, *, limit: int = 1200) -> str:
    if stderr is None:
        return ""
    redacted = redact_subprocess_text(stderr)
    text = (
        redacted.decode("utf-8", errors="replace") if isinstance(redacted, bytes) else str(redacted)
    )
    text = text.strip()
    if not text:
        return ""
    text = text[-limit:]
    return " ".join(text.split())


def _process_rss_bytes(pid: int) -> int | None:
    """Return resident memory for a child process on Linux, or ``None`` when unavailable."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) * 1024
                return None
    except OSError:
        return None
    return None


class FfmpegMemoryLimitExceeded(OSError):
    """Raised when an ffmpeg child is terminated to preserve runner memory."""

    code = "memory"

    def __init__(self, *, phase: str, cmd: list[str], floor: int, available: int):
        self.phase = phase
        self.cmd = cmd
        self.floor = floor
        self.available = available
        super().__init__(
            f"ffmpeg {phase} stopped: mem_avail {format_bytes(available)} below "
            f"{format_bytes(floor)}"
        )


class TruncatedAudioError(ProviderError):
    """Encoded audio is implausibly short vs. the feed-declared duration (a throttled/truncated
    source fetch, issue #39). A ``ProviderError`` so the encode loop's existing handler records the
    failed attempt and backs the episode off (#120) instead of hosting the stub.

    Carries the probed output length, the declared source length, and the output size so the
    failure record can persist the evidence (issue #3037): a short fetch and a too-large
    declared length both trip this guard, and only the numbers tell them apart."""

    code = "truncated"

    def __init__(
        self,
        message: str,
        *,
        probed_seconds: float | None = None,
        declared_seconds: float | None = None,
        size_bytes: int | None = None,
    ) -> None:
        super().__init__(message)
        self.probed_seconds = probed_seconds
        self.declared_seconds = declared_seconds
        self.size_bytes = size_bytes


class SourceChangedError(ProviderError):
    """The plan cuts past the end of the source as it is now: the publisher replaced or trimmed the
    file after it was planned. The timeline stage plans such an episode again."""

    code = SOURCE_CHANGED_ERROR

    def __init__(self, message: str, *, probed_seconds: float, declared_seconds: float) -> None:
        super().__init__(message)
        self.probed_seconds = probed_seconds
        self.declared_seconds = declared_seconds


class UnusableAudioError(ProviderError):
    """The planned audio contains no meaningful program material."""

    code = "dead"


class LoudnessMeasurementError(ProviderError):
    """The bounded speech-mastering pass could not produce usable EBU R128 measurements."""

    code = "loudness_measurement"


class RateLimitedMediaFetchError(ProviderError):
    """ffmpeg/ffprobe saw an HTTP throttling response (403/429) while reading provider media.

    Raised so the materialization caller records the normal per-episode backoff (#120); the episode
    retries next run. A Granicus 403 normally never reaches here — the direct-first fetch falls back
    to the Cloudflare Worker first.
    """

    code = "rate_limited"


class CorruptSourceSegmentError(ProviderError):
    """A multi-source concat segment failed decode validation (audio-workflow review, 2026-07-19).

    ``get_or_fetch`` fetches each segment with ``-c:a copy`` — a stream copy that never decodes a
    frame, so a malformed/corrupted upstream bitstream sails through invisibly. The concat
    filtergraph (:func:`_concat_local_sources`) is the first thing that actually decodes every
    segment, and a sufficiently corrupt input has been observed to stall it for hours (real
    incident: a 2009 Austin archive segment with a mangled AAC stream wedged an audio shard for
    its full ~6h job budget on every run until GitHub's hard timeout force-killed it). Validating
    each segment right after download turns that into a fast, diagnosable backoff instead.
    """

    code = "corrupt-segment"


def _failure_code(exc: BaseException) -> str:
    """The stored error code for a failed encode.

    A publisher answering 5xx is named, so feed health does not report it as a bare ``error``.
    """
    status = getattr(exc, "status_code", None)
    if code := getattr(exc, "code", None):
        return code
    if isinstance(exc, subprocess.CalledProcessError):
        return "ffmpeg-error"
    if isinstance(status, int) and 500 <= status < 600:
        return f"source-http-{status}"
    return "error"


def _failure_detail(exc: BaseException) -> str:
    """The log text for a failed encode.

    A failed ffmpeg run stringifies as its whole command line and drops stderr, which is the only
    part that says what went wrong.
    """
    if not isinstance(exc, subprocess.CalledProcessError):
        return str(exc)
    stderr = redact_worker_endpoint(_stderr_tail(exc.stderr, limit=600), exc.cmd)
    return f"ffmpeg exit {exc.returncode}: {stderr or 'no stderr'}"


_ERROR_DETAIL_MAX_CHARS = 300


def record_materialize_failure(
    ep: Episode,
    code: str,
    *,
    now: datetime | None = None,
    spec_hash: str | None = None,
    probed_seconds: float | None = None,
    declared_seconds: float | None = None,
    detail: str | None = None,
) -> None:
    """Persist one direct materialization failure on an episode.

    Planner/source-cache fetches are part of materialization even when they fail before AudioStage.
    Recording them here makes the normal exponential backoff and stuck-download accounting apply
    without letting AudioStage immediately issue the same provider request again.
    """
    ep.materialize_attempts += 1
    ep.materialize_last_attempt = (now or datetime.now(UTC)).isoformat()
    ep.materialize_error = code
    ep.materialize_error_spec_hash = spec_hash
    ep.materialize_error_revision = AUDIO_HANDLING_REVISION
    ep.materialize_error_probed_seconds = probed_seconds
    ep.materialize_error_declared_seconds = declared_seconds
    ep.materialize_error_detail = _storable_detail(detail)


def _storable_detail(detail: str | None) -> str | None:
    """A failure's message as it is kept on the record: no URL queries or Worker address, short."""
    if not detail:
        return None
    text = " ".join(str(redact_subprocess_text(str(detail))).split())
    for name in ("GRANICUS_PROXY_BASE_URL", "SWAGIT_PROXY_BASE_URL"):
        if base := os.environ.get(name, "").rstrip("/"):
            text = text.replace(base, "<worker>")
    return text[:_ERROR_DETAIL_MAX_CHARS]


def clear_materialize_failure(ep: Episode) -> None:
    """Forget a stored failure and its backoff."""
    ep.materialize_attempts = 0
    ep.materialize_last_attempt = None
    ep.materialize_error = None
    ep.materialize_error_spec_hash = None
    ep.materialize_error_probed_seconds = None
    ep.materialize_error_declared_seconds = None
    ep.materialize_error_detail = None


def _rate_limited_status(stderr: bytes | str | None) -> str | None:
    text = _stderr_tail(stderr).lower()
    if not text:
        return None
    if "403 forbidden" in text or "http error 403" in text or "server returned 403" in text:
        return "HTTP 403"
    if "429 too many" in text or "http error 429" in text or "server returned 429" in text:
        return "HTTP 429"
    return None


def _raise_if_rate_limited(*, phase: str, stderr: bytes | str | None) -> None:
    """Raise :class:`RateLimitedMediaFetchError` if a failed ffmpeg/ffprobe run was provider
    throttling (HTTP 403/429), so the caller records the per-episode backoff (#120)."""
    status = _rate_limited_status(stderr)
    if status is None:
        return
    raise RateLimitedMediaFetchError(f"ffmpeg {phase} hit provider throttle ({status})")


def _redacted_process_error(
    exc: subprocess.CalledProcessError,
    command: list[str] | None = None,
) -> subprocess.CalledProcessError:
    """Keep media credentials out of higher-level exception strings and logs."""
    return subprocess.CalledProcessError(
        exc.returncode,
        redact_subprocess_command(command if command is not None else exc.cmd),
        output=redact_subprocess_text(exc.output),
        stderr=redact_subprocess_text(exc.stderr),
    )


def _redacted_timeout_error(
    exc: subprocess.TimeoutExpired,
    command: list[str] | None = None,
) -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(
        redact_subprocess_command(command if command is not None else exc.cmd),
        exc.timeout,
        output=redact_subprocess_text(exc.output),
        stderr=redact_subprocess_text(exc.stderr),
    )


_WORKER_FALLBACK_MISCONFIG_LOGGED = False


def _worker_fallback_for_403(
    *,
    command: list[str],
    stderr: bytes | str | None,
    rate_limit_urls: Sequence[str],
    log: Callable[[str], None] | None = None,
) -> list[str] | None:
    if _rate_limited_status(stderr) != "HTTP 403":
        return None
    try:
        return worker_fallback_command(command, tuple(rate_limit_urls))
    except ValueError:
        # A half-set/invalid GRANICUS_PROXY_* config must not convert an already-handled provider
        # 403 (which the per-episode backoff path knows how to absorb) into an uncaught error that
        # aborts the shard. Disable the fallback for this run and warn once. The message is kept
        # generic so a malformed endpoint value cannot leak into logs.
        global _WORKER_FALLBACK_MISCONFIG_LOGGED
        if not _WORKER_FALLBACK_MISCONFIG_LOGGED:
            _WORKER_FALLBACK_MISCONFIG_LOGGED = True
            _log_ffmpeg_event(
                log,
                "[enrich] granicus worker fallback disabled: set both GRANICUS_PROXY_BASE_URL "
                "and GRANICUS_PROXY_TOKEN to a valid HTTPS origin",
            )
        return None


def _record_worker_fallback_outcome(
    telemetry: ProviderTransportTelemetry | None,
    rate_limit_urls: Sequence[str],
    *,
    outcome: str,
) -> None:
    """Record one Worker fallback attempt + outcome on the per-tenant transport telemetry (#337)."""
    if telemetry is not None:
        telemetry.record_worker_fallback(rate_limit_urls, outcome=outcome)


def _record_direct_fetch_outcome(
    telemetry: ProviderTransportTelemetry | None,
    rate_limit_urls: Sequence[str],
    *,
    outcome: str,
) -> None:
    if telemetry is not None:
        telemetry.record_direct_fetch(rate_limit_urls, outcome=outcome)


def _has_single_decoded_source(ep: Episode) -> bool:
    """Whether the render must reproduce the plan: one source, measured by decoding it.

    Multi-source concat trims on source timestamps, not the decoded sample clock its durations were
    measured on, so a complete recording with a timestamp gap can legitimately render short.
    """
    return len(ep.sources or ()) == 1 and (ep.sources[0].duration_basis or "").startswith("decoded")


def _guard_against_replaced_source(
    ep: Episode,
    local: Path,
    source_url: str,
    ffmpeg_binary: str,
    *,
    whole: bool = False,
    stop: Callable[[], bool] | None = None,
) -> None:
    """Raise :class:`SourceChangedError` when the single-source plan reaches past the file as the
    publisher now serves it.

    A cut-off download is also short, but its source still declares the full length, so the
    source's own header has to agree with the copy. ``whole`` says every byte of the file is known
    to have arrived, which settles that without the header (GitHub runners are refused it).

    Only for an episode with nothing hosted: hosted audio is never replaced by a shorter source
    without a person looking.
    """
    if ep.hosted_audio_url or ep.timeline is None or len(ep.sources or ()) != 1:
        return
    planned_end = max(
        (s.source_end for s in ep.timeline.segments if s.kind == "source" and s.source_end),
        default=0.0,
    )
    actual = _probe_duration_secs(local, ffmpeg_binary)
    if actual is None or planned_end <= actual + _EDL_SHORTFALL_TOLERANCE_S:
        return
    if not whole and not _source_declares_copy_length(
        source_url, ffmpeg_binary, planned_end=planned_end, actual=actual, stop=stop
    ):
        return  # not shown to have changed; the render's truncation checks decide
    raise SourceChangedError(
        f"the plan cuts up to {planned_end:.1f}s but the source now holds {actual:.1f}s",
        probed_seconds=actual,
        declared_seconds=planned_end,
    )


def _source_declares_copy_length(
    source_url: str,
    ffmpeg_binary: str,
    *,
    planned_end: float,
    actual: float,
    stop: Callable[[], bool] | None,
) -> bool:
    """Whether the source's own header says it ends before the plan and no later than the copy."""
    with (
        HOST_LIMITER.slots((source_url,), stop=stop),
        DISTRIBUTED_PROVIDER_LEASES.slots((source_url,), stop=stop),
    ):
        declared = _probe_remote_audio_secs(source_url, ffmpeg_binary)
    return (
        declared is not None
        and planned_end > declared + _EDL_SHORTFALL_TOLERANCE_S
        and actual >= declared - _EDL_SHORTFALL_TOLERANCE_S
    )


def _guard_against_truncated_audio(
    ep: Episode, probed: float | None, *, size_bytes: int | None = None
) -> None:
    """Raise :class:`TruncatedAudioError` if the encode looks like a throttled/truncated fetch
    rather than the real meeting: either an empty/near-empty output (``size_bytes`` below
    :data:`_MIN_PLAUSIBLE_AUDIO_BYTES` — works for any provider, incl. duration-less Swagit) or
    an output under :data:`_TRUNCATION_MIN_RATIO` of the planned served duration when a timeline
    exists, otherwise of the feed-declared source duration. A timeline planned against one decoded
    source is held to :data:`_EDL_SHORTFALL_TOLERANCE_S` instead."""
    # A silence-trimmed timeline can legitimately serve much less than the raw source length
    # (issue #3037: a long silence gap removed a ~4.5h span from a 6h recording), so judge the
    # encode against the planned served length, not the untrimmed source duration.
    planned = edl_duration(ep.timeline) if ep.timeline is not None else None
    if size_bytes is not None and size_bytes < _MIN_PLAUSIBLE_AUDIO_BYTES:
        raise TruncatedAudioError(
            f"encoded audio is {size_bytes}B (empty/near-empty) — source fetch likely "
            f"throttled/truncated; backing off",
            probed_seconds=probed,
            declared_seconds=episode_source_duration_seconds(ep),
            size_bytes=size_bytes,
        )
    expected = planned if planned is not None else episode_source_duration_seconds(ep)
    if not expected or expected <= 0 or probed is None:
        return
    if (
        planned is not None
        and planned - probed > _EDL_SHORTFALL_TOLERANCE_S
        and _has_single_decoded_source(ep)
    ):
        raise TruncatedAudioError(
            f"encoded audio {probed:.1f}s is {planned - probed:.1f}s short of the planned "
            f"{planned:.1f}s — source fetch likely throttled/truncated; backing off",
            probed_seconds=probed,
            declared_seconds=planned,
            size_bytes=size_bytes,
        )
    if probed < _TRUNCATION_MIN_RATIO * expected:
        raise TruncatedAudioError(
            f"encoded audio {probed:.0f}s is under {_TRUNCATION_MIN_RATIO:.0%} of the planned "
            f"{expected}s — source fetch likely throttled/truncated; backing off",
            probed_seconds=probed,
            declared_seconds=expected,
            size_bytes=size_bytes,
        )


def _run_ffmpeg_guarded(
    cmd: list[str],
    *,
    phase: str,
    timeout: float | None = None,
    memory_floor_bytes: int | None = None,
    rate_limit_urls: Sequence[str] = (),
    transport_telemetry: ProviderTransportTelemetry | None = None,
    stop: Callable[[], bool] | None = None,
    poll_seconds: float = _FFMPEG_GUARD_POLL_SECONDS,
    snapshot: Callable[[], ResourceSnapshot] = current_snapshot,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] | None = print,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
    child_rss: Callable[[int], int | None] = _process_rss_bytes,
    allow_worker_fallback: bool = True,
    raise_rate_limited: bool = True,
) -> tuple[bytes, bytes]:
    """Run ffmpeg with wall-clock and available-memory guardrails.

    ``subprocess.run(timeout=...)`` can only bound elapsed time. The Actions failure mode we are
    seeing is available memory collapsing while a child ffmpeg process is still active, so poll the
    whole-runner ``MemAvailable`` and terminate ffmpeg before the runner agent is killed.

    ``rate_limit_urls`` are the *remote* sources this invocation reads; the per-host concurrency cap
    (issue #39, :data:`citypods.http.HOST_LIMITER`) is held for the whole subprocess so a sharded
    burst of workers never opens more than the configured number of simultaneous connections to one
    provider tenant. Local-file inputs need not be passed (they resolve to no host → no-op).

    The process-local :data:`citypods.http.HOST_LIMITER` slot is acquired *before* the distributed
    lease (issue #342): a thread that's still queued behind this process's own local cap must not
    already be holding a cross-shard slot, or one early-starting process can win every distributed
    candidate while its other threads just wait locally, starving other shards of capacity they
    could otherwise use.

    ``stop``, if given, lets either wait yield with :class:`~citypods.http.StopRequested` once the
    run's wall-clock budget has expired, instead of waiting out a full queue/lease cycle.
    """
    if not memory_floor_bytes:
        _log_ffmpeg_event(log, f"[enrich] ffmpeg {phase} start")
        with (
            HOST_LIMITER.slots(rate_limit_urls, stop=stop),
            DISTRIBUTED_PROVIDER_LEASES.slots(rate_limit_urls, stop=stop),
        ):
            try:
                result = subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)
            except subprocess.CalledProcessError as exc:
                if _rate_limited_status(exc.stderr) == "HTTP 403":
                    _record_direct_fetch_outcome(
                        transport_telemetry, rate_limit_urls, outcome="403"
                    )
                stderr = _stderr_tail(exc.stderr)
                detail = f" stderr={stderr}" if stderr else ""
                _log_ffmpeg_event(
                    log,
                    f"[enrich] ffmpeg {phase} error returncode={exc.returncode}{detail}",
                )
                fallback_cmd = (
                    _worker_fallback_for_403(
                        command=cmd,
                        stderr=exc.stderr,
                        rate_limit_urls=rate_limit_urls,
                        log=log,
                    )
                    if allow_worker_fallback
                    else None
                )
                if fallback_cmd is not None:
                    _log_ffmpeg_event(
                        log,
                        f"[enrich] granicus transport fallback phase={phase} "
                        "direct=HTTP403 strategy=cloudflare-worker",
                    )
                    worker_ok = False
                    try:
                        result = subprocess.run(
                            fallback_cmd,
                            check=True,
                            capture_output=True,
                            timeout=timeout,
                        )
                        worker_ok = True
                    except subprocess.TimeoutExpired as fallback_exc:
                        raise _redacted_timeout_error(fallback_exc, cmd) from fallback_exc
                    except subprocess.CalledProcessError as fallback_exc:
                        fallback_stderr = redact_worker_endpoint(
                            _stderr_tail(fallback_exc.stderr), fallback_cmd
                        )
                        fallback_detail = f" stderr={fallback_stderr}" if fallback_stderr else ""
                        _log_ffmpeg_event(
                            log,
                            f"[enrich] granicus transport fallback error phase={phase} "
                            f"strategy=cloudflare-worker returncode={fallback_exc.returncode}"
                            f"{fallback_detail}",
                        )
                        _raise_if_rate_limited(phase=phase, stderr=fallback_exc.stderr)
                        raise _redacted_process_error(fallback_exc, cmd) from fallback_exc
                    finally:
                        _record_worker_fallback_outcome(
                            transport_telemetry,
                            rate_limit_urls,
                            outcome="success" if worker_ok else "failure",
                        )
                    _log_ffmpeg_event(
                        log,
                        f"[enrich] granicus transport fallback done phase={phase} "
                        "strategy=cloudflare-worker",
                    )
                    _log_ffmpeg_event(log, f"[enrich] ffmpeg {phase} done")
                    return (
                        getattr(result, "stdout", b"") or b"",
                        getattr(result, "stderr", b"") or b"",
                    )
                if raise_rate_limited:
                    _raise_if_rate_limited(phase=phase, stderr=exc.stderr)
                raise _redacted_process_error(exc, cmd) from exc
            except subprocess.TimeoutExpired as exc:
                stderr = _stderr_tail(exc.stderr)
                detail = f" stderr={stderr}" if stderr else ""
                _log_ffmpeg_event(log, f"[enrich] ffmpeg {phase} timeout seconds={timeout}{detail}")
                raise _redacted_timeout_error(exc, cmd) from exc
            else:
                _record_direct_fetch_outcome(
                    transport_telemetry, rate_limit_urls, outcome="success"
                )
        _log_ffmpeg_event(log, f"[enrich] ffmpeg {phase} done")
        return getattr(result, "stdout", b"") or b"", getattr(result, "stderr", b"") or b""

    # Memory-floor path: hold the per-host rate-limit slot (#39) for the whole monitored run so a
    # sharded burst can't open more than the configured number of simultaneous connections per host.
    with (
        HOST_LIMITER.slots(rate_limit_urls, stop=stop),
        DISTRIBUTED_PROVIDER_LEASES.slots(rate_limit_urls, stop=stop),
    ):
        try:
            result = _run_ffmpeg_popen_monitored(
                cmd,
                phase=phase,
                timeout=timeout,
                memory_floor_bytes=memory_floor_bytes,
                poll_seconds=poll_seconds,
                snapshot=snapshot,
                sleep=sleep,
                log=log,
                popen=popen,
                child_rss=child_rss,
                classify_rate_limit=False,
                stop=stop,
            )
            _record_direct_fetch_outcome(transport_telemetry, rate_limit_urls, outcome="success")
            return result
        except subprocess.CalledProcessError as exc:
            if _rate_limited_status(exc.stderr) == "HTTP 403":
                _record_direct_fetch_outcome(transport_telemetry, rate_limit_urls, outcome="403")
            fallback_cmd = (
                _worker_fallback_for_403(
                    command=cmd,
                    stderr=exc.stderr,
                    rate_limit_urls=rate_limit_urls,
                    log=log,
                )
                if allow_worker_fallback
                else None
            )
            if fallback_cmd is None:
                if raise_rate_limited:
                    _raise_if_rate_limited(phase=phase, stderr=exc.stderr)
                raise _redacted_process_error(exc, cmd) from exc
            _log_ffmpeg_event(
                log,
                f"[enrich] granicus transport fallback phase={phase} "
                "direct=HTTP403 strategy=cloudflare-worker",
            )
            worker_ok = False
            try:
                result = _run_ffmpeg_popen_monitored(
                    fallback_cmd,
                    phase=f"{phase}-worker",
                    timeout=timeout,
                    memory_floor_bytes=memory_floor_bytes,
                    poll_seconds=poll_seconds,
                    snapshot=snapshot,
                    sleep=sleep,
                    log=log,
                    popen=popen,
                    child_rss=child_rss,
                    rate_limit_urls=rate_limit_urls,
                    transport_telemetry=transport_telemetry,
                    stop=stop,
                )
                worker_ok = True
            except subprocess.TimeoutExpired as fallback_exc:
                raise _redacted_timeout_error(fallback_exc, cmd) from fallback_exc
            except subprocess.CalledProcessError as fallback_exc:
                raise _redacted_process_error(fallback_exc, cmd) from fallback_exc
            finally:
                # The worker run above uses classify_rate_limit=True, so a Worker 403/429 leaves as
                # RateLimitedMediaFetchError (not caught here); ``finally`` still records that as a
                # Worker-fallback failure in the transport telemetry exactly once.
                _record_worker_fallback_outcome(
                    transport_telemetry,
                    rate_limit_urls,
                    outcome="success" if worker_ok else "failure",
                )
            _log_ffmpeg_event(
                log,
                f"[enrich] granicus transport fallback done phase={phase} "
                "strategy=cloudflare-worker",
            )
            return result


def _run_ffmpeg_popen_monitored(
    cmd: list[str],
    *,
    phase: str,
    timeout: float | None,
    memory_floor_bytes: int | None,
    poll_seconds: float,
    snapshot: Callable[[], ResourceSnapshot],
    sleep: Callable[[float], None],
    log: Callable[[str], None] | None,
    popen: Callable[..., subprocess.Popen],
    child_rss: Callable[[int], int | None],
    rate_limit_urls: Sequence[str] = (),
    transport_telemetry: ProviderTransportTelemetry | None = None,
    classify_rate_limit: bool = True,
    stop: Callable[[], bool] | None = None,
) -> tuple[bytes, bytes]:
    """Popen + poll/sample loop for :func:`_run_ffmpeg_guarded` (memory-floor path). The caller
    holds the per-host rate-limit slot — and the distributed provider lease — for the whole
    monitored run.

    ``stop``, if given, is polled on the same cadence as the timeout/memory checks (audio-workflow
    review, 2026-07-19): previously this loop only watched its own ``timeout`` (up to 6h) and the
    memory floor, so a thread already inside a monitored ffmpeg call was blind to the run's
    wall-clock budget expiring — while every *not-yet-started* fetch deferred cleanly via
    ``StopRequested``, an in-flight one kept polling toward its own far-longer deadline instead of
    yielding with everything else. Raises :class:`~citypods.http.StopRequested` (terminating the
    child first) once ``stop()`` returns true, so this episode is retried fresh next run instead of
    either burning the rest of the job's budget or landing in the backoff path meant for genuine
    encode failures.
    """
    started = time.monotonic()
    proc = popen(  # noqa: S603 - command is assembled by this module from validated URLs/paths.
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    _log_ffmpeg_event(log, f"[enrich] ffmpeg {phase} start pid={proc.pid}")
    peak_child_rss: int | None = None
    min_mem_available: int | None = None
    samples = 0

    while True:
        samples += 1
        rss = child_rss(proc.pid)
        if rss is not None:
            peak_child_rss = rss if peak_child_rss is None else max(peak_child_rss, rss)

        snap = snapshot()
        available = snap.mem_available_bytes
        if available is not None:
            min_mem_available = (
                available if min_mem_available is None else min(min_mem_available, available)
            )

        returncode = proc.poll()
        if returncode is not None:
            stdout, stderr = proc.communicate()
            elapsed = time.monotonic() - started
            if returncode != 0:
                stderr_text = redact_worker_endpoint(_stderr_tail(stderr), cmd)
                detail = f" stderr={stderr_text}" if stderr_text else ""
                _log_ffmpeg_event(
                    log,
                    f"[enrich] ffmpeg {phase} error pid={proc.pid} seconds={elapsed:.1f} "
                    f"returncode={returncode} peak_rss={_format_optional_bytes(peak_child_rss)} "
                    f"min_mem_avail={_format_optional_bytes(min_mem_available)} "
                    f"samples={samples}{detail}",
                )
                if classify_rate_limit:
                    _raise_if_rate_limited(phase=phase, stderr=stderr)
                raise subprocess.CalledProcessError(
                    returncode,
                    redact_subprocess_command(cmd),
                    output=redact_subprocess_text(stdout),
                    stderr=redact_subprocess_text(stderr),
                )
            _log_ffmpeg_event(
                log,
                f"[enrich] ffmpeg {phase} done pid={proc.pid} seconds={elapsed:.1f} "
                f"peak_rss={_format_optional_bytes(peak_child_rss)} "
                f"min_mem_avail={_format_optional_bytes(min_mem_available)} samples={samples}",
            )
            return stdout, stderr

        elapsed = time.monotonic() - started
        if stop is not None and stop():
            proc.terminate()
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
            _log_ffmpeg_event(
                log,
                f"[enrich] ffmpeg {phase} stopped pid={proc.pid} seconds={elapsed:.1f} "
                f"peak_rss={_format_optional_bytes(peak_child_rss)} "
                f"min_mem_avail={_format_optional_bytes(min_mem_available)} samples={samples}",
            )
            raise StopRequested(f"ffmpeg {phase} stopped: run wall-clock budget expired")

        if timeout is not None and elapsed >= timeout:
            proc.terminate()
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()
            stderr_text = redact_worker_endpoint(_stderr_tail(stderr), cmd)
            detail = f" stderr={stderr_text}" if stderr_text else ""
            _log_ffmpeg_event(
                log,
                f"[enrich] ffmpeg {phase} timeout pid={proc.pid} seconds={elapsed:.1f} "
                f"peak_rss={_format_optional_bytes(peak_child_rss)} "
                f"min_mem_avail={_format_optional_bytes(min_mem_available)} "
                f"samples={samples}{detail}",
            )
            raise subprocess.TimeoutExpired(
                redact_subprocess_command(cmd),
                timeout,
                output=redact_subprocess_text(stdout),
                stderr=redact_subprocess_text(stderr),
            )

        if (
            memory_floor_bytes is not None
            and memory_floor_bytes > 0
            and available is not None
            and available < memory_floor_bytes
        ):
            _log_ffmpeg_event(
                log,
                f"[enrich] ffmpeg {phase} memory-stop pid={proc.pid} "
                f"mem_avail={format_bytes(available)} floor={format_bytes(memory_floor_bytes)} "
                f"peak_rss={_format_optional_bytes(peak_child_rss)} "
                f"min_mem_avail={_format_optional_bytes(min_mem_available)} samples={samples}",
            )
            proc.terminate()
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
            raise FfmpegMemoryLimitExceeded(
                phase=phase,
                cmd=redact_subprocess_command(cmd),
                floor=memory_floor_bytes,
                available=available,
            )

        remaining = None if timeout is None else max(0.1, timeout - elapsed)
        sleep_for = poll_seconds if remaining is None else min(poll_seconds, remaining)
        sleep(sleep_for)


def _download_audio(
    url: str,
    dest: Path,
    ffmpeg_binary: str = "ffmpeg",
    timeout: float | None = None,
    memory_floor_bytes: int | None = None,
    max_seconds: float | None = None,
    log: Callable[[str], None] | None = print,
    transport_telemetry: ProviderTransportTelemetry | None = None,
    stop: Callable[[], bool] | None = None,
    max_media_bytes: int | None = None,
    expected_duration: float | None = None,
    on_verified_short: Callable[[], None] | None = None,
    on_verified_whole: Callable[[], None] | None = None,
) -> bool:
    """Copy the source audio stream from *url* to *dest* without re-encoding.

    Returns True on success; callers fall back to streaming *url* directly on False. ``max_seconds``
    bounds the copy to the first N seconds (a *truncated* fetch) — used by the live media-fetch
    contract check to verify an endpoint is reachable without pulling a whole meeting.

    The source cache uses a Matroska audio container so it can preserve common provider codecs
    (AAC, MP3, MP2, PCM, AC-3, etc.) without pretending they are already podcast-ready M4A files.

    ``max_media_bytes`` (issue #497): before ffmpeg starts, preflight the source's advertised size
    (HEAD, falling back to a ranged GET) and refuse a source that *honestly discloses* a size over
    this ceiling — ffmpeg reads ``url`` directly via libavformat, bypassing every other byte cap in
    this codebase, so this is the only guard on it. Raises :class:`MediaSourceTooLargeError`
    (never returns False for this case) so the caller cannot silently fall back to streaming the
    same oversized URL unguarded. Skipped for a truncated (``max_seconds``) probe fetch, which is
    already bounded regardless of the source's real size.
    """
    if max_media_bytes and not max_seconds:
        preflight = preflight_media_size(url, max_media_bytes)
        _log_ffmpeg_event(
            log,
            f"[enrich] media preflight {preflight.status} url={_redact_url(url)} "
            f"content_length={preflight.content_length} cap={max_media_bytes}",
        )
        if preflight.status == "known_too_large":
            raise MediaSourceTooLargeError(
                f"source {_redact_url(url)} advertises {preflight.content_length} bytes, "
                f"exceeds media cap {max_media_bytes}"
            )
    if not max_seconds and relayable(url) and _stream_relay_configured():
        # Never read directly when the relay is there. Some runners are answered by the stream host,
        # but a direct read takes up to 80 minutes, loses segments, and holds a provider slot while
        # every relayed download waits behind it (review/74).
        whole = False
        try:
            whole = _download_stream_relay(
                url,
                dest,
                ffmpeg_binary=ffmpeg_binary,
                timeout=timeout,
                memory_floor_bytes=memory_floor_bytes,
                max_media_bytes=max_media_bytes,
                expected_duration=expected_duration,
                on_verified_short=on_verified_short,
                stop=stop,
                log=log,
            )
        finally:
            if not whole:
                dest.unlink(missing_ok=True)
        if not whole:
            raise RateLimitedMediaFetchError("stream relay could not supply the whole stream")
        if on_verified_whole is not None:
            on_verified_whole()
        return True
    cmd = [
        ffmpeg_binary,
        "-y",
        "-loglevel",
        "error",
        # Browser-compatible UA for remote fetches (Granicus CDN blocks others); omitted for a local
        # input, where ffmpeg would reject the http-only option (see _ua_args).
        *_ua_args(url),
        "-protocol_whitelist",
        "file,crypto,data,http,https,tcp,tls",
        "-rw_timeout",
        str(_STALL_TIMEOUT_US),
        "-i",
        url,
        "-vn",
        "-c:a",
        "copy",
        *_DROP_PRIMING,
        *(["-t", str(max_seconds)] if max_seconds else []),
        "-f",
        "matroska",
        str(dest),
    ]
    succeeded = False
    direct_rate_limit_status: str | None = None
    # Set when the direct copy is cut off: a re-fetch without size proof must be at least this long.
    full_length_floor: float | None = None
    try:
        _run_ffmpeg_guarded(
            cmd,
            phase="source-cache",
            timeout=timeout,
            memory_floor_bytes=memory_floor_bytes,
            rate_limit_urls=(url,),  # the remote source — cap concurrent hits per provider (#39)
            transport_telemetry=transport_telemetry,
            stop=stop,
            log=log,
            # Source-cache audio has its own verified Worker fallback below. Keeping the normal
            # ffmpeg fallback disabled here avoids paying for a streamed Worker attempt before
            # the range-verified path gets a chance to detect short-but-zero-exit responses.
            allow_worker_fallback=False,
            raise_rate_limited=False,
        )
        succeeded = dest.exists() and dest.stat().st_size > 0
        if succeeded and not max_seconds:
            # An HLS copy that skipped segments keeps their timestamps, so only decoding it shows
            # the loss. ffmpeg exits 0 either way.
            streamed = _granicus_stream_url(url)
            if streamed:
                measure = functools.partial(
                    _decoded_audio_secs, memory_floor_bytes=memory_floor_bytes, stop=stop
                )
            else:
                measure = _probe_duration_secs
            actual_duration = measure(dest, ffmpeg_binary)
            if streamed and actual_duration is None:
                succeeded = False  # nothing shows the stream copy is whole
            elif expected_duration and (
                actual_duration is None
                or actual_duration < _TRUNCATION_MIN_RATIO * expected_duration
            ):
                if (
                    not streamed
                    and not _granicus_archive_url(url)
                    and actual_duration is not None
                    and actual_duration > 0
                    and _direct_short_source_confirmed(
                        url,
                        actual_duration,
                        expected_duration=expected_duration,
                        ffmpeg_binary=ffmpeg_binary,
                        stop=stop,
                        log=log,
                    )
                ):
                    if on_verified_short is not None:
                        on_verified_short()
                    # Do not call on_verified_whole: a header-duration match permits a small
                    # shortfall tolerance and is not byte-completeness proof for
                    # _guard_against_replaced_source.
                else:
                    _log_ffmpeg_event(
                        log,
                        f"[enrich] source-cache direct audio incomplete actual_seconds="
                        f"{actual_duration} expected_seconds={expected_duration:.0f} "
                        "strategy=cloudflare-worker-chunked",
                    )
                    succeeded = False
            elif actual_duration is not None and (
                floor := _cut_off_floor(
                    url, actual_duration, ffmpeg_binary=ffmpeg_binary, stop=stop, log=log
                )
            ):
                if _granicus_archive_url(url):
                    full_length_floor = floor
                    succeeded = False
                else:
                    succeeded = _retry_cut_off_copy(
                        cmd,
                        dest,
                        actual_duration,
                        floor,
                        measure=measure,
                        ffmpeg_binary=ffmpeg_binary,
                        log=log,
                        timeout=timeout,
                        memory_floor_bytes=memory_floor_bytes,
                        rate_limit_urls=(url,),
                        transport_telemetry=transport_telemetry,
                        stop=stop,
                    )
            elif (
                on_verified_short is not None
                and actual_duration is not None
                and expected_duration
                and _is_partial_length(actual_duration, expected_duration)
            ):
                # Long enough to keep, short enough to question. The silence planner may only
                # compare it with the declared length once the whole file is known to have
                # arrived, so try to prove that; the direct copy stands if the proof fails.
                _replace_with_verified_copy(
                    url,
                    dest,
                    ffmpeg_binary=ffmpeg_binary,
                    timeout=timeout,
                    memory_floor_bytes=memory_floor_bytes,
                    max_media_bytes=max_media_bytes,
                    expected_duration=expected_duration,
                    transport_telemetry=transport_telemetry,
                    rate_limit_urls=(url,),
                    stop=stop,
                    log=log,
                    on_verified_short=on_verified_short,
                    on_verified_whole=on_verified_whole,
                )
    except StopRequested:
        # A follow-up check can run out of budget after the copy was written. Nothing has
        # registered the file yet, so it would be stranded.
        dest.unlink(missing_ok=True)
        raise
    except subprocess.CalledProcessError as exc:
        direct_rate_limit_status = _rate_limited_status(exc.stderr)
        succeeded = False
    except (subprocess.TimeoutExpired, OSError):
        succeeded = False

    try:
        if not succeeded:
            worker_result = _download_granicus_audio_fallback(
                url,
                dest,
                ffmpeg_binary=ffmpeg_binary,
                timeout=timeout,
                memory_floor_bytes=memory_floor_bytes,
                max_media_bytes=max_media_bytes,
                expected_duration=expected_duration,
                transport_telemetry=transport_telemetry,
                rate_limit_urls=(url,),
                stop=stop,
                log=log,
                max_seconds=max_seconds,
                on_verified_short=on_verified_short,
                on_verified_whole=on_verified_whole,
                full_length_floor=full_length_floor,
            )
            if worker_result:
                succeeded = True
            elif direct_rate_limit_status is not None:
                # A 429 is throttling. A 403 may be a file that is not there, which takes one more
                # request to tell.
                gone = False
                if direct_rate_limit_status == "HTTP 403":
                    if stop is not None and stop():
                        raise StopRequested("stopped before checking whether the source exists")
                    gone = source_media_is_gone(
                        url, log=lambda line: _log_ffmpeg_event(log, f"[enrich] {line}")
                    )
                if not gone:
                    raise RateLimitedMediaFetchError(
                        f"ffmpeg source-cache hit provider throttle ({direct_rate_limit_status})"
                    )
        return succeeded
    finally:
        # A failed ffmpeg write leaves a partial destination behind. It is not added to
        # SourceCache._paths, so the episode-level release cannot find it later. Remove it at
        # the failure boundary before the caller falls back to a remote render.
        if not succeeded:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass


def _granicus_archive_url(url: str) -> bool:
    """Whether the Worker can re-fetch ``url``, i.e. it is a Granicus archive object."""
    try:
        from citypods.granicus_proxy import GranicusWorkerFallback

        fallback = GranicusWorkerFallback.from_env()
    except ValueError:
        return False
    if fallback is None:
        return False
    proxy_url = fallback.proxy_url(url)
    return proxy_url is not None and proxy_url.startswith(f"{fallback.base_url}/v1/archive/")


def _granicus_stream_url(url: str) -> bool:
    return urlsplit(url).hostname == GRANICUS_STREAM_HOST


def _stream_relay_configured() -> bool:
    from citypods.granicus_proxy import GranicusWorkerFallback

    try:
        return GranicusWorkerFallback.from_env() is not None
    except ValueError:
        return False


def _download_stream_relay(
    url: str,
    dest: Path,
    *,
    ffmpeg_binary: str,
    timeout: float | None,
    memory_floor_bytes: int | None,
    max_media_bytes: int | None,
    expected_duration: float | None,
    on_verified_short: Callable[[], None] | None,
    stop: Callable[[], bool] | None,
    log: Callable[[str], None] | None,
) -> bool:
    """Copy a player stream's audio to ``dest`` through the Worker, or return False."""
    from citypods.granicus_proxy import GranicusWorkerFallback

    try:
        fallback = GranicusWorkerFallback.from_env()
    except ValueError:
        return False
    if fallback is None:
        return False
    raw = dest.with_name(f"{dest.stem}.relay.ts")
    try:
        with (
            HOST_LIMITER.slots((url,), stop=stop),
            DISTRIBUTED_PROVIDER_LEASES.slots((url,), stop=stop),
        ):
            seconds = download_stream(fallback, url, raw, max_bytes=max_media_bytes, stop=stop)
        _run_ffmpeg_guarded(
            [
                ffmpeg_binary,
                "-y",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,crypto,data",
                "-i",
                str(raw),
                "-vn",
                "-c:a",
                "copy",
                *_DROP_PRIMING,
                "-f",
                "matroska",
                str(dest),
            ],
            phase="source-cache-stream",
            timeout=timeout,
            memory_floor_bytes=memory_floor_bytes,
            stop=stop,
            log=log,
            allow_worker_fallback=False,
            raise_rate_limited=False,
        )
        actual = _decoded_audio_secs(
            dest, ffmpeg_binary, memory_floor_bytes=memory_floor_bytes, stop=stop
        )
        whole = actual is not None and actual >= _TRUNCATION_MIN_RATIO * seconds
        _log_ffmpeg_event(
            log,
            f"[enrich] stream relay {'ok' if whole else 'incomplete'} "
            f"actual_seconds={actual} playlist_seconds={seconds:.0f}",
        )
        if (
            whole
            and on_verified_short is not None
            and expected_duration
            and _is_partial_length(actual, expected_duration)
        ):
            on_verified_short()  # the whole playlist arrived and is short of the declared length
        return whole
    except StreamTooLargeError as exc:
        raise MediaSourceTooLargeError(
            f"source {_redact_url(url)} exceeds media cap {max_media_bytes}"
        ) from exc
    except (
        StreamRelayError,
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        _log_ffmpeg_event(log, f"[enrich] stream relay failed error={exc}")
        return False
    finally:
        raw.unlink(missing_ok=True)


def _decoded_audio_secs(
    path: Path,
    ffmpeg_binary: str = "ffmpeg",
    *,
    memory_floor_bytes: int | None = None,
    stop: Callable[[], bool] | None = None,
) -> float | None:
    """How much audio ``path`` really decodes to, counting samples rather than timestamps."""
    progress = path.with_name(f"{path.name}.progress")
    cmd = [
        ffmpeg_binary,
        "-nostdin",
        # Nothing on the pipes: the guarded runner reads them only once ffmpeg exits, so a noisy
        # decode would fill one and hang.
        "-loglevel",
        "quiet",
        "-nostats",
        "-progress",
        str(progress),
        "-i",
        str(path),
        "-vn",
        "-af",
        "asetpts=N/SR/TB",
        "-f",
        "null",
        "-",
    ]
    try:
        _run_ffmpeg_guarded(
            cmd,
            phase="stream-check",
            timeout=_STREAM_DECODE_TIMEOUT_S,
            memory_floor_bytes=memory_floor_bytes,
            stop=stop,
            allow_worker_fallback=False,
            raise_rate_limited=False,
        )
        report = progress.read_text(errors="replace")
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError):
        return None
    finally:
        progress.unlink(missing_ok=True)
    ends = [int(us) for us in re.findall(r"^out_time_us=(\d+)$", report, re.MULTILINE)]
    return max(ends) / 1_000_000 if ends and max(ends) > 0 else None


def _probe_remote_audio_secs(url: str, ffmpeg_binary: str) -> float | None:
    """The longest audio-stream duration the source's header gives, or ``None``.

    An HLS playlist gives its streams none, so the Granicus stream copy uses the playlist total.
    All audio streams are checked (``a``, not ``a:0``) because ``_download_audio`` omits ``-map``
    and ffmpeg may select a later track with more channels.
    """
    ffprobe = "ffprobe".join(ffmpeg_binary.rsplit("ffmpeg", 1))
    is_stream = _granicus_stream_url(url)
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                *_ua_args(url),
                "-protocol_whitelist",
                "file,crypto,data,http,https,tcp,tls",
                "-rw_timeout",
                str(_STALL_TIMEOUT_US),
                "-select_streams",
                "a:0" if is_stream else "a",
                "-show_entries",
                "format=duration" if is_stream else "stream=duration",
                "-of",
                "default=nw=1:nk=1",
                url,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
        ).stdout.strip()
        durations = [float(line) for line in out.splitlines() if line.strip() and line != "N/A"]
        return max(durations) if durations else None
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError, ValueError):
        return None


def _direct_short_source_confirmed(
    url: str,
    actual: float,
    *,
    expected_duration: float,
    ffmpeg_binary: str,
    stop: Callable[[], bool] | None,
    log: Callable[[str], None] | None,
) -> bool:
    """Whether a short non-Granicus direct file matches its own remote audio header.

    A truncated download still has a full-length remote header, while a broken publisher stub
    (e.g. a 3-second file for a 5-hour meeting) declares the same short duration it decoded to.
    Keeping the copy lets the silence planner classify it as ``silent`` or ``partial`` instead of
    retrying indefinitely as ``timeline-cache``.
    """
    if not url.startswith(("http://", "https://")):
        return False
    with (
        HOST_LIMITER.slots((url,), stop=stop),
        DISTRIBUTED_PROVIDER_LEASES.slots((url,), stop=stop),
    ):
        source = _probe_remote_audio_secs(url, ffmpeg_binary)
    if source is None or source <= 0:
        return False
    margin = max(2.0, source * _CUT_OFF_MIN_FRACTION)
    if actual < source - margin:
        return False
    _log_ffmpeg_event(
        log,
        f"[enrich] source-cache direct audio short recording, header matches "
        f"actual_seconds={actual:.1f} source_seconds={source:.1f} "
        f"expected_seconds={expected_duration:.0f}",
    )
    return True


def _cut_off_floor(
    url: str,
    actual: float,
    *,
    ffmpeg_binary: str,
    stop: Callable[[], bool] | None,
    log: Callable[[str], None] | None,
) -> float | None:
    """The length a cut-off direct copy should have had, else ``None``.

    ffmpeg can exit 0 on a dropped connection. The declared meeting length cannot show a small
    loss, so this compares the copy with the source file itself. An unreadable header proves
    nothing and keeps the copy.
    """
    if not url.startswith(("http://", "https://")):
        return None
    with (
        HOST_LIMITER.slots((url,), stop=stop),
        DISTRIBUTED_PROVIDER_LEASES.slots((url,), stop=stop),
    ):
        source = _probe_remote_audio_secs(url, ffmpeg_binary)
    if source is None:
        return None
    margin = max(_CUT_OFF_MIN_SECONDS, source * _CUT_OFF_MIN_FRACTION)
    if actual >= source - margin:
        return None
    _log_ffmpeg_event(
        log,
        f"[enrich] source-cache direct audio cut off actual_seconds={actual:.0f} "
        f"source_seconds={source:.0f} strategy=cloudflare-worker-chunked",
    )
    return source - margin


def _retry_cut_off_copy(
    cmd: list[str],
    dest: Path,
    actual: float,
    floor: float,
    *,
    measure: Callable[[Path, str], float | None],
    ffmpeg_binary: str,
    log: Callable[[str], None] | None,
    **run_options,
) -> bool:
    """Read a source with no Worker route a second time; return whether ``dest`` can be kept.

    A dropped connection lands somewhere different each time. Two reads that agree show the header
    overstates the audio, so that length is all there is.
    """
    candidate = dest.with_name(f"{dest.stem}.retry{dest.suffix}")
    try:
        _run_ffmpeg_guarded(
            [*cmd[:-1], str(candidate)],
            phase="source-cache",
            log=log,
            allow_worker_fallback=False,
            raise_rate_limited=False,
            **run_options,
        )
        again = measure(candidate, ffmpeg_binary)
        if again is None:
            return False
        keep = again >= floor or abs(again - actual) <= 1.0
        if keep and again > actual:
            candidate.replace(dest)
        _log_ffmpeg_event(
            log,
            f"[enrich] source-cache second read actual_seconds={again:.0f} "
            f"accepted={str(keep).lower()}",
        )
        return keep
    finally:
        candidate.unlink(missing_ok=True)


def _is_partial_length(actual: float, expected: float) -> bool:
    """Whether audio is short enough for the silence planner's partial-recording check."""
    from citypods.silence import _SOURCE_TRUNCATION_MIN_RATIO

    return actual < _SOURCE_TRUNCATION_MIN_RATIO * expected


def _replace_with_verified_copy(url: str, dest: Path, **options) -> None:
    """Swap ``dest`` for a size-verified Worker copy, leaving it alone if none can be had."""
    on_verified_short = options.pop("on_verified_short")
    on_verified_whole = options.pop("on_verified_whole", None)
    verified_short: list[bool] = []
    verified_whole: list[bool] = []

    def swap() -> None:
        candidate.replace(dest)
        if verified_whole and on_verified_whole is not None:
            on_verified_whole()

    candidate = dest.with_name(f"{dest.stem}.verify{dest.suffix}")
    try:
        ok = _download_granicus_audio_fallback(
            url,
            candidate,
            on_verified_short=lambda: verified_short.append(True),
            on_verified_whole=lambda: verified_whole.append(True),
            **options,
        )
        if not ok:
            return
        if verified_short:
            swap()
            on_verified_short()
            return
        # Without size proof the copy wins only by being longer: the direct read was cut off.
        ffmpeg_binary = options["ffmpeg_binary"]
        longer = _probe_duration_secs(candidate, ffmpeg_binary)
        direct = _probe_duration_secs(dest, ffmpeg_binary)
        if longer is not None and direct is not None and longer > direct:
            swap()
    finally:
        candidate.unlink(missing_ok=True)


def _download_granicus_audio_fallback(
    url: str,
    dest: Path,
    *,
    ffmpeg_binary: str,
    timeout: float | None,
    memory_floor_bytes: int | None,
    max_media_bytes: int | None,
    expected_duration: float | None,
    transport_telemetry: ProviderTransportTelemetry | None,
    rate_limit_urls: Sequence[str],
    stop: Callable[[], bool] | None,
    log: Callable[[str], None] | None,
    max_seconds: int | None = None,
    on_verified_short: Callable[[], None] | None = None,
    full_length_floor: float | None = None,
    on_verified_whole: Callable[[], None] | None = None,
) -> bool | None:
    """Fetch only failed Granicus archive audio through the Worker, with exact byte checks.

    ``None`` means this URL is not a canonical archive object or the Worker is not configured;
    ``False`` means an eligible Worker attempt failed. Provider pages and document URLs never
    enter this function, so their existing general-purpose Worker behavior remains unchanged.

    A short contract probe uses the authenticated Worker URL as ffmpeg's remote input instead of
    assembling a fixed local byte prefix. Some archive origins ignore Range and return a full MP4;
    truncating that response at the probe's 8 MB budget can omit MP4 metadata that a local remux
    needs. ffmpeg stops after ``max_seconds`` while streaming, preserving the bounded probe.
    """
    try:
        from citypods.granicus_proxy import GranicusWorkerFallback

        fallback = GranicusWorkerFallback.from_env()
    except ValueError:
        return None
    if fallback is None:
        return None
    proxy_url = fallback.proxy_url(url)
    if proxy_url is None or not proxy_url.startswith(f"{fallback.base_url}/v1/archive/"):
        return None

    _log_ffmpeg_event(
        log,
        "[enrich] granicus transport fallback phase=source-cache direct=failed "
        "strategy=cloudflare-worker-chunked",
    )
    worker_ok = False
    resolved = False
    raw_dest = dest.with_name(f"{dest.stem}.worker.mp4")
    try:
        if max_seconds:
            remote_cmd = [
                ffmpeg_binary,
                "-y",
                "-loglevel",
                "error",
                *_ua_args(url),
                "-protocol_whitelist",
                "file,crypto,data,http,https,tcp,tls",
                "-rw_timeout",
                str(_STALL_TIMEOUT_US),
                "-i",
                url,
                "-vn",
                "-c:a",
                "copy",
                *_DROP_PRIMING,
                "-t",
                str(max_seconds),
                "-f",
                "matroska",
                str(dest),
            ]
            worker_cmd = fallback.rewrite_ffmpeg_command(remote_cmd, (url,))
            if worker_cmd is None:  # Defensive: proxy_url above already established eligibility.
                return None
            _log_ffmpeg_event(
                log,
                "[enrich] granicus transport fallback phase=source-cache "
                "strategy=cloudflare-worker-stream",
            )
            # _run_ffmpeg_guarded owns the provider slots for this remote source. Do not pass the
            # caller telemetry as a direct outcome: this is an authenticated Worker retry, not a
            # second direct CDN fetch. Its command carries a bearer header, so suppress internal
            # command diagnostics; the caught exception is redacted before the outer event log.
            _run_ffmpeg_guarded(
                worker_cmd,
                phase="source-cache-worker-stream",
                timeout=timeout,
                memory_floor_bytes=memory_floor_bytes,
                rate_limit_urls=rate_limit_urls,
                transport_telemetry=None,
                stop=stop,
                log=None,
                allow_worker_fallback=False,
                raise_rate_limited=False,
            )
            worker_ok = dest.exists() and dest.stat().st_size > 0
            resolved = True
            return worker_ok

        # For truncated probe fetches, cap the byte range so only the initial chunk is pulled
        effective_max_bytes = None if max_seconds else max_media_bytes
        max_download_bytes = (
            (min(max_media_bytes, 8_000_000) if max_media_bytes else 8_000_000)
            if max_seconds
            else None
        )
        # Re-acquire the same provider controls that guarded the failed direct attempt. The
        # Worker host itself is not the provider's CDN, so only the original URL is used for the
        # local/distributed lease; download_verified separately limits Worker-host concurrency.
        with (
            HOST_LIMITER.slots(rate_limit_urls, stop=stop),
            DISTRIBUTED_PROVIDER_LEASES.slots(rate_limit_urls, stop=stop),
        ):
            size_verified: list[bool] = []
            raw_bytes = download_verified(
                proxy_url,
                fallback.token,
                raw_dest,
                max_bytes=effective_max_bytes,
                max_download_bytes=max_download_bytes,
                stop=stop,
                on_size_verified=lambda: size_verified.append(True),
            )
            _log_ffmpeg_event(
                log,
                "[enrich] granicus transport fallback downloaded "
                f"phase=source-cache bytes={raw_bytes} strategy=cloudflare-worker-chunked",
            )
            local_cmd = [
                ffmpeg_binary,
                "-y",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,crypto,data,http,https,tcp,tls",
                "-i",
                str(raw_dest),
                "-vn",
                "-c:a",
                "copy",
                *_DROP_PRIMING,
                *(["-t", str(max_seconds)] if max_seconds else []),
                "-f",
                "matroska",
                str(dest),
            ]
            _run_ffmpeg_guarded(
                local_cmd,
                phase="source-cache-worker",
                timeout=timeout,
                memory_floor_bytes=memory_floor_bytes,
                stop=stop,
                log=log,
                allow_worker_fallback=False,
                raise_rate_limited=False,
            )
        worker_ok = dest.exists() and dest.stat().st_size > 0
        if worker_ok and expected_duration and not max_seconds:
            actual_duration = _probe_duration_secs(dest, ffmpeg_binary)
            short = (
                actual_duration is None
                or actual_duration < _TRUNCATION_MIN_RATIO * expected_duration
            )
            # Every byte of the archive file arrived, so short audio is how the recording is, not
            # a cut-off fetch. Hand it to the silence planner's partial-recording check.
            worker_ok = not short or (actual_duration is not None and bool(size_verified))
            verified_short = (
                actual_duration is not None
                and bool(size_verified)
                and _is_partial_length(actual_duration, expected_duration)
            )
            if verified_short:
                if on_verified_short is not None:
                    on_verified_short()
                _log_ffmpeg_event(
                    log,
                    f"[enrich] granicus transport fallback short recording, size verified "
                    f"actual_seconds={actual_duration} expected_seconds={expected_duration:.0f}",
                )
            if not worker_ok:
                _log_ffmpeg_event(
                    log,
                    f"[enrich] granicus transport fallback incomplete actual_seconds="
                    f"{actual_duration} expected_seconds={expected_duration:.0f}",
                )
        if worker_ok and full_length_floor and not size_verified:
            refetched = _probe_duration_secs(dest, ffmpeg_binary)
            worker_ok = refetched is not None and refetched >= full_length_floor
        if worker_ok and size_verified and not max_seconds and on_verified_whole is not None:
            on_verified_whole()
        resolved = True
        return worker_ok
    except StopRequested:
        raise
    except (
        ChunkedDownloadError,
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        _log_ffmpeg_event(
            log,
            f"[enrich] granicus transport fallback failed error={exc}",
        )
        resolved = True
        return False
    finally:
        if resolved:
            _record_worker_fallback_outcome(
                transport_telemetry,
                rate_limit_urls,
                outcome="success" if worker_ok else "failure",
            )
        try:
            raw_dest.unlink(missing_ok=True)
        except OSError:
            pass
        if not worker_ok:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass


def _preflight_remote_source(url: str, max_media_bytes: int | None) -> None:
    """Reject a remote source URL up front (issue #497) before a *direct* ffmpeg/ffprobe read.

    ``_download_audio``'s preflight only covers the source-cache path. The identity/filter render
    paths (:meth:`CommandFfmpeg._render_identity` / ``_render_filter``) invoke ffmpeg on a remote
    URL directly whenever no local source-cache copy exists yet (dry-run, a failed/skipped cache
    fetch, or a multi-source concat that fell back) — the exact "direct remote render path" #497
    calls out as needing the same guard. No-op for a local (already-cached) path.
    """
    if not max_media_bytes or not url.startswith(("http://", "https://")):
        return
    preflight = preflight_media_size(url, max_media_bytes)
    print(
        f"[enrich] media preflight {preflight.status} url={_redact_url(url)} "
        f"content_length={preflight.content_length} cap={max_media_bytes}",
        flush=True,
    )
    if preflight.status == "known_too_large":
        raise MediaSourceTooLargeError(
            f"source {_redact_url(url)} advertises {preflight.content_length} bytes, "
            f"exceeds media cap {max_media_bytes}"
        )


def _ffmpeg_thread_args(codec_args: list[str], threads: int | None) -> list[str]:
    if threads is None or "aac" not in codec_args:
        return []
    return ["-threads", str(threads)]


def _ffmpeg_filter_thread_args(threads: int | None) -> list[str]:
    if threads is None:
        return []
    n = str(threads)
    return ["-filter_threads", n, "-filter_complex_threads", n]


def _validate_segment_decodes(
    path: Path,
    ffmpeg_binary: str = "ffmpeg",
    memory_floor_bytes: int | None = None,
    stop: Callable[[], bool] | None = None,
) -> bool:
    """Decode *path*'s audio stream end-to-end to catch corruption a stream-copy fetch can't see.

    ``get_or_fetch``/``_download_audio`` fetch with ``-c:a copy`` (no decode), so a malformed
    upstream bitstream reaches the local cache undetected. ``-xerror`` makes ffmpeg abort on the
    very first decode error instead of grinding through the whole (possibly hours-long) file, so a
    bad segment fails in about as long as it takes to open it. Local-file-only (no ``-rw_timeout``
    needed); bounded by :data:`_SEGMENT_DECODE_VALIDATION_TIMEOUT_S` as a backstop against a
    genuinely stuck decoder rather than a merely corrupt one.

    Runs through :func:`_run_ffmpeg_guarded` (CodeRabbit review, 2026-07-19) rather than a bare
    ``subprocess.run`` so a wedged decoder gets the same memory-floor termination and run-level
    ``stop()`` preemption as every other ffmpeg call in this module, instead of only being bounded
    by its own fixed timeout. A :class:`~citypods.http.StopRequested` raised by ``stop()`` firing
    propagates (the run ran out of time, not a corrupt segment) rather than being read as a
    validation failure.
    """
    cmd = [ffmpeg_binary, "-v", "error", "-xerror", "-i", str(path), "-vn", "-f", "null", "-"]
    try:
        _run_ffmpeg_guarded(
            cmd,
            phase="segment-validate",
            timeout=_SEGMENT_DECODE_VALIDATION_TIMEOUT_S,
            memory_floor_bytes=memory_floor_bytes,
            stop=stop,
        )
    except StopRequested:
        raise
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError):
        return False
    return True


def _concat_local_sources(
    paths: list[Path],
    durations: list[float],
    dest: Path,
    ffmpeg_binary: str = "ffmpeg",
    timeout: float | None = None,
    memory_floor_bytes: int | None = None,
    stop: Callable[[], bool] | None = None,
    threads: int | None = None,
) -> bool:
    """Decode and concatenate already-downloaded local segment files into one local file.

    Reuses :func:`build_filter_complex`'s N-input concat graph (the same one a live
    multi-source encode would otherwise build against remote URLs) so the result is the
    same audio, just rendered once from local disk instead of re-streamed from the provider
    on every encode attempt. All inputs are local, so there is no provider host to rate-limit.
    """
    segs: list[Segment] = []
    offset = 0.0
    for i, dur in enumerate(durations):
        segs.append(
            Segment(
                served_start=offset,
                served_end=offset + dur,
                kind="source",
                source_id=f"s{i}",
                source_start=0.0,
                source_end=dur,
            )
        )
        offset += dur
    source_input_idx = {f"s{i}": i for i in range(len(paths))}
    filter_str, out_label = build_filter_complex(tuple(segs), source_input_idx, {})

    inputs: list[str] = []
    for p in paths:
        inputs += ["-i", str(p)]
    codec_args = ["-c:a", "flac"]
    cmd = [
        ffmpeg_binary,
        "-y",
        "-loglevel",
        "error",
        *inputs,
        *_ffmpeg_filter_thread_args(threads),
        "-filter_complex",
        filter_str,
        "-map",
        out_label,
        "-vn",
        *codec_args,
        *_ffmpeg_thread_args(codec_args, threads),
        "-f",
        "matroska",
        str(dest),
    ]
    succeeded = False
    try:
        _run_ffmpeg_guarded(
            cmd,
            phase="source-concat",
            timeout=timeout,
            memory_floor_bytes=memory_floor_bytes,
            stop=stop,
        )
        succeeded = dest.exists() and dest.stat().st_size > 0
        return succeeded
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError):
        return False
    finally:
        # As with source-cache fetches, a failed concat can leave a large partial .mka that is not
        # represented in SourceCache._paths. It must not survive until the whole run ends.
        if not succeeded:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass


class SourceCache:
    """Thread-safe per-run cache: episode uid → locally downloaded audio file.

    SilencePlanner downloads each source once; AudioStage reads the local copy rather
    than streaming the same rate-limited source a second time.  Audio-lane callers should
    release each episode as soon as its per-episode stage pipeline finishes; the run-level
    temporary directory remains a final safety net, not the normal retention policy.

    Use as a context manager so the TemporaryDirectory is cleaned up after the run:

        with SourceCache(ffmpeg_binary="ffmpeg", timeout_seconds=2700) as cache:
            ctx = StageContext(..., source_cache=cache)
    """

    def __init__(
        self,
        ffmpeg_binary: str = "ffmpeg",
        timeout_seconds: float | None = None,
        memory_floor_bytes: int | None = None,
        transport_telemetry: ProviderTransportTelemetry | None = None,
        stop: Callable[[], bool] | None = None,
        max_media_bytes: int | None = None,
        threads: int | None = None,
        concat_timeout_seconds: float | None | _Unset = _UNSET,
    ):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="citypods_src_")
        self._paths: dict[str, Path] = {}
        self._verified_short: set[str] = set()
        self._verified_whole: set[str] = set()
        self._locks: dict[str, threading.Lock] = collections.defaultdict(threading.Lock)
        self._guard = threading.Lock()
        self.ffmpeg_binary = ffmpeg_binary
        self.timeout_seconds = timeout_seconds
        self.memory_floor_bytes = memory_floor_bytes
        self.transport_telemetry = transport_telemetry
        # Same per-encode thread pin as CommandFfmpeg (audio_ffmpeg_threads); keeps the local
        # concat decode inside the same one-core-per-lane resource discipline as the sibling
        # audio-encode/ASR lanes on a shared runner instead of falling back to ffmpeg's
        # auto-detected thread count.
        self.threads = threads
        # Media-specific size ceiling (issue #497), separate from any HTTP response cap — see
        # ``config.source_media_max_bytes``. None/0 disables the preflight guard.
        self.max_media_bytes = max_media_bytes
        # Bounds the *local* concat decode+re-encode (``_concat_local_sources``) separately from
        # ``timeout_seconds`` (sized for a network fetch of one huge meeting, up to 6h). The local
        # concat has no network I/O and real runs finish in seconds-to-minutes, so it gets its own
        # much shorter cap (audio-workflow review, 2026-07-19) rather than inheriting a budget that
        # can silently outlast the whole job. Three distinct states (CodeRabbit review, 2026-07-19):
        # not passed at all -> inherit ``timeout_seconds`` (a caller unaware of this parameter keeps
        # the old permissive behavior); explicit ``None`` -> genuinely uncapped (mirrors
        # ``audio_concat_timeout_minutes: 0`` in site_config.yml — "0 = no cap" must not silently
        # become "= timeout_seconds"); explicit float -> that cap.
        self.concat_timeout_seconds = (
            timeout_seconds
            if isinstance(concat_timeout_seconds, _Unset)
            else concat_timeout_seconds
        )
        # Shared run-budget predicate (set once for the whole run); lets a caller queued behind
        # another thread's fetch of the same uid yield once the budget expires instead of waiting
        # out that fetch's full timeout.
        self._stop = stop

    def __enter__(self) -> SourceCache:
        return self

    def __exit__(self, *_: object) -> None:
        self._tmpdir.cleanup()

    def get(self, uid: str) -> Path | None:
        """Return the cached local path for *uid*, or None if not yet downloaded."""
        with self._guard:
            return self._paths.get(uid)

    def is_verified_short(self, uid: str) -> bool:
        """Whether *uid*'s whole file arrived and still holds less audio than declared."""
        with self._guard:
            return uid in self._verified_short

    def is_verified_whole(self, uid: str) -> bool:
        """Whether every byte of *uid*'s file is known to have arrived."""
        with self._guard:
            return uid in self._verified_whole

    def release(self, uid: str) -> None:
        """Release all temporary source files owned by *uid*.

        Multi-source episodes own both the per-segment cache entries (``uid:source-id``)
        and the combined ``uid`` entry.  Cleanup is deliberately keyed by the episode UID
        rather than by whatever path a caller happened to receive, so an exceptional path
        cannot strand segment files in the run-wide cache.
        """
        prefix = f"{uid}:"
        with self._guard:
            keys = [key for key in self._paths if key == uid or key.startswith(prefix)]
            paths = {self._paths.pop(key) for key in keys}
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # The context-manager cleanup remains the final backstop.  A failed unlink
                # must not turn an otherwise completed audio item into a failed item.
                pass

    def get_or_fetch(
        self, uid: str, url: str, *, expected_duration: float | None = None
    ) -> Path | None:
        """Return a local audio copy keyed by *uid*, downloading *url* on first call.

        Thread-safe: concurrent callers for the same *uid* block until the first
        download completes, then all receive the same path. Returns None on generic failure
        (caller may fall back to streaming *url* directly); eligible Granicus archive throttling
        is handled by the verified Worker fallback before returning None.
        Raises :class:`~citypods.http.StopRequested` if the run's wall-clock budget expires while
        queued behind another thread's fetch of the same *uid*.
        """
        with self._guard:
            lock = self._locks[uid]
        if self._stop is None:
            lock.acquire()
        else:
            while not lock.acquire(timeout=1.0):
                if self._stop():
                    raise StopRequested(f"source cache wait for uid={uid!r} stopped")
        try:
            if uid in self._paths:
                return self._paths[uid]
            dest = Path(self._tmpdir.name) / f"{hashlib.md5(uid.encode()).hexdigest()}.mka"
            if _download_audio(
                url,
                dest,
                self.ffmpeg_binary,
                self.timeout_seconds,
                self.memory_floor_bytes,
                transport_telemetry=self.transport_telemetry,
                stop=self._stop,
                max_media_bytes=self.max_media_bytes,
                expected_duration=expected_duration,
                on_verified_short=lambda: self._verified_short.add(uid),
                on_verified_whole=lambda: self._verified_whole.add(uid),
            ):
                with self._guard:
                    self._paths[uid] = dest
                return dest
            return None
        finally:
            lock.release()

    def get_or_fetch_concat(self, uid: str, sources: list[SourceMedia]) -> Path | None:
        """Download each of *sources* individually, then concatenate them into one cached
        local file keyed by *uid*.

        Each segment is fetched through :meth:`get_or_fetch` (keyed ``f"{uid}:{source.id}"``),
        which gives each segment its own bounded timeout and releases the rate-limit slot
        between segments — instead of holding one slot for an entire multi-input
        ``filter_complex`` subprocess (review/11 "Per-segment source caching for multi-source
        concat episodes"). Returns ``None`` (caller falls back to the live multi-input render)
        if any segment fails to download or a segment's duration is unknown.

        Each downloaded segment is then decode-validated (audio-workflow review, 2026-07-19)
        before being handed to the concat filtergraph: raises :class:`CorruptSourceSegmentError`
        (a fast, diagnosable failure landing in the normal #120 backoff) rather than letting a
        corrupted segment reach ``_concat_local_sources``, where it can stall for hours. A concat
        failure for any other reason still returns ``None`` — falling back to the live multi-input
        render is safe there since nothing about the *inputs* is known to be broken.
        """
        with self._guard:
            lock = self._locks[uid]
        if self._stop is None:
            lock.acquire()
        else:
            while not lock.acquire(timeout=1.0):
                if self._stop():
                    raise StopRequested(f"source cache wait for uid={uid!r} stopped")
        succeeded = False
        try:
            if uid in self._paths:
                succeeded = True
                return self._paths[uid]
            if any(src.duration is None for src in sources):
                return None
            local_paths: list[Path] = []
            for src in sources:
                local = self.get_or_fetch(
                    f"{uid}:{src.id}", src.ref, expected_duration=src.duration
                )
                if local is None:
                    return None
                if not _validate_segment_decodes(
                    local, self.ffmpeg_binary, self.memory_floor_bytes, self._stop
                ):
                    raise CorruptSourceSegmentError(
                        f"segment {src.id} ({_redact_url(src.ref)}) failed decode "
                        "validation — malformed/corrupted audio stream"
                    )
                local_paths.append(local)
            dest = Path(self._tmpdir.name) / f"{hashlib.md5(uid.encode()).hexdigest()}-concat.mka"
            durations = [src.duration for src in sources]
            if _concat_local_sources(
                local_paths,
                durations,  # type: ignore[arg-type]
                dest,
                self.ffmpeg_binary,
                self.concat_timeout_seconds,
                self.memory_floor_bytes,
                stop=self._stop,
                threads=self.threads,
            ):
                # Chapter offsets and source lengths are already captured in ``durations``
                # and the returned render timeline.  The downstream audio stage receives only
                # ``dest`` and that metadata, so the individual segment files are no longer
                # part of the contract once concat has succeeded.
                for path in local_paths:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                with self._guard:
                    self._paths[uid] = dest
                succeeded = True
                return dest
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        finally:
            lock.release()
            if not succeeded:
                # A failed segment fetch or concat no longer has a useful local render path. Drop
                # all successfully cached parts now, before the caller falls back to remote URLs;
                # the episode task's final release remains an idempotent backstop.
                self.release(uid)


class FfmpegRunner(Protocol):
    """Renders a Timeline's audio segments into a single M4A file.

    Implementations receive the episode's EDL (``timeline``) and a dict mapping
    each ``source_id`` to the resolved, playable URL for that source.  The identity
    path (``timeline is None``) must produce the same bytes as the pre-INFRA-3
    copy/re-encode behaviour — no re-encode storm for existing un-manipulated audio.
    """

    def extract_audio(
        self,
        timeline: Timeline | None,
        sources_by_id: dict[str, str],
        dest: Path,
        chapters: list[dict] | None = None,
        *,
        sources: tuple[SourceMedia, ...] | list[SourceMedia] | None = None,
        loudness_profile: str | None = None,
        processing_profile: str | None = None,
        asset_resolver: Callable[[str, str | None], Path] | None = None,
    ) -> None:
        """Render ``timeline`` into ``dest`` (.m4a).

        Args:
            timeline: The episode's EDL, or ``None`` for the identity (full-copy) path.
            sources_by_id: Maps ``source_id`` → resolved playable URL.  For identity
                episodes this has exactly one entry; for concat it has N.
            dest: Output file path (will be created/overwritten).
            chapters: Served-time chapter markers embedded as M4A chapter atoms.
            sources: Optional ``SourceMedia`` registry for source-duration-aware identity
                classification. Real call sites should pass this whenever available.
            loudness_profile: e.g. ``"ebuR128:-16LUFS"``; ``None`` = no loudnorm.
            processing_profile: Named pre-mastering recipe, currently
                ``"podcast-speech-v2"`` for bounded multi-mic speech leveling.
            asset_resolver: Required when ``timeline`` contains insert segments; maps
                ``(asset_id, asset_version)`` to a local file path.
        """
        ...


# ---------------------------------------------------------------------------
# ffmetadata (chapters)
# ---------------------------------------------------------------------------


def _ffmetadata(chapters: list[dict]) -> str:
    """Render chapter markers as an ffmpeg metadata file (millisecond timebase). The end of a
    chapter is its own ``end`` when known, else the next chapter's start; the last falls back to
    start+1s so ffmpeg always has a valid span."""
    out = [";FFMETADATA1"]
    ordered = sorted(chapters, key=lambda c: c["start"])
    for i, ch in enumerate(ordered):
        start = int(ch["start"]) * 1000
        nxt = int(ordered[i + 1]["start"]) * 1000 if i + 1 < len(ordered) else None
        end_s = ch.get("end")
        end = int(end_s) * 1000 if end_s is not None else (nxt if nxt is not None else start + 1000)
        if end <= start:
            end = start + 1000
        title = re.sub(r"([=;#\\\n])", r"\\\1", ch.get("title", "").strip())
        out += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start}", f"END={end}", f"title={title}"]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Codec / bitrate helpers
# ---------------------------------------------------------------------------


_M4A_COPY_CODECS = {"aac"}


def encode_args(
    source_bitrate: int | None, max_kbps: int, source_codec: str | None = "aac"
) -> list[str]:
    """ffmpeg audio codec args for the podcast M4A output.

    Copy only when the source is already AAC and under the bitrate cap. Non-AAC sources may be
    cheap enough by bitrate, but stream-copying them into the iPod/M4A muxer can fail with
    incompatible-tag errors; transcode those to the normalized AAC output.
    """
    codec = source_codec.lower() if source_codec else None
    if (
        codec in _M4A_COPY_CODECS
        and source_bitrate is not None
        and source_bitrate <= max_kbps * 1000
    ):
        return ["-c:a", "copy"]
    return ["-c:a", "aac", "-b:a", f"{max_kbps}k", "-ac", "1"]


def _parse_lufs(profile: str) -> str:
    """Extract the integrated loudness target from a profile string.

    e.g. ``"ebuR128:-16LUFS"`` → ``"-16"``.  Falls back to ``"-16"`` when unparseable.
    """
    if ":" in profile:
        _, part = profile.rsplit(":", 1)
        val = part.replace("LUFS", "").strip()
        if val:
            return val
    return "-16"


@dataclass(frozen=True)
class LoudnessMeasurements:
    integrated: float
    threshold: float
    loudness_range: float
    true_peak: float


def _parse_ebur128_summary(stderr: bytes | str | None) -> LoudnessMeasurements:
    """Parse the final ``ebur128=peak=true`` summary emitted by ffmpeg.

    ``ebur128`` is a streaming meter, so it can measure arbitrarily long recordings without the
    memory growth observed in one-pass dynamic ``loudnorm``. The measured values feed the final
    linear loudnorm pass.
    """
    text = (
        stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else str(stderr or "")
    )
    summary = text.rsplit("Summary:", 1)[-1]
    patterns = {
        "integrated": r"Integrated loudness:\s*I:\s*(-?(?:\d+(?:\.\d+)?|inf))\s+LUFS",
        "threshold": r"Integrated loudness:.*?Threshold:\s*(-?(?:\d+(?:\.\d+)?|inf))\s+LUFS",
        "loudness_range": r"Loudness range:\s*LRA:\s*(-?(?:\d+(?:\.\d+)?|inf))\s+LU",
        "true_peak": r"True peak:\s*Peak:\s*(-?(?:\d+(?:\.\d+)?|inf))\s+dBFS",
    }
    values: dict[str, float] = {}
    for name, pattern in patterns.items():
        match = re.search(pattern, summary, re.DOTALL)
        if match is None:
            raise LoudnessMeasurementError(f"missing {name} in ebur128 summary")
        try:
            values[name] = float(match.group(1))
        except ValueError as exc:
            raise LoudnessMeasurementError(f"non-finite {name} in ebur128 summary") from exc
    if any(value != value or value in (float("inf"), float("-inf")) for value in values.values()):
        raise UnusableAudioError("audio has no measurable program loudness")
    return LoudnessMeasurements(**values)


def _linear_loudnorm_filter(profile: str, measured: LoudnessMeasurements) -> str:
    """Build a measured linear loudnorm filter.

    The speech profile's compressor leaves peak headroom so linear normalization should normally
    be feasible. Refuse to let ffmpeg silently fall back to dynamic mode when it is not: that
    fallback is the length-proportional memory path this flow is designed to eliminate.
    """
    target_i = float(_parse_lufs(profile))
    required_gain = target_i - measured.integrated
    # EBU linear mode requires target LRA >= measured LRA. ``dynaudnorm`` owns local speaker
    # leveling; final loudnorm must not silently switch back to the memory-heavy dynamic mode just
    # to squeeze an unusually broad recording into 11 LU.
    target_lra = max(_LOUDNORM_LRA, measured.loudness_range)
    if measured.true_peak + required_gain > _LOUDNORM_TRUE_PEAK + 0.1:
        raise LoudnessMeasurementError(
            "linear loudnorm lacks peak headroom "
            f"({measured.true_peak + required_gain:.2f} dBTP predicted)"
        )
    return (
        f"loudnorm=I={target_i:g}:TP={_LOUDNORM_TRUE_PEAK:g}:LRA={target_lra:g}:"
        f"measured_I={measured.integrated:g}:measured_LRA={measured.loudness_range:g}:"
        f"measured_TP={measured.true_peak:g}:measured_thresh={measured.threshold:g}:"
        "offset=0:linear=true"
    )


def _peak_limited_linear_filter(profile: str, measured: LoudnessMeasurements) -> str:
    """Build the bounded fallback for peak-constrained linear normalization.

    The loudness gain remains one constant multiplier. A short-lookahead limiter follows it only
    to catch peaks that would otherwise exceed the true-peak ceiling. Running the limiter at
    192 kHz approximates true-peak detection without the whole-recording state of dynamic
    ``loudnorm``; its memory is bounded by the resampler and millisecond lookahead buffers.

    Peak limiting can leave unusually high-crest-factor material a little quieter than the
    integrated target. That is preferable to clipping, dynamic-loudnorm memory growth, or dropping
    the episode entirely.
    """
    target_i = float(_parse_lufs(profile))
    required_gain = target_i - measured.integrated
    # Leave 1 dB beyond the -1.5 dBTP program target for AAC reconstruction overshoot.
    limit = 10 ** (_LIMITER_CEILING_DB / 20.0)
    return (
        f"volume={required_gain:g}dB:precision=double,"
        f"aresample={_TRUE_PEAK_SAMPLE_RATE},"
        f"alimiter=limit={limit:.9f}:level=false:latency=true,"
        "aresample=48000"
    )


def _append_audio_filters(
    filtergraph: str, output_label: str, filters: Sequence[str]
) -> tuple[str, str]:
    """Append a serial filter chain to an existing labeled filtergraph."""
    parts = [filtergraph] if filtergraph else []
    current = output_label
    for index, audio_filter in enumerate(filters):
        label = f"post{index}"
        parts.append(f"{current}{audio_filter}[{label}]")
        current = f"[{label}]"
    return ";".join(parts), current


def _balanced_sum(terms: list[str]) -> str:
    """Join ``terms`` with ``+`` as a balanced tree of parentheses.

    FFmpeg refuses a flat chain of about 100 terms or more (``Cannot allocate memory``), so a
    recording with that many cuts could never encode (#2781). The value is unchanged.
    """
    if len(terms) == 1:
        return terms[0]
    middle = len(terms) // 2
    return f"({_balanced_sum(terms[:middle])}+{_balanced_sum(terms[middle:])})"


def _build_streaming_single_source_filter(
    segments: tuple[Segment, ...],
    source_input_idx: dict[str, int],
) -> tuple[str, str] | None:
    """Build a sample-accurate bounded-memory filter for monotonic cuts from one source.

    The generic trim graph fans one input into N parallel ``atrim`` branches and concatenates them.
    FFmpeg can retain decoded frames for branches whose source span starts far in the future, making
    RSS grow with recording duration and cut count. Silence timelines are simpler: one source,
    monotonic non-overlapping keep spans, no inserts or reordering.

    ``aselect`` normally keeps or rejects whole decoder frames, which accumulated visible duration
    drift across many cuts. This graph first fixes the stream at 48 kHz and rewrites source PTS to
    the contiguous decoded-sample clock used by ``SilencePlanner``. It then changes the frame size
    to one sample only in short windows around each cut boundary. The selector compares integer
    sample PTS values, a post-select ``asetpts`` packs retained samples onto the served clock, and a
    final ``asetnsamples`` coalesces them back into normal frames. Work and memory outside the
    boundary windows remain independent of meeting duration and cut count.

    Return ``None`` for timelines that need the generic graph (multi-source concat, inserts,
    reordering, open-ended non-final spans).
    """
    if not segments or any(segment.kind != "source" for segment in segments):
        return None
    source_ids = {segment.source_id for segment in segments}
    if len(source_ids) != 1 or None in source_ids:
        return None
    source_id = next(iter(source_ids))
    previous_end_sample = -1
    terms: list[str] = []
    boundaries: set[int] = set()
    for index, segment in enumerate(segments):
        start = segment.source_start
        end = segment.source_end
        if start is None:
            return None
        start_sample = round(start * _TIMELINE_SAMPLE_RATE)
        if start_sample < previous_end_sample:
            return None
        boundaries.add(start_sample)
        if end is None:
            if index != len(segments) - 1:
                return None
            terms.append(f"gte(pts\\,{start_sample})")
            previous_end_sample = start_sample
        else:
            end_sample = round(end * _TIMELINE_SAMPLE_RATE)
            if end_sample <= start_sample:
                return None
            terms.append(f"gte(pts\\,{start_sample})*lt(pts\\,{end_sample})")
            boundaries.add(end_sample)
            previous_end_sample = end_sample

    # ``asendcmd`` sees the fixed 1024-sample frames immediately upstream. Enter fine framing far
    # enough before each boundary that the next command-check frame still precedes it, and merge
    # overlapping windows so nearby cuts do not thrash the runtime option.
    guard_samples = round(_TIMELINE_BOUNDARY_GUARD_SECONDS * _TIMELINE_SAMPLE_RATE)
    windows: list[list[int]] = []
    for boundary in sorted(boundaries):
        start = max(0, boundary - guard_samples)
        end = boundary + guard_samples
        if windows and start <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], end)
        else:
            windows.append([start, end])
    commands = ";".join(
        command
        for start, end in windows
        for command in (
            f"{start / _TIMELINE_SAMPLE_RATE:.6f} asetnsamples@timeline_cut_frames n 1",
            f"{end / _TIMELINE_SAMPLE_RATE:.6f} "
            f"asetnsamples@timeline_cut_frames n {_TIMELINE_FRAME_SAMPLES}",
        )
    )
    input_idx = source_input_idx[source_id]
    expression = _balanced_sum(terms)
    return (
        f"[{input_idx}:a]"
        f"aresample={_TIMELINE_SAMPLE_RATE},"
        "aformat=channel_layouts=mono,"
        "asetpts=N/SR/TB,"
        f"asetnsamples=n={_TIMELINE_FRAME_SAMPLES}:p=0,"
        f"asettb=1/{_TIMELINE_SAMPLE_RATE},"
        f"asendcmd=c='{commands}',"
        f"asetnsamples@timeline_cut_frames=n={_TIMELINE_FRAME_SAMPLES}:p=0,"
        f"aselect='{expression}',"
        "asetpts=N/SR/TB,"
        f"asetnsamples=n={_TIMELINE_FRAME_SAMPLES}:p=0[program]",
        "[program]",
    )


# ---------------------------------------------------------------------------
# Filtergraph builder (pure — no subprocess, fully testable)
# ---------------------------------------------------------------------------


def build_filter_complex(
    segments: tuple[Segment, ...],
    source_input_idx: dict[str, int],
    asset_input_idx: dict[tuple[str | None, str | None], int],
    loudness_profile: str | None = None,
) -> tuple[str, str]:
    """Build an ffmpeg ``filter_complex`` string from Timeline segments.

    Returns ``(filter_complex_string, output_stream_label)`` where
    ``output_stream_label`` is the label to pass to ``-map`` (e.g. ``"[outa]"``).

    Each source segment uses ``atrim+asetpts`` to extract the correct span; insert
    segments copy their asset input directly.  Multiple segments are joined with
    ``concat``.  An optional ``loudnorm`` is appended when ``loudness_profile`` is set.

    ``source_input_idx`` maps ``source_id -> ffmpeg input index`` (0-based).
    ``asset_input_idx`` maps ``(asset_id, asset_version) -> ffmpeg input index``.
    """
    parts: list[str] = []
    labels: list[str] = []

    for i, seg in enumerate(segments):
        lbl = f"a{i}"
        if seg.kind == "source":
            idx = source_input_idx[seg.source_id]  # type: ignore[index]
            start = seg.source_start or 0.0
            end = seg.source_end
            trim = f"atrim=start={start}:end={end}" if end is not None else f"atrim=start={start}"
            parts.append(f"[{idx}:a]{trim},asetpts=PTS-STARTPTS[{lbl}]")
        elif seg.kind == "insert":
            key = (seg.asset_id, seg.asset_version)
            idx = asset_input_idx[key]
            parts.append(f"[{idx}:a]acopy[{lbl}]")
        labels.append(f"[{lbl}]")

    n = len(labels)

    if n == 1:
        # Single segment: no concat needed.
        joined = "".join(labels)
        if loudness_profile:
            lufs = _parse_lufs(loudness_profile)
            parts.append(f"{joined}loudnorm=I={lufs}:TP=-1.5:LRA=11[outa]")
            return ";".join(parts), "[outa]"
        return ";".join(parts), labels[0]

    # n > 1: concatenate. When branches can differ in format — multiple distinct sources
    # (#122) or an insert asset (#25) spliced beside source audio — normalize every branch to
    # a common mono rate first so ``concat`` never has to negotiate mismatched sample rates /
    # channel layouts (deterministic across ffmpeg versions; complements the pinned-ffmpeg CI
    # decision). Same-source trims (#111) are already uniform, so we skip the extra resample
    # there to keep that graph — and its bytes — minimal. Mono matches the final ``-ac 1``.
    distinct_sources = {s.source_id for s in segments if s.kind == "source"}
    needs_norm = len(distinct_sources) > 1 or any(s.kind == "insert" for s in segments)
    if needs_norm:
        norm_labels: list[str] = []
        for i, lbl in enumerate(labels):
            nlbl = f"n{i}"
            parts.append(f"{lbl}aresample=48000,aformat=channel_layouts=mono[{nlbl}]")
            norm_labels.append(f"[{nlbl}]")
        joined = "".join(norm_labels)
    else:
        joined = "".join(labels)

    if loudness_profile:
        lufs = _parse_lufs(loudness_profile)
        parts.append(f"{joined}concat=n={n}:v=0:a=1[preln]")
        parts.append(f"[preln]loudnorm=I={lufs}:TP=-1.5:LRA=11[outa]")
    else:
        parts.append(f"{joined}concat=n={n}:v=0:a=1[outa]")
    return ";".join(parts), "[outa]"


def _is_single_source_fanout(segments: tuple[Segment, ...]) -> bool:
    """True for the OOM-prone shape: a single-source, all-source, multi-cut timeline.

    This is exactly what :func:`_build_streaming_single_source_filter` renders in bounded memory.
    The generic :func:`build_filter_complex` fans it into N parallel ``atrim`` branches whose
    retained decoded frames make RSS grow with cut count — the OOM that motivated the streaming
    graph (GH#702). The generic graph is legitimate only for multi-source concat and insert
    timelines, so the render dispatch treats this shape reaching the generic graph as a regression.
    """
    if len(segments) <= 1:
        return False
    if any(s.kind != "source" for s in segments):
        return False  # inserts (intro/outro) legitimately use the generic graph
    if any(s.source_end is None for s in segments[:-1]):
        return False  # a non-final open-ended span is a documented generic-path case
    return len({s.source_id for s in segments}) == 1


class StreamingFilterBypassedError(AssertionError):
    """A single-source many-cut timeline reached the generic fan-out graph (GH#702 OOM guard)."""


# ---------------------------------------------------------------------------
# CommandFfmpeg
# ---------------------------------------------------------------------------


class CommandFfmpeg:
    """Runs the real ffmpeg binary.

    **Identity path** (``timeline is None`` or identity digest): re-encodes only when
    the source exceeds the bitrate cap, exactly as before INFRA-3.

    **Filter path** (non-identity timeline or loudnorm): builds a ``filter_complex``
    that trims/concatenates/inserts segments; always re-encodes (copy is incompatible
    with ``filter_complex``).
    """

    def __init__(
        self,
        binary: str = "ffmpeg",
        max_kbps: int = 96,
        timeout_seconds: float | None = None,
        threads: int | None = None,
        memory_floor_bytes: int | None = None,
        phase_gate: NativeWorkGate | None = None,
        finalize_workers: int = 0,
        transport_telemetry: ProviderTransportTelemetry | None = None,
        stop: Callable[[], bool] | None = None,
        max_media_bytes: int | None = None,
    ):
        self.binary = binary
        self.max_kbps = max_kbps
        # Hard wall-clock cap for one probe+encode (None = uncapped, e.g. tests). See module
        # constants above for why an in-flight encode must be bounded.
        self.timeout_seconds = timeout_seconds
        # ffmpeg defaults to "all cores" for AAC. Pin it so concurrent encodes do not
        # multiply into CPU oversubscription on the 4-core Actions runner.
        self.threads = max(1, int(threads)) if threads is not None else None
        self.memory_floor_bytes = memory_floor_bytes
        self.phase_gate = phase_gate
        self.transport_telemetry = transport_telemetry
        self.manages_audio_phases = phase_gate is not None
        # Media-specific size ceiling (issue #497) for remote sources this runner reads directly
        # (the identity/filter render paths below, used when no source-cache copy exists yet).
        self.max_media_bytes = max_media_bytes
        # Shared run-budget predicate; used for the pre-subprocess coordination waits (phase-gate
        # slot, per-host rate limit, distributed lease) so a queued encode yields once the run's
        # wall-clock budget expires instead of waiting out the queue. The ffmpeg subprocess call
        # itself stays bounded only by ``timeout_seconds`` (stop() can't preempt subprocess.run).
        self._stop = stop
        self._finalize_executor = (
            ThreadPoolExecutor(
                max_workers=max(1, int(finalize_workers)),
                thread_name_prefix="audio-finalize",
            )
            if finalize_workers > 0
            else None
        )

    def close(self) -> None:
        """Drain and stop the optional local-finalization executor."""
        if self._finalize_executor is not None:
            self._finalize_executor.shutdown(wait=True)
            self._finalize_executor = None

    def _run_audio_phase(
        self,
        *,
        kind: str,
        label: str,
        stop: Callable[[], bool] | None,
        run: Callable[[], tuple[bytes, bytes]],
    ) -> tuple[bytes, bytes]:
        acquired = False
        if self.phase_gate is not None:
            acquired = self.phase_gate.acquire(kind=kind, label=label, stop=stop)
            if not acquired:
                # acquire() only returns False because ``stop`` fired while queued for a gate
                # slot — not a subprocess hang, so this must not surface as a 2700s ffmpeg
                # timeout. StopRequested routes it to the same skipped_budget / retry-next-run
                # path as the other coordination waits (host rate limit, distributed lease,
                # source cache).
                raise StopRequested(f"native work gate wait for {label!r} stopped")
        try:
            return run()
        finally:
            if acquired and self.phase_gate is not None:
                self.phase_gate.release(kind=kind)

    def _submit_finalize(self, run: Callable[[], tuple[bytes, bytes]]) -> Future | None:
        if self._finalize_executor is None:
            return None
        return self._finalize_executor.submit(run)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def extract_audio(
        self,
        timeline: Timeline | None,
        sources_by_id: dict[str, str],
        dest: Path,
        chapters: list[dict] | None = None,
        *,
        sources: tuple[SourceMedia, ...] | list[SourceMedia] | None = None,
        loudness_profile: str | None = None,
        processing_profile: str | None = None,
        asset_resolver: Callable[[str, str | None], Path] | None = None,
    ) -> None:
        use_filter = (
            timeline is not None and timeline_digest(timeline, tuple(sources or ())) != ""
        ) or bool(loudness_profile or processing_profile)

        if use_filter:
            self._render_filter(
                timeline,
                sources_by_id,
                dest,
                chapters=chapters,
                loudness_profile=loudness_profile,
                processing_profile=processing_profile,
                asset_resolver=asset_resolver,
            )
        else:
            self._render_identity(sources_by_id, dest, chapters=chapters)

    # ------------------------------------------------------------------
    # Identity path: same args as pre-INFRA-3
    # ------------------------------------------------------------------

    def _render_identity(
        self,
        sources_by_id: dict[str, str],
        dest: Path,
        chapters: list[dict] | None = None,
    ) -> None:
        source_url = next(iter(sources_by_id.values()))
        _preflight_remote_source(source_url, self.max_media_bytes)
        probe_timeout = (
            None if self.timeout_seconds is None else min(self.timeout_seconds, _PROBE_TIMEOUT_S)
        )
        stream_info = _probe_audio_stream(
            source_url,
            self.binary,
            timeout=probe_timeout,
            transport_telemetry=self.transport_telemetry,
            stop=self._stop,
        )
        codec_args = encode_args(
            stream_info.bit_rate, self.max_kbps, source_codec=stream_info.codec_name
        )
        thread_args = self._thread_args(codec_args)
        with tempfile.TemporaryDirectory() as tmp:
            # -user_agent only for a remote source (the source-cache may hand us a local file, where
            # ffmpeg rejects the http-only option — see _ua_args).
            inputs = [
                *_ua_args(source_url),
                "-rw_timeout",
                str(_STALL_TIMEOUT_US),
                "-i",
                source_url,
            ]
            chapter_args: list[str] = []
            if chapters:
                meta = Path(tmp) / "chapters.ffmeta"
                meta.write_text(_ffmetadata(chapters))
                inputs += ["-i", str(meta)]
                chapter_args = ["-map_chapters", "1", "-map", "0:a:0"]
            cmd = [
                self.binary,
                "-y",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,crypto,data,http,https,tcp,tls",
                *inputs,
                "-vn",
                *chapter_args,
                *codec_args,
                *thread_args,
                "-movflags",
                "+faststart",
                str(dest),
            ]
            self._run_audio_phase(
                kind="audio",
                label="identity-render",
                stop=self._stop,
                run=lambda: _run_ffmpeg_guarded(
                    cmd,
                    phase="identity-render",
                    timeout=self.timeout_seconds,
                    memory_floor_bytes=self.memory_floor_bytes,
                    rate_limit_urls=(source_url,),  # no-op if it's a local cached copy (#39)
                    transport_telemetry=self.transport_telemetry,
                    stop=self._stop,
                ),
            )

    def _thread_args(self, codec_args: list[str]) -> list[str]:
        return _ffmpeg_thread_args(codec_args, self.threads)

    def _filter_thread_args(self) -> list[str]:
        return _ffmpeg_filter_thread_args(self.threads)

    # ------------------------------------------------------------------
    # Filter path: atrim + concat + optional loudnorm
    # ------------------------------------------------------------------

    def _render_filter(
        self,
        timeline: Timeline | None,
        sources_by_id: dict[str, str],
        dest: Path,
        chapters: list[dict] | None = None,
        loudness_profile: str | None = None,
        processing_profile: str | None = None,
        asset_resolver: Callable[[str, str | None], Path] | None = None,
    ) -> None:
        segs: tuple[Segment, ...] = timeline.segments if timeline is not None else ()
        if processing_profile and processing_profile != PODCAST_SPEECH_PROFILE:
            raise ValueError(f"unknown audio processing profile: {processing_profile}")
        if processing_profile and segs:
            served = sum(segment.served_end - segment.served_start for segment in segs)
            if 0 < served < _MIN_PROCESSABLE_AUDIO_SECONDS:
                raise UnusableAudioError(
                    f"planned audio is only {served:.3f}s after timeline edits"
                )

        # --- collect ordered source inputs (in order of first appearance) ---
        source_ids: list[str] = []
        for seg in segs:
            if seg.kind == "source" and seg.source_id not in source_ids:
                source_ids.append(seg.source_id)  # type: ignore[arg-type]
        if not source_ids:
            source_ids = [next(iter(sources_by_id))]

        # Multi-source concat can fall back to streaming remote URLs directly (no source-cache
        # copy) — same direct-remote-read gap as the identity path, so every source this render
        # will actually read gets the same preflight (issue #497); no-op for cached local paths.
        for sid in source_ids:
            _preflight_remote_source(sources_by_id[sid], self.max_media_bytes)

        source_input_idx = {sid: i for i, sid in enumerate(source_ids)}
        next_idx = len(source_ids)

        # --- collect insert asset inputs ---
        asset_keys: list[tuple[str | None, str | None]] = []
        asset_input_idx: dict[tuple[str | None, str | None], int] = {}
        for seg in segs:
            if seg.kind == "insert":
                key = (seg.asset_id, seg.asset_version)
                if key not in asset_input_idx:
                    if asset_resolver is None:
                        raise ValueError(
                            f"insert segment (asset_id={seg.asset_id!r}) requires an asset_resolver"
                        )
                    asset_input_idx[key] = next_idx
                    asset_keys.append(key)
                    next_idx += 1

        with tempfile.TemporaryDirectory() as tmp:
            # Build input flags. -user_agent only for remote sources (Granicus CDN blocks others);
            # a cached/local source — or the insert assets below — must not get it (_ua_args).
            inputs: list[str] = []
            for sid in source_ids:
                inputs += [
                    *_ua_args(sources_by_id[sid]),
                    "-rw_timeout",
                    str(_STALL_TIMEOUT_US),
                    "-i",
                    sources_by_id[sid],
                ]
            for asset_id, asset_version in asset_keys:
                asset_path = asset_resolver(asset_id, asset_version)  # type: ignore[misc]
                inputs += ["-i", str(asset_path)]

            if segs:
                # Always try the bounded-memory single-source graph first, regardless of profile
                # (GH#702): it — not the generic fan-out — must own the OOM-prone single-source
                # many-cut shape. It returns None for multi-source concat / inserts / reordering,
                # which the generic graph still handles.
                streaming_filter = _build_streaming_single_source_filter(segs, source_input_idx)
                if streaming_filter is not None:
                    filter_str, out_label = streaming_filter
                    # The speech profile appends its measured loudnorm in _render_speech_profile.
                    # On the legacy (no-profile) path loudnorm is otherwise baked into
                    # build_filter_complex, so append it to the streaming output here to keep parity
                    # now that single-source always takes the streaming graph.
                    if not processing_profile and loudness_profile:
                        lufs = _parse_lufs(loudness_profile)
                        filter_str = (
                            f"{filter_str};{out_label}loudnorm=I={lufs}:TP=-1.5:LRA=11[outa]"
                        )
                        out_label = "[outa]"
                else:
                    if _is_single_source_fanout(segs):
                        raise StreamingFilterBypassedError(
                            "single-source many-cut timeline reached build_filter_complex; it must "
                            "render via _build_streaming_single_source_filter (GH#702 OOM guard)"
                        )
                    filter_str, out_label = build_filter_complex(
                        segs,
                        source_input_idx,
                        asset_input_idx,
                        None if processing_profile else loudness_profile,
                    )
            else:
                filter_str, out_label = "[0:a]anull[program]", "[program]"

            if processing_profile:
                self._render_speech_profile(
                    inputs=inputs,
                    base_filter=filter_str,
                    base_output=out_label,
                    dest=dest,
                    tmp=Path(tmp),
                    chapters=chapters,
                    loudness_profile=loudness_profile,
                    rate_limit_urls=tuple(sources_by_id[sid] for sid in source_ids),
                )
                return

            # Chapter metadata (served-time; comes in as a separate input)
            chapter_args: list[str] = []
            if chapters:
                meta = Path(tmp) / "chapters.ffmeta"
                meta.write_text(_ffmetadata(chapters))
                inputs += ["-i", str(meta)]
                chapter_args = ["-map_chapters", str(next_idx)]

            cmd = [
                self.binary,
                "-y",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,crypto,data,http,https,tcp,tls",
                *inputs,
                *self._filter_thread_args(),
                "-filter_complex",
                filter_str,
                "-map",
                out_label,
                "-vn",
                *chapter_args,
                "-c:a",
                "aac",
                "-b:a",
                f"{self.max_kbps}k",
                "-ac",
                "1",
                *self._thread_args(["-c:a", "aac"]),
                "-movflags",
                "+faststart",
                str(dest),
            ]
            self._run_audio_phase(
                kind="audio",
                label="filter-render",
                stop=self._stop,
                run=lambda: _run_ffmpeg_guarded(
                    cmd,
                    phase="filter-render",
                    timeout=self.timeout_seconds,
                    memory_floor_bytes=self.memory_floor_bytes,
                    # Cap concurrent hits per provider for any remote source inputs (#39); local
                    # cached copies / insert assets resolve to no host → no-op.
                    rate_limit_urls=tuple(sources_by_id[sid] for sid in source_ids),
                    transport_telemetry=self.transport_telemetry,
                    stop=self._stop,
                ),
            )

    def _render_speech_profile(
        self,
        *,
        inputs: list[str],
        base_filter: str,
        base_output: str,
        dest: Path,
        tmp: Path,
        chapters: list[dict] | None,
        loudness_profile: str | None,
        rate_limit_urls: tuple[str, ...],
    ) -> None:
        """Bounded-memory speech mastering.

        Pass 1 applies the timeline and local speech leveling once, writes a local lossless FLAC,
        and measures that exact mono signal with streaming ``ebur128``. Pass 2 applies measured
        *linear* loudnorm and AAC encoding. Provider media is read only in pass 1.
        """
        started = time.monotonic()

        def _remaining_timeout() -> float | None:
            if self.timeout_seconds is None:
                return None
            remaining = self.timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(["ffmpeg", "speech-master"], self.timeout_seconds)
            return remaining

        measured_audio = tmp / "speech-leveled.flac"
        measure_graph, measure_out = _append_audio_filters(
            base_filter,
            base_output,
            (*_PODCAST_SPEECH_FILTERS, "ebur128=framelog=quiet:peak=true"),
        )
        measure_cmd = [
            self.binary,
            "-y",
            "-nostats",
            "-loglevel",
            "info",
            "-protocol_whitelist",
            "file,crypto,data,http,https,tcp,tls",
            *inputs,
            *self._filter_thread_args(),
            "-filter_complex",
            measure_graph,
            "-map",
            measure_out,
            "-vn",
            "-c:a",
            "flac",
            *self._thread_args(["-c:a", "flac"]),
            str(measured_audio),
        ]
        _, measure_stderr = self._run_audio_phase(
            kind="audio",
            label="speech-measure",
            stop=self._stop,
            run=lambda: _run_ffmpeg_guarded(
                measure_cmd,
                phase="speech-measure",
                timeout=_remaining_timeout(),
                memory_floor_bytes=self.memory_floor_bytes,
                rate_limit_urls=rate_limit_urls,
                transport_telemetry=self.transport_telemetry,
                stop=self._stop,
            ),
        )
        measured = _parse_ebur128_summary(measure_stderr)

        final_phase = "loudness-render"
        if loudness_profile:
            try:
                final_filter = _linear_loudnorm_filter(loudness_profile, measured)
            except LoudnessMeasurementError:
                final_filter = _peak_limited_linear_filter(loudness_profile, measured)
                final_phase = "loudness-limit-render"
        else:
            final_filter = "anull"
        final_inputs = ["-i", str(measured_audio)]
        chapter_args: list[str] = []
        if chapters:
            meta = tmp / "chapters.ffmeta"
            meta.write_text(_ffmetadata(chapters))
            final_inputs += ["-i", str(meta)]
            chapter_args = ["-map_chapters", "1"]
        final_cmd = [
            self.binary,
            "-y",
            "-nostats",
            "-loglevel",
            "error",
            *final_inputs,
            *self._filter_thread_args(),
            "-filter_complex",
            f"[0:a]{final_filter}[outa]",
            "-map",
            "[outa]",
            "-vn",
            *chapter_args,
            "-c:a",
            "aac",
            "-b:a",
            f"{self.max_kbps}k",
            "-ac",
            "1",
            "-ar",
            "48000",
            *self._thread_args(["-c:a", "aac"]),
            "-movflags",
            "+faststart",
            str(dest),
        ]

        def _finalize() -> tuple[bytes, bytes]:
            return self._run_audio_phase(
                kind="audio-finalize",
                label=final_phase,
                stop=self._stop,
                run=lambda: _run_ffmpeg_guarded(
                    final_cmd,
                    phase=final_phase,
                    timeout=_remaining_timeout(),
                    memory_floor_bytes=self.memory_floor_bytes,
                ),
            )

        future = self._submit_finalize(_finalize)
        if future is None:
            _finalize()
        else:
            future.result()


# ---------------------------------------------------------------------------
# ffprobe helper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AudioStreamInfo:
    codec_name: str | None = None
    bit_rate: int | None = None


def _parse_optional_int(value: object) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def _probe_audio_stream(
    url: str,
    ffmpeg_binary: str = "ffmpeg",
    timeout: float | None = None,
    transport_telemetry: ProviderTransportTelemetry | None = None,
    stop: Callable[[], bool] | None = None,
) -> AudioStreamInfo:
    """Return source audio codec/bitrate via ffprobe, or unknown fields on failure."""
    # Replace only the trailing path component so a parent dir named "ffmpeg" is preserved.
    ffprobe = "ffprobe".join(ffmpeg_binary.rsplit("ffmpeg", 1))
    try:
        with (
            HOST_LIMITER.slot(url, stop=stop),
            DISTRIBUTED_PROVIDER_LEASES.slots([url], stop=stop),
        ):
            out = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    # Browser-compatible UA for a remote probe (else the Granicus CDN 403s it);
                    # omitted for a local cached file (invalid there) — _ua_args.
                    *_ua_args(url),
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "stream=codec_name,bit_rate",
                    "-of",
                    "json",
                    url,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout,
            ).stdout.strip()
        data = json.loads(out or "{}")
        streams = data.get("streams")
        stream = streams[0] if isinstance(streams, list) and streams else {}
        codec_raw = stream.get("codec_name") if isinstance(stream, dict) else None
        codec = str(codec_raw).strip().lower() if codec_raw else None
        bit_rate = _parse_optional_int(stream.get("bit_rate") if isinstance(stream, dict) else None)
        return AudioStreamInfo(codec_name=codec or None, bit_rate=bit_rate)
    except (
        subprocess.TimeoutExpired,
        subprocess.CalledProcessError,
        OSError,
        ValueError,
        TypeError,
        AttributeError,
    ):
        return AudioStreamInfo()


def _probe_audio_bitrate(
    url: str, ffmpeg_binary: str = "ffmpeg", timeout: float | None = None
) -> int | None:
    """Return the source's audio bitrate in bits/sec via ffprobe, or None if unknown.

    ``timeout`` (seconds) bounds the probe so a stalled source can't hang it; on timeout (or any
    other probe failure) we return None, which encode_args treats as "unknown" → safe re-encode."""
    return _probe_audio_stream(url, ffmpeg_binary, timeout=timeout).bit_rate


_MEDIA_PROBE_LOCK = threading.Lock()
_AUDIO_DURATION_DETAILS_CACHE: dict[tuple[str, int, int, str], AudioDurationProbe] = {}
_DURATION_SECS_CACHE: dict[tuple[str, int, int, str], float | None] = {}
_MAX_PROBE_CACHE_ENTRIES = 2048


def clear_media_probe_cache() -> None:
    """Clear the in-process media probe caches (Initiative 2)."""
    with _MEDIA_PROBE_LOCK:
        _AUDIO_DURATION_DETAILS_CACHE.clear()
        _DURATION_SECS_CACHE.clear()


def _probe_duration_secs(path: Path, ffmpeg_binary: str = "ffmpeg") -> float | None:
    """Read container duration from a local file via ffprobe (header-only, fast).

    Used after encoding to capture the served duration before the temp file is deleted,
    so the record carries ``audio_duration_served`` even for providers (Swagit, CivicPlus)
    that never set ``ep.duration``."""
    cache_key: tuple[str, int, int, str] | None = None
    try:
        st = path.stat()
        cache_key = (str(path.resolve()), st.st_size, st.st_mtime_ns, ffmpeg_binary)
        with _MEDIA_PROBE_LOCK:
            if cache_key in _DURATION_SECS_CACHE:
                return _DURATION_SECS_CACHE[cache_key]
    except OSError:
        pass

    # Replace only the trailing path component so a parent dir named "ffmpeg" is preserved.
    ffprobe = "ffprobe".join(ffmpeg_binary.rsplit("ffmpeg", 1))
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10.0,
        ).stdout.strip()
        val = float(out) if out else None
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError, ValueError):
        val = None

    if cache_key is not None:
        with _MEDIA_PROBE_LOCK:
            if len(_DURATION_SECS_CACHE) >= _MAX_PROBE_CACHE_ENTRIES:
                _DURATION_SECS_CACHE.pop(next(iter(_DURATION_SECS_CACHE)))
            _DURATION_SECS_CACHE[cache_key] = val
    return val


# Public alias for cross-module callers (scripts/availability_digest.py, CR2-SC-08) — the
# underscore name stays the internal one this module's own callers use.
probe_duration_secs = _probe_duration_secs


@dataclass(frozen=True)
class AudioDurationProbe:
    """Cheap duration views from ffprobe.

    ``container_duration`` is ``format.duration``: the whole container's advertised duration.
    ``stream_sample_duration`` prefers the first audio stream's ``duration_ts * time_base``, which
    is the endpoint in the stream's sample clock after container edit-list semantics. It is not a
    substitute for decoding PCM when a format omits stream timing, but it avoids a full decode for
    the common M4A/Matroska cases the audit needs to classify first.
    """

    container_duration: float | None = None
    stream_sample_duration: float | None = None
    stream_duration_source: str | None = None
    probe_error: str | None = None


def _parse_positive_float(raw: object) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _duration_from_stream(stream: dict) -> tuple[float | None, str | None]:
    duration_ts = stream.get("duration_ts")
    time_base = stream.get("time_base")
    try:
        if duration_ts is not None and time_base:
            duration = int(duration_ts) * Fraction(str(time_base))
            if duration > 0:
                return float(duration), "stream-duration-ts"
    except (TypeError, ValueError, ZeroDivisionError):
        pass

    duration = _parse_positive_float(stream.get("duration"))
    if duration is not None:
        return duration, "stream-duration"
    return None, None


def _probe_audio_duration_details(path: Path, ffmpeg_binary: str = "ffmpeg") -> AudioDurationProbe:
    """Read container and stream-clock duration without decoding the whole file.

    This is the low-cost first pass for timeline/audio integrity checks. A later audit can fall
    back to bounded PCM decoding only when stream timing is unavailable or contradicts other
    evidence.
    """
    cache_key: tuple[str, int, int, str] | None = None
    try:
        st = path.stat()
        cache_key = (str(path.resolve()), st.st_size, st.st_mtime_ns, ffmpeg_binary)
        with _MEDIA_PROBE_LOCK:
            cached = _AUDIO_DURATION_DETAILS_CACHE.get(cache_key)
            if cached is not None:
                return cached
    except OSError:
        pass

    # Replace only the trailing path component so a parent dir named "ffmpeg" is preserved.
    ffprobe = "ffprobe".join(ffmpeg_binary.rsplit("ffmpeg", 1))
    try:
        out = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "format=duration:stream=duration_ts,time_base,duration",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10.0,
        ).stdout
        data = json.loads(out or "{}")
    except (
        subprocess.TimeoutExpired,
        subprocess.CalledProcessError,
        OSError,
        ValueError,
        TypeError,
    ):
        return AudioDurationProbe(probe_error="ffprobe-error")

    container = _parse_positive_float((data.get("format") or {}).get("duration"))
    streams = data.get("streams") or []
    stream_duration = None
    stream_source = None
    if streams and isinstance(streams[0], dict):
        stream_duration, stream_source = _duration_from_stream(streams[0])
    probe_error = None
    if container is None and stream_duration is None:
        probe_error = "no-duration-metadata"
    res = AudioDurationProbe(
        container_duration=container,
        stream_sample_duration=stream_duration,
        stream_duration_source=stream_source,
        probe_error=probe_error,
    )
    if cache_key is not None and probe_error != "ffprobe-error":
        with _MEDIA_PROBE_LOCK:
            if len(_AUDIO_DURATION_DETAILS_CACHE) >= _MAX_PROBE_CACHE_ENTRIES:
                _AUDIO_DURATION_DETAILS_CACHE.pop(next(iter(_AUDIO_DURATION_DETAILS_CACHE)))
            _AUDIO_DURATION_DETAILS_CACHE[cache_key] = res
    return res


def _probe_served_duration_secs(path: Path, ffmpeg_binary: str = "ffmpeg") -> float | None:
    """Served-duration probe for ``audio_duration_served``, on the exact audio-stream sample
    clock rather than the container's advisory ``format.duration`` (issue #849).

    ``format.duration`` (what ``_probe_duration_secs`` reads) is the MP4 ``mvhd`` duration at the
    coarse movie timescale plus edit-list presentation rounding; for AAC-in-MP4 it legitimately
    disagrees with the played audio by up to ~1s. ``audio_duration_served`` is meant to be the
    real played length, and the timeline-audio audit already treats ``duration_ts * time_base``
    (``stream_sample_duration``) as that ground truth — using a different, coarser clock for the
    stored field is what let it drift from the audit's own measurement. Falls back to the
    container duration only when the file has no usable stream timing.
    """
    probe = _probe_audio_duration_details(path, ffmpeg_binary=ffmpeg_binary)
    if probe.stream_sample_duration is not None:
        return probe.stream_sample_duration
    return probe.container_duration


# ---------------------------------------------------------------------------
# Header-only duration probe (range reads, no full download)
# ---------------------------------------------------------------------------
#
# Every hosted episode is a single-moov MP4/M4A written by this project's own ffmpeg finalize
# pass with ``-movflags +faststart`` (moov before mdat) — see the encode call sites in this
# module. ``format.duration`` and the stream's ``duration_ts``/``time_base`` (the exact fields
# ``_probe_audio_duration_details`` reads) live entirely in ``moov``; ffprobe never touches
# ``mdat`` to answer that query, whether it's given the whole file or just the header. So
# fetching only ``ftyp``+``moov`` via range reads yields bit-identical values to a full
# download, at a fraction of the bytes (moov is typically well under 1% of file size). See
# review's timeline-audio-integrity notes for the empirical check that backs this claim, and
# ``check_timeline_integrity``'s ``probe_audio_full`` reconciliation for the ongoing guard.

# First range read when locating `moov`. Comfortably covers `ftyp`+`moov` for most episodes in
# one round trip; `moov` grows with episode length (its per-frame stsz/stco tables dominate), so
# the longest meetings need a second, exactly-sized read (see ``_fetch_mp4_header``).
_MP4_INITIAL_RANGE_BYTES = 65536

# Sanity cap on a claimed `moov` size before trusting it enough to issue the second range read.
# Guards against parsing garbage as a box header (a non-MP4 or corrupt object) and turning that
# into an unbounded fetch — if the declared size is implausible, fall back to a full download.
_MP4_MAX_MOOV_BYTES = 32 * 1024 * 1024


def _mp4_moov_extent(buf: bytes) -> tuple[int, int] | None:
    """Scan top-level MP4 box headers in a *prefix* of a file to find ``moov``'s exact
    ``[start, end)`` byte extent.

    Returns ``None`` when ``moov``'s header isn't present in ``buf`` yet (need a larger initial
    read), or a box with an unresolvable size (0-sized "extends to EOF", or malformed) is hit
    before ``moov`` is found — e.g. ``mdat`` appears first, meaning the object was not written
    moov-before-mdat and this fast path does not apply.
    """
    pos = 0
    n = len(buf)
    while pos + 8 <= n:
        size = int.from_bytes(buf[pos : pos + 4], "big")
        box_type = buf[pos + 4 : pos + 8]
        header_len = 8
        if size == 1:
            if pos + 16 > n:
                return None  # 64-bit largesize field not fully read yet
            size = int.from_bytes(buf[pos + 8 : pos + 16], "big")
            header_len = 16
        if box_type == b"moov":
            if size < header_len:
                return None
            return pos, pos + size
        if size == 0 or size < header_len:
            return None  # box extends to EOF, or malformed — not resolvable from a prefix
        pos += size
    return None


def _fetch_mp4_header(get_range: Callable[[int, int], bytes | None]) -> bytes | None:
    """Fetch just the ``ftyp``+``moov`` bytes of an MP4/M4A object via ``get_range(start, end)``
    (inclusive byte offsets, HTTP Range semantics), or ``None`` if that isn't possible.

    At most two range reads: an initial chunk to locate ``moov``'s header, and — only if
    ``moov`` extends past that chunk — one more sized exactly to its declared length. Never
    reads ``mdat``.
    """
    buf = get_range(0, _MP4_INITIAL_RANGE_BYTES - 1)
    if not buf:
        return None
    extent = _mp4_moov_extent(buf)
    if extent is None:
        return None
    start, end = extent
    if end <= len(buf):
        return buf[:end]
    if end - start > _MP4_MAX_MOOV_BYTES:
        return None
    rest = get_range(len(buf), end - 1)
    if not rest:
        return None
    header = buf + rest
    if len(header) < end:
        return None  # short second read (e.g. a truncated/corrupt object) — don't trust it
    return header[:end]


def _probe_audio_duration_header(
    get_range: Callable[[int, int], bytes | None],
    ffmpeg_binary: str = "ffmpeg",
) -> AudioDurationProbe | None:
    """Header-only variant of :func:`_probe_audio_duration_details`: fetches only the
    ``ftyp``/``moov`` boxes (via range reads, see :func:`_fetch_mp4_header`) instead of
    downloading the whole object, then runs the identical ffprobe query against just those
    bytes.

    Returns ``None`` (not an error probe) when the header can't be isolated this way — e.g. the
    object isn't moov-before-mdat, or a range read failed — so the caller falls back to a full
    download + :func:`_probe_audio_duration_details` instead of reporting a false result.
    """
    header = _fetch_mp4_header(get_range)
    if header is None:
        return None
    with tempfile.TemporaryDirectory() as t:
        dest = Path(t) / "header.m4a"
        dest.write_bytes(header)
        return _probe_audio_duration_details(dest, ffmpeg_binary=ffmpeg_binary)


def probe_hosted_audio_duration_seconds(
    storage,
    key: str,
    *,
    ffmpeg_binary: str = "ffmpeg",
) -> tuple[float | None, str | None]:
    """Probe a hosted audio object's duration via bounded range reads only."""
    if not key or storage is None or not hasattr(storage, "get_range"):
        return None, "no-range-probe"
    try:
        probe = _probe_audio_duration_header(
            lambda start, end: storage.get_range(key, start, end),
            ffmpeg_binary=ffmpeg_binary,
        )
    except Exception:
        return None, "header-range-failed"
    if probe is None:
        return None, "header-unavailable"
    if probe.stream_sample_duration is not None and probe.stream_sample_duration > 0:
        return probe.stream_sample_duration, probe.stream_duration_source or "stream-sample"
    if probe.container_duration is not None and probe.container_duration > 0:
        return probe.container_duration, "container-duration"
    return None, probe.probe_error or "no-duration-metadata"


# ---------------------------------------------------------------------------
# Materialization stats + pipeline
# ---------------------------------------------------------------------------


@dataclass
class MaterializeStats:
    hosted: int = 0  # newly hosted this run (encoded + credited)
    encoded: int = 0  # downloaded + ffmpeg + uploaded — the expensive path; drives the time budget
    credited: int = 0  # object already in storage, only its URL (re)attached — near-free
    reused: int = 0  # already in manifest / storage
    skipped_budget: int = 0  # deferred to a later run
    skipped_backoff: int = 0  # deferred: still inside a post-failure backoff window (#120)
    errors: list[str] = field(default_factory=list)
    bytes_written: int = 0  # total bytes of objects uploaded this run (for cost accounting)
    rate_limited: int = 0  # encode attempts that hit HTTP 403 / provider throttle (GH#300)
    defer_reasons: dict[str, int] = field(default_factory=dict)
    defer_samples: list[str] = field(default_factory=list)

    def defer(
        self,
        reason: str,
        *,
        backoff: bool = False,
        sample: str | None = None,
    ) -> None:
        """Record restartable audio work left for a later run."""
        if backoff:
            self.skipped_backoff += 1
        else:
            self.skipped_budget += 1
        self.defer_reasons[reason] = self.defer_reasons.get(reason, 0) + 1
        if sample and len(self.defer_samples) < 5:
            self.defer_samples.append(sample)


def _should_host(episode: Episode, city: City) -> bool:
    if episode.media_kind == "hls":
        return True
    return city.extract_audio  # direct source, opt-in extraction


def _hosted_keys(city: City, storage: StorageBackend) -> set[str] | None:
    """The set of audio object keys actually present in storage for this source, fetched in a
    single ``list_objects`` call over the source prefix. ``None`` when the backend can't list
    (callers then fall back to a per-episode ``exists()`` probe). This is what lets the reuse
    short-circuit trust the *storage*, not just the record: a record can carry a
    ``hosted_audio_url`` whose object was never written or has since been GC'd — most acutely for
    Swagit, whose presigned *source* URL expires while its stable spec hash keeps matching, so a
    record-only check concludes "already hosted" forever and never re-materializes (issue #116)."""
    if not hasattr(storage, "list_objects"):
        return None
    prefix = f"{city.provider}/{source_key(city)}/"
    return {key for key, _ in storage.list_objects(prefix)}


_HOSTED_KEYS_LIST_THRESHOLD = 8


def _storage_verification_epoch(storage: StorageBackend) -> str | None:
    """Return an optional backend epoch used to invalidate trusted pointers.

    Existing storage backends do not expose an epoch, so this is deliberately capability-based.
    A backend that can detect bucket replacement/restore may expose ``verification_epoch`` without
    coupling the audio pipeline to a concrete B2/S3 implementation.
    """
    epoch = getattr(storage, "verification_epoch", None)
    return str(epoch) if epoch is not None else None


def _audio_verification_matches(ep: Episode, key: str, spec: str, storage: StorageBackend) -> bool:
    marker = ep.audio_verification if isinstance(ep.audio_verification, dict) else {}
    return (
        marker.get("key") == key
        and marker.get("spec_hash") == spec
        and marker.get("epoch") == _storage_verification_epoch(storage)
    )


def _mark_audio_verified(ep: Episode, key: str, spec: str, storage: StorageBackend) -> None:
    epoch = _storage_verification_epoch(storage)
    current = ep.audio_verification if isinstance(ep.audio_verification, dict) else {}
    if (
        current.get("key") == key
        and current.get("spec_hash") == spec
        and current.get("epoch") == epoch
        and current.get("verified_at")
    ):
        return
    ep.audio_verification = {
        "key": key,
        "spec_hash": spec,
        "verified_at": datetime.now(UTC).isoformat(),
        "epoch": epoch,
    }


class HostedKeysCache:
    """Thread-safe per-pass cache of :func:`_hosted_keys`, keyed by source.

    The H5 PR3 global queue dispatches ``AudioStage`` once per *episode* rather than once
    per source, so that an episode from any source can be processed in true
    newest-everywhere-first priority order. Without this cache, ``materialize_audio()``
    would call ``storage.list_objects()`` on the same source prefix once per episode —
    thousands of redundant listings for a single source, which is what stretched a
    stopped shard's drain to tens of minutes (issue #344). Each source's listing is
    fetched at most once per cache (i.e. once per global pass) and shared across however
    many worker threads end up processing that source's episodes concurrently.
    """

    def __init__(self, *, list_threshold: int = _HOSTED_KEYS_LIST_THRESHOLD) -> None:
        self._keys: dict[str, set[str] | None] = {}
        self._probes: dict[str, int] = collections.defaultdict(int)
        self._list_threshold = max(1, int(list_threshold))
        self._locks: dict[str, threading.Lock] = collections.defaultdict(threading.Lock)
        self._guard = threading.Lock()

    def get(self, city: City, storage: StorageBackend) -> set[str] | None:
        key = source_key(city)
        with self._guard:
            lock = self._locks[key]
        with lock:
            if key not in self._keys:
                self._keys[key] = _hosted_keys(city, storage)
            return self._keys[key]

    def present(self, city: City, storage: StorageBackend, key: str) -> bool:
        """Check one untrusted key cheaply, escalating to one prefix list for a large batch.

        Trusted pointers bypass this method entirely.  For a small dirty set, direct existence
        probes avoid paying for an otherwise unnecessary prefix LIST; larger batches retain the
        existing one-list-per-source behavior.
        """
        source = source_key(city)
        with self._guard:
            lock = self._locks[source]
        with lock:
            if source in self._keys:
                keys = self._keys[source]
                # A cached ``None`` means this backend can't list (see ``_hosted_keys``), not
                # "no keys" -- keep falling back to a direct probe rather than reporting every
                # key absent, matching the un-cached no-list_objects branch below.
                return key in keys if keys is not None else bool(storage.exists(key))
            self._probes[source] += 1
            if self._probes[source] < self._list_threshold or not hasattr(storage, "list_objects"):
                return bool(storage.exists(key))
            keys = _hosted_keys(city, storage)
            self._keys[source] = keys
            return keys is not None and key in keys


def audio_audit_partition(uid: str, *, partitions: int = 32) -> int:
    """Stable partition assignment for bounded audio integrity audits."""
    count = max(1, int(partitions))
    return int.from_bytes(hashlib.sha256(uid.encode()).digest()[:8], "big") % count


def audit_verified_audio(
    episodes: list[Episode],
    storage: StorageBackend,
    *,
    partition: int,
    partitions: int = 32,
    max_workers: int = 8,
) -> tuple[int, int]:
    """HEAD every trusted pointer in one partition and clear missing ones.

    The caller owns persistence.  Clearing the pointer makes the normal AudioStage path enqueue
    repair while preserving the stable episode UID; no prefix listing is needed.

    A partition is a stable ~1/``partitions`` hash slice of the catalog (see
    :func:`audio_audit_partition`), not a fixed item count: the whole slice is checked every time
    this partition comes up, so the full catalog gets one complete sweep every ``partitions`` runs
    regardless of how large it grows. HEAD checks are dispatched concurrently (they're small,
    unmetered-request I/O, not CPU work) so a run stays fast even as the per-partition slice
    grows; the caller is responsible for bounding total run time (e.g. skipping remaining sources
    once a wall-clock budget is spent) rather than this function bounding item count.
    """
    selected = sorted(
        (
            ep
            for ep in episodes
            if ep.uid and audio_audit_partition(ep.uid, partitions=partitions) == partition
        ),
        key=lambda ep: ep.uid or "",
    )
    candidates: list[tuple[Episode, str, str]] = []
    for ep in selected:
        marker = ep.audio_verification if isinstance(ep.audio_verification, dict) else {}
        key = marker.get("key")
        spec = marker.get("spec_hash")
        # A "legacy" episode's audio_spec_hash is a sentinel for "recipe unknown", not the real
        # spec: _mark_audio_verified still records the actually-computed spec in the marker (see
        # materialize_audio's reuse path), so comparing spec_hash for exact equality here would
        # reject every legacy marker on every run and never actually verify that whole class of
        # pointer.
        if (
            not isinstance(key, str)
            or not key
            or key != ep.audio_key
            or not isinstance(spec, str)
            or (spec != ep.audio_spec_hash and ep.audio_spec_hash != "legacy")
        ):
            if marker:
                ep.audio_verification = {}
            continue
        candidates.append((ep, key, spec))

    if not candidates:
        return 0, 0

    def _probe(item: tuple[Episode, str, str]) -> bool:
        _ep, key, _spec = item
        return storage.exists(key)

    if max_workers > 1 and len(candidates) > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(_probe, candidates))
    else:
        results = [_probe(item) for item in candidates]

    checked = missing = 0
    for (ep, key, spec), exists in zip(candidates, results, strict=True):
        checked += 1
        if not exists:
            ep.audio_verification = {}
            ep.stage_completion.pop("audio", None)
            ep.hosted_audio_url = None
            ep.audio_key = None
            ep.audio_spec_hash = None
            missing += 1
        else:
            _mark_audio_verified(ep, key, spec, storage)
    return checked, missing


@dataclass(frozen=True)
class AudioArtifact:
    """Successful audio result shared by duplicate stable-meeting source views."""

    key: str
    spec: str
    url: str
    duration: float | None
    size: int | None
    encoded_at: str | None


class AudioArtifactCache:
    """Thread-safe run-local coalescing for identical stable-uid + audio-recipe work."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._canonical_sources: dict[tuple[str, str], str] = {}
        self._values: dict[tuple[str, str, str], AudioArtifact] = {}
        self._inflight: set[tuple[str, str, str]] = set()

    def register(self, provider: str, source: str, uid: str) -> None:
        with self._condition:
            identity = (provider, uid)
            current = self._canonical_sources.get(identity)
            if current is None or source < current:
                self._canonical_sources[identity] = source

    def canonical_source(self, provider: str, source: str, uid: str) -> str:
        with self._condition:
            return self._canonical_sources.get((provider, uid), source)

    def claim(self, key: tuple[str, str, str]) -> tuple[bool, AudioArtifact | None]:
        with self._condition:
            while key in self._inflight:
                self._condition.wait()
            value = self._values.get(key)
            if value is not None:
                return False, value
            self._inflight.add(key)
            return True, None

    def complete(self, key: tuple[str, str, str], value: AudioArtifact) -> None:
        with self._condition:
            self._values[key] = value
            self._inflight.discard(key)
            self._condition.notify_all()

    def abort(self, key: tuple[str, str, str]) -> None:
        with self._condition:
            self._inflight.discard(key)
            self._condition.notify_all()


def _sources_by_id(ep: Episode, source_url: str) -> dict[str, str]:
    """Map source_id → resolved URL.

    For multi-source concat episodes (``len(ep.sources) > 1``), each ``SourceMedia.ref``
    is a stable direct-MP4 URL set by the concat planner — no re-resolution needed.
    For single-source episodes, the freshly-resolved ``source_url`` is used (it may be a
    short-lived presigned URL, so we don't cache it on the record).
    """
    if ep.sources and len(ep.sources) > 1:
        return {s.id: s.ref for s in ep.sources}
    if ep.sources:
        return {ep.sources[0].id: source_url}
    return {"s0": source_url}


def _concat_render_timeline(
    sources: list[SourceMedia], combined: Path
) -> tuple[Timeline, dict[str, str]]:
    """A synthesized single-segment Timeline + ``by_id`` pointing at *combined*.

    Spans the same total served duration as the persisted multi-segment EDL (the same
    sources in the same order), but shaped as one monotonic single-source segment that's
    exactly full-span (``served_*`` == ``source_*``) — ``timeline_digest`` treats that as the
    identity case (see ``timeline.py::_is_identity``), so with no loudness/processing profile
    configured the encoder takes the cheaper ``_render_identity`` copy path; with a profile set
    (production always sets ``audio_processing_profile``) it takes ``_render_filter`` ->
    ``_build_streaming_single_source_filter`` instead of the legacy multi-input
    ``filter_complex`` fan-out. Either way is correct here: there are no cuts left to apply once
    the segments are already concatenated, so identity-copy and the streaming path produce the
    same audio. Render-time only — never persisted onto the episode record; ``ep.timeline`` keeps
    the real per-segment EDL the concat planner built (clips/soundbites still need the original
    per-segment source URLs to extract a single clip without downloading the whole meeting).
    """
    total = sum(src.duration or 0.0 for src in sources)
    timeline = Timeline(
        version="",
        segments=(
            Segment(
                served_start=0.0,
                served_end=total,
                kind="source",
                source_id="combined",
                source_start=0.0,
                source_end=total,
            ),
        ),
    )
    return timeline, {"combined": str(combined)}


def _served_duration(ep: Episode) -> float | None:
    """The EDL (cue) clock when a timeline plan exists, or the source duration as a fallback.

    Derived through the single :func:`citypods.timeline.edl_duration` primitive rather than a
    local re-implementation, for both edited *and* identity timelines. An identity timeline
    still carries one real, already-known full-span segment
    (:func:`citypods.timeline.identity_timeline` / ``_is_identity``) from the same
    silence-planning pass that already downloaded and analyzed the source — ``edl_duration``
    reads it correctly either way. Gating on
    ``timeline_digest(tl, ep.sources) != ""`` here would be a bug: that empty-string sentinel is a
    cache-invalidation signal ("no edits, so don't force a re-encode"), not a "no duration data"
    signal, and using it as one silently discarded an already-known length in favor of
    ``ep.duration`` (raw provider-reported source duration) — frequently unpopulated for
    providers that never advertise a meeting length in feed metadata (e.g. Granicus), leaving
    ``audio_duration_served`` permanently unknown for otherwise-fully-processed episodes. Only a
    genuinely absent timeline (no plan ever ran — true legacy v1 records) falls back to
    ``ep.duration``.

    NOTE (review/20, GH#702 PR3 / #705): the value this returns is the **EDL** clock, not the
    probed hosted-stream duration. It is only acceptable as a backfill estimate for
    ``audio_duration_served`` *when no probe is available* (``_backfill_served_duration`` is
    fill-when-missing) and as the size input to encode-RSS estimation. The probed hosted-stream
    duration is authoritative for ``audio_duration_served`` — see
    :func:`citypods.stages._refresh_served_duration_from_audio`, which probes every timeline
    (identity and edited alike) so the EDL and the real enclosure are not conflated."""
    tl = ep.timeline
    if tl is not None and tl.segments:
        # edl_duration can itself return None (a degenerate zero/negative-span timeline) even
        # with non-empty segments — fall through to ep.duration rather than propagating that.
        from_edl = edl_duration(tl)
        if from_edl is not None:
            return from_edl
    if ep.duration is None:
        return None
    duration = float(ep.duration)
    return duration if duration > 0 else None


def _has_non_identity_timeline(ep: Episode) -> bool:
    return ep.timeline is not None and timeline_digest(ep.timeline, ep.sources) != ""


# Encode peak-RSS cost model (H8 reservation admission). The legacy one-pass dynamic loudnorm path
# grows with recording length (observed 9–13 GiB on long meetings), so its conservative
# duration-scaled model remains for compatibility. ``podcast-speech-v2`` uses only streaming
# filters, a local FLAC intermediate, and measured *linear* loudnorm; its memory reservation is
# fixed instead of duration-scaled. The mid-flight floor remains the backstop for either path.
_ENCODE_RSS_COPY_BYTES = 300 * 1024 * 1024  # copy path (no filter): tiny, bounded
_ENCODE_RSS_BASE_BYTES = 350 * 1024 * 1024  # filtergraph + AAC encoder baseline
# 2026-06-15 telemetry from audio run #10 showed long loudnorm/filter jobs peaking around
# 9-13 GiB; the prior 32 MiB/min coefficient and 6.5 GiB clamp admitted too many long jobs.
_ENCODE_RSS_PER_MINUTE_BYTES = 64 * 1024 * 1024
_ENCODE_RSS_UNKNOWN_BYTES = 12_000 * 1024 * 1024
_ENCODE_RSS_MAX_BYTES = 12_000 * 1024 * 1024
_ENCODE_RSS_STREAMING_BYTES = 768 * 1024 * 1024


def estimate_encode_rss_bytes(
    ep: Episode, *, loudness_profile: str = "", processing_profile: str = ""
) -> int:
    """Predict an encode's peak RSS so the reservation accountant can admit by future load.

    The production speech profile has a fixed reservation because every filter in both passes is
    streaming and the intermediate is on disk. Legacy filter encodes retain the duration-scaled
    model: served length comes from the EDL or feed duration and is clamped to the observed ceiling.
    Unknown-length legacy encodes reserve conservatively so they run alone.
    """
    if processing_profile == PODCAST_SPEECH_PROFILE:
        return _ENCODE_RSS_STREAMING_BYTES
    use_filter = _has_non_identity_timeline(ep) or bool(loudness_profile or processing_profile)
    if not use_filter:
        return _ENCODE_RSS_COPY_BYTES
    served = _served_duration(ep)
    if served is None or served <= 0:
        return _ENCODE_RSS_UNKNOWN_BYTES
    est = _ENCODE_RSS_BASE_BYTES + int(_ENCODE_RSS_PER_MINUTE_BYTES * (served / 60.0))
    return min(est, _ENCODE_RSS_MAX_BYTES)


def _backfill_served_duration(ep: Episode) -> str:
    """Report whether a measured served duration is already present.

    The strict duration contract treats served duration as authoritative only when it comes from a
    direct probe of the hosted artifact (or a reused artifact carrying that same probed value).
    Missing served duration stays missing rather than being inferred from timeline or source
    metadata.
    """
    if ep.audio_duration_served is not None and ep.audio_duration_served > 0:
        return "existing"
    return "unknown"


def materialize_audio(
    city: City,
    episodes: list[Episode],
    *,
    storage: StorageBackend,
    ffmpeg: FfmpegRunner,
    max_kbps: int,
    loudness_profile: str = "",
    processing_profile: str = "",
    resolve_media_url: Callable[[Episode], str],
    stop: Callable[[], bool] | None = None,
    source_cache: SourceCache | None = None,
    max_workers: int = 1,
    resource_admission: object | None = None,
    native_work_gate: NativeWorkGate | None = None,
    memory_reservation: MemoryReservation | None = None,
    transport_telemetry: ProviderTransportTelemetry | None = None,
    hosted_keys_cache: HostedKeysCache | None = None,
    audio_artifact_cache: AudioArtifactCache | None = None,
) -> MaterializeStats:
    """(Re-)host audio for episodes that need it, content-addressed by audio spec.

    Mutates each episode in place (``audio_key`` / ``audio_spec_hash`` / ``hosted_audio_url``);
    the caller persists these onto the record store. An episode is re-encoded only when its
    audio spec changed (e.g. chapters added, bitrate policy bumped) *or* its referenced object
    has gone missing from storage — otherwise the existing object is reused for free. A
    ``"legacy"`` artifact is reusable only while no explicit loudness/processing recipe is active;
    named recipes invalidate it because its original byte recipe is unknown.

    A large backfill is spread over successive runs by ``stop()``: a shared predicate that goes
    True once the run's wall-clock window is spent *or* a newer Build & Deploy run is queued behind
    this one. Only the expensive encode path consults it — cheap reuse/credit/backoff bookkeeping
    always runs — so a superseded run still finishes its in-flight encode, persists, and deploys
    (graceful yield) rather than being hard-cancelled mid-deploy.

    ``source_cache``, when provided, supplies locally downloaded audio files so the encode pass
    can read from disk rather than streaming the rate-limited source a second time (the first
    download is done by SilencePlanner in the preceding TimelineStage).

    ``max_workers`` controls the inner ThreadPoolExecutor for the encode loop. Workers are
    almost entirely I/O-bound (rate-limited HLS streaming), so this can safely exceed the
    number of CPU cores.

    ``hosted_keys_cache``, when provided, shares one ``list_objects`` listing per source across
    every call for that source during the cache's lifetime — needed because the global queue
    (H5 PR3) invokes this function once per *episode*, not once per source (issue #344).

    ``audio_artifact_cache`` lets duplicate source views share one successful artifact and encode
    while leaving their source-scoped records independent (GH#421).
    """
    stats = MaterializeStats()
    now = datetime.now(UTC)

    # Deferred-but-out-of-backoff episodes first: when a feature lands that unblocks
    # previously-deferred meetings (e.g. SwagitConcatPlanner), those episodes get encode
    # slots before fresh ones so the backlog drains within the current run window.
    episodes = sorted(
        episodes,
        key=lambda ep: 0 if (ep.materialize_attempts > 0 and not _in_backoff(ep, now)) else 1,
    )

    def _present(key: str, ep: Episode | None = None, spec: str | None = None) -> bool:
        if (
            ep is not None
            and spec is not None
            and _audio_verification_matches(ep, key, spec, storage)
        ):
            return True
        if hosted_keys_cache is not None:
            return hosted_keys_cache.present(city, storage, key)
        return storage.exists(key)

    # Cheap pass: handle reuse / credit / backoff inline (always sequential — fast).
    # Collect episodes that need the expensive encode into to_encode.
    to_encode: list[tuple[Episode, str, str]] = []  # (ep, spec, key)
    encode_cache_keys: dict[int, tuple[str, str, str]] = {}
    # CR2-CP-45: a cache_key whose leader (earlier episode in *this same* `episodes` list) fell
    # through to to_encode — its claim() won't resolve (complete()/abort()) until the encode pass
    # below runs, possibly on another thread. A second episode sharing that key must not call
    # claim() again on this same (still cheap-pass) thread: it would wait() on a condition only
    # the not-yet-started encode step can signal, deadlocking this thread against itself.
    pending_encode_keys: set[tuple[str, str, str]] = set()
    ffmpeg_binary = getattr(ffmpeg, "binary", "ffmpeg")
    src_key = source_key(city)
    stats_lock = threading.Lock()

    def _defer_sample(ep: Episode, reason: str) -> str:
        return f"{ep.uid or ep.guid}:{reason}"

    def _log_audio_defer(
        ep: Episode,
        reason: str,
        *,
        backoff: bool = False,
        detail: str | None = None,
    ) -> None:
        with stats_lock:
            stats.defer(reason, backoff=backoff, sample=_defer_sample(ep, reason))
        label = ep.uid or ep.guid
        msg = (
            f"[enrich] audio materialize deferred slug={city.slug} provider={city.provider} "
            f"source={src_key} uid={label} guid={ep.guid} reason={reason}"
        )
        if detail:
            msg += f" detail={detail.replace(chr(10), ' ')[:200]}"
        print(msg, flush=True)

    def _stop_defer_reason(exc: StopRequested) -> str:
        detail = str(exc).lower()
        if "source cache" in detail:
            return "source-cache-stop"
        if "lease" in detail:
            return "provider-lease-stop"
        if "rate" in detail or "host" in detail or "throttle" in detail:
            return "provider-throttle-stop"
        return "stop-requested"

    def _artifact(ep: Episode) -> AudioArtifact:
        return AudioArtifact(
            key=str(ep.audio_key),
            spec=str(ep.audio_spec_hash),
            url=str(ep.hosted_audio_url),
            duration=ep.audio_duration_served,
            size=ep.audio_bytes,
            encoded_at=ep.audio_encode_time,
        )

    def _apply_artifact(ep: Episode, artifact: AudioArtifact) -> None:
        ep.audio_key = artifact.key
        ep.audio_spec_hash = artifact.spec
        ep.hosted_audio_url = artifact.url
        ep.audio_bytes = artifact.size
        ep.audio_encode_time = artifact.encoded_at
        # The audio is identical across a coalesced recipe, so the served duration is a content
        # property: adopt the shared artifact's value when it has one, but never downgrade a
        # follower's own probed duration to a missing/zero one. A *credited* canonical winner can
        # carry no probe, which previously regressed a follower to 0s and tripped H16
        # served_duration / current_artifact_changed (GH#421 follow-up). Backfill from the episode's
        # own timeline/source as a final fallback.
        if artifact.duration and artifact.duration > 0:
            set_served_duration_seconds(ep, artifact.duration)
        ep.materialize_attempts = 0
        ep.materialize_last_attempt = None
        ep.materialize_error = None
        ep.materialize_error_spec_hash = None
        ep.materialize_error_probed_seconds = None
        ep.materialize_error_declared_seconds = None
        _backfill_served_duration(ep)

    for ep in episodes:
        if not _should_host(ep, city):
            continue

        # ``loudness`` was the pre-fallback error code used by peak-headroom failures. Retry those
        # immediately once under the fixed profile instead of preserving up to 30 days of stale
        # exponential backoff. New measurement/parsing failures use ``loudness_measurement`` and
        # retain normal backoff behavior.
        if processing_profile == PODCAST_SPEECH_PROFILE and ep.materialize_error == "loudness":
            ep.materialize_attempts = 0
            ep.materialize_last_attempt = None
            ep.materialize_error = None
            ep.materialize_error_spec_hash = None
            ep.materialize_error_probed_seconds = None
            ep.materialize_error_declared_seconds = None

        spec = audio_spec_hash(
            ep,
            max_kbps=max_kbps,
            loudness_profile=loudness_profile,
            processing_profile=processing_profile,
        )
        uid = ep.uid or ep.guid
        cache_key = (city.provider, uid, spec)
        # See pending_encode_keys above: a same-call duplicate skips the shared cache entirely
        # (materializes independently) rather than risking a self-deadlock on claim().
        cache = None if cache_key in pending_encode_keys else audio_artifact_cache
        if cache is not None:
            leader, cached = cache.claim(cache_key)
            if not leader:
                assert cached is not None
                _apply_artifact(ep, cached)
                stats.reused += 1
                print(
                    f"[enrich] audio reused slug={city.slug} provider={city.provider} "
                    f"source={src_key} uid={uid} reason=deduplicated-run",
                    flush=True,
                )
                continue
        # Already hosted with a matching spec (or carried over from the legacy manifest while no
        # explicit audio recipe is configured)? A named loudness/processing profile is a real byte
        # recipe, so it intentionally invalidates legacy artifacts that cannot prove how they were
        # encoded.
        # Trust the record only when its object is actually in storage — otherwise a stale
        # record (e.g. a Swagit episode whose presigned source expired before the object was
        # ever written) would short-circuit forever and never re-materialize (issue #116).
        legacy_ok = ep.audio_spec_hash == "legacy" and not (loudness_profile or processing_profile)
        spec_ok = bool(ep.hosted_audio_url) and (ep.audio_spec_hash == spec or legacy_ok)
        present = bool(ep.audio_key) and _present(ep.audio_key, ep, spec)
        # An episode flagged with a materialization error is not "done" even if a stale object with
        # a matching spec is still in storage (e.g. an encode that uploaded bytes but failed to
        # probe a duration). Don't reuse/credit it: re-encode (subject to the backoff below) so a
        # successful pass clears the error + records the served duration. This is what surfaces the
        # ~600 errored episodes the ASR lane now skips back to the audio lane (run #25).
        errored = bool(ep.materialize_error)
        if spec_ok and present and not errored:
            _mark_audio_verified(ep, ep.audio_key, spec, storage)
            _backfill_served_duration(ep)
            if cache is not None:
                cache.complete(cache_key, _artifact(ep))
            stats.reused += 1
            continue
        if ep.hosted_audio_url and not present:
            # The record points at an object that no longer exists: drop the dead pointer so
            # the feed stops advertising missing audio, and re-materialize below (budget willing).
            ep.hosted_audio_url = None
            ep.audio_key = None
            ep.audio_spec_hash = None

        # Recently-failed episodes back off (exponential) so a permanently-broken source (e.g. a
        # Swagit meeting with no usable media — #120) stops re-trying and churning budget/time.
        repair_spec_changed = (
            needs_timeline_audio_repair(ep, REPAIR_AUDIO_REMATERIALIZE)
            and ep.materialize_error_spec_hash != spec
        )
        if _in_backoff(ep, now) and not repair_spec_changed:
            if cache is not None:
                cache.abort(cache_key)
            _log_audio_defer(
                ep,
                f"{ep.materialize_error or 'error'}-backoff",
                backoff=True,
                detail=f"attempts={ep.materialize_attempts}",
            )
            continue
        if repair_spec_changed and ep.materialize_attempts > 0:
            print(
                f"[enrich] audio repair retry bypassed stale backoff slug={city.slug} "
                f"provider={city.provider} source={src_key} uid={uid} "
                f"old_error_spec={ep.materialize_error_spec_hash or 'unknown'} "
                f"new_spec={spec} attempts={ep.materialize_attempts}",
                flush=True,
            )

        canonical_source = (
            cache.canonical_source(city.provider, src_key, uid) if cache is not None else src_key
        )
        key = f"{city.provider}/{canonical_source}/{uid}-{spec}.m4a"
        # Credit path: the object is already in storage (e.g. a prior run uploaded it but the
        # record drifted). (Re)attaching its URL is a near-free metadata op — ~10-100x cheaper than
        # an encode — so it does NOT draw from the budget. The budget meters the expensive encode
        # path only, which keeps its per-episode time estimate honest and lets a credit-heavy
        # catch-up run reconcile freely without deferring real encodes.
        if _present(key, ep, spec) and not errored:
            ep.audio_key = key
            ep.audio_spec_hash = spec
            ep.hosted_audio_url = storage.public_url(key)
            _mark_audio_verified(ep, key, spec, storage)
            _backfill_served_duration(ep)
            ep.materialize_attempts = 0
            ep.materialize_last_attempt = None
            ep.materialize_error = None
            ep.materialize_error_probed_seconds = None
            ep.materialize_error_declared_seconds = None
            if cache is not None:
                cache.complete(cache_key, _artifact(ep))
            stats.hosted += 1
            stats.credited += 1
            continue

        to_encode.append((ep, spec, key))
        if cache is not None:
            # Only the genuine leader's key gets tracked for the encode pass below to resolve
            # (complete()/abort()) — a same-call duplicate (cache is None here) never claimed
            # the shared key, so it must not touch it from _encode_one either.
            encode_cache_keys[id(ep)] = cache_key
            pending_encode_keys.add(cache_key)

    if not to_encode:
        return stats

    # Encode pass: parallel when max_workers > 1. Each worker is independent (per-episode state
    # mutations don't overlap); only stats updates require a lock.

    def _encode_one(item: tuple[Episode, str, str]) -> None:
        ep, spec, key = item
        cache_key = encode_cache_keys.get(id(ep))
        cache_completed = False

        def _abort_cache() -> None:
            if audio_artifact_cache is not None and cache_key is not None:
                audio_artifact_cache.abort(cache_key)

        # Re-check stop inside the worker: submitted-but-not-yet-started tasks yield gracefully
        # when the budget expires mid-batch.
        if stop is not None and stop():
            _abort_cache()
            _log_audio_defer(ep, "stop-signal")
            return
        label = ep.uid or ep.guid
        _progress_entry = PROGRESS.start(source=str(src_key), uid=str(label), phase="audio-encode")
        # Admission: reserve the encode's predicted peak RSS so it starts only with real budget
        # headroom — a *leading* signal. The reservation supersedes the instantaneous mem_available
        # gate for audio; that gate (resource_admission) is the fallback when no budget is set and
        # still governs ASR elsewhere. native_work_gate is the hard concurrency ceiling on top.
        reserved_bytes = 0
        if memory_reservation is not None:
            reserved_bytes = estimate_encode_rss_bytes(
                ep,
                loudness_profile=loudness_profile,
                processing_profile=processing_profile,
            )
            if not memory_reservation.reserve(reserved_bytes, label=str(label), stop=stop):
                _abort_cache()
                _log_audio_defer(ep, "memory-reservation")
                PROGRESS.finish(_progress_entry)
                return
        elif resource_admission is not None:
            if not resource_admission.wait(kind="audio", label=str(label), stop=stop):
                _abort_cache()
                _log_audio_defer(ep, "resource-admission")
                PROGRESS.finish(_progress_entry)
                return
        gate_acquired = False
        phase_managed = bool(getattr(ffmpeg, "manages_audio_phases", False))
        t0 = time.perf_counter()
        print(
            f"[enrich] audio encode start slug={city.slug} provider={city.provider} "
            f"source={src_key} uid={label} guid={ep.guid}",
            flush=True,
        )
        source_urls: list[str] = []
        phase_started = time.perf_counter()

        def _phase_log(phase: str, event: str, **fields: object) -> None:
            detail = " ".join(f"{key}={value}" for key, value in fields.items())
            suffix = f" {detail}" if detail else ""
            print(
                f"[enrich] audio encode {phase} {event} slug={city.slug} "
                f"provider={city.provider} source={src_key} uid={label}{suffix}",
                flush=True,
            )

        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "audio.m4a"
                multi_source = bool(ep.sources and len(ep.sources) > 1)
                render_timeline = ep.timeline
                render_sources: tuple[SourceMedia, ...] | list[SourceMedia] = ep.sources
                if multi_source:
                    source_url = ep.sources[0].ref
                    source_urls = [src.ref for src in ep.sources]
                else:
                    source_url = resolve_media_url(ep)
                    source_urls = [source_url]
                    if ep.sources:
                        source_urls.extend(
                            src.ref for src in ep.sources if src.ref not in source_urls
                        )
                _phase_log(
                    "resolve",
                    "done",
                    sources=len(source_urls),
                    multi_source=multi_source,
                    seconds=f"{time.perf_counter() - phase_started:.1f}",
                )
                # For single-source episodes, use a locally cached copy when available so the
                # encode pass reads from disk rather than re-streaming the rate-limited source.
                # Multi-source concat episodes: download + concat each segment into one local
                # file once (per-segment timeout, releases the rate-limit slot between segments)
                # and render that single file as a single source instead of streaming N remote
                # URLs into one filter_complex on every encode attempt — ep.timeline is left
                # untouched (clips/soundbites still need the original per-segment URLs); only
                # this render's input changes. See _concat_render_timeline for which encoder
                # path that single file actually takes.
                if source_cache is not None and ep.uid and not multi_source:
                    cache_started = time.perf_counter()
                    _phase_log("source-cache", "start", mode="single-source")
                    local = source_cache.get_or_fetch(
                        ep.uid,
                        source_url,
                        expected_duration=episode_source_duration_seconds(ep),
                    )
                    _phase_log(
                        "source-cache",
                        "done",
                        result="hit" if local is not None else "miss",
                        seconds=f"{time.perf_counter() - cache_started:.1f}",
                    )
                    if local is None and _granicus_stream_url(source_url):
                        # ffmpeg drops failed HLS segments and exits 0, so only the checked
                        # copy may be encoded.
                        raise TruncatedAudioError("player stream copy failed its check")
                    if local is not None:
                        is_whole = getattr(source_cache, "is_verified_whole", lambda _uid: False)
                        _guard_against_replaced_source(
                            ep,
                            local,
                            source_url,
                            ffmpeg_binary,
                            whole=is_whole(ep.uid),
                            stop=stop,
                        )
                    by_id = _sources_by_id(ep, str(local) if local is not None else source_url)
                elif source_cache is not None and ep.uid and multi_source:
                    cache_started = time.perf_counter()
                    _phase_log("source-cache", "start", mode="multi-source", parts=len(ep.sources))
                    combined = source_cache.get_or_fetch_concat(ep.uid, ep.sources)
                    _phase_log(
                        "source-cache",
                        "done",
                        result="hit" if combined is not None else "miss",
                        seconds=f"{time.perf_counter() - cache_started:.1f}",
                    )
                    if combined is not None:
                        render_timeline, by_id = _concat_render_timeline(ep.sources, combined)
                        render_sources = ()
                    else:
                        by_id = _sources_by_id(ep, source_url)
                else:
                    by_id = _sources_by_id(ep, source_url)
                # Fetch/cache the provider source before occupying a native CPU slot. Production
                # ``CommandFfmpeg`` manages admission separately for its measure and finalize
                # subprocesses; third-party/test runners retain the legacy whole-render gate here.
                if native_work_gate is not None and not phase_managed:
                    gate_acquired = native_work_gate.acquire(
                        kind="audio",
                        label=str(label),
                        stop=stop,
                    )
                    if not gate_acquired:
                        _log_audio_defer(ep, "native-gate")
                        return
                render_options: dict[str, str | None] = {
                    "loudness_profile": loudness_profile or None
                }
                # Keep third-party/test FfmpegRunner implementations source-compatible when the
                # new profile is disabled; production passes the new keyword explicitly.
                if processing_profile:
                    render_options["processing_profile"] = processing_profile
                render_started = time.perf_counter()
                _phase_log(
                    "render",
                    "start",
                    cached_input=any(not url.startswith("http") for url in by_id.values()),
                )
                ffmpeg.extract_audio(
                    render_timeline,
                    by_id,
                    dest,
                    episode_served_chapters(ep) or None,
                    sources=render_sources,
                    **render_options,
                )
                _phase_log("render", "done", seconds=f"{time.perf_counter() - render_started:.1f}")
                probe_started = time.perf_counter()
                _phase_log("probe", "start")
                probed: float | None = None
                try:
                    probed = _probe_served_duration_secs(dest, ffmpeg_binary)
                except Exception:  # noqa: BLE001
                    pass
                _phase_log(
                    "probe",
                    "done",
                    duration=probed if probed is not None else "unknown",
                    seconds=f"{time.perf_counter() - probe_started:.1f}",
                )
                try:
                    size = dest.stat().st_size
                except OSError:
                    size = 0
                # Don't host audio that's empty or implausibly shorter than the meeting (#39): a
                # throttled fetch yields a truncated stub that "encodes" fine (e.g. a 258-byte
                # Swagit container). Raise → #120 backoff + retry (now with the per-host cap).
                try:
                    _guard_against_truncated_audio(ep, probed, size_bytes=size)
                except TruncatedAudioError:
                    # One in-run retry through the verified download path before recording a
                    # failure (#3037): drop the cached copy and refetch with the declared
                    # length, so a short-but-200 fetch falls back to the byte-verified Worker
                    # download instead of parking the episode in backoff. Single-source only;
                    # a second guard failure propagates and is recorded with its numbers.
                    if (
                        multi_source
                        or source_cache is None
                        or not ep.uid
                        or (stop is not None and stop())
                    ):
                        raise
                    _phase_log(
                        "truncated-retry",
                        "start",
                        probed=probed if probed is not None else "unknown",
                        declared=episode_source_duration_seconds(ep),
                    )
                    # Limit: ``render_timeline`` was planned from the (possibly truncated) cached
                    # copy, so if the plan itself ends early this retry reproduces the short output
                    # and the guard below re-raises -- it can waste one render but can never
                    # publish a truncated encode. Re-planning is the timeline stage's job.
                    source_cache.release(ep.uid)
                    local = source_cache.get_or_fetch(
                        ep.uid,
                        source_url,
                        expected_duration=episode_source_duration_seconds(ep),
                    )
                    if local is None:
                        raise
                    by_id = _sources_by_id(ep, str(local))
                    ffmpeg.extract_audio(
                        render_timeline,
                        by_id,
                        dest,
                        episode_served_chapters(ep) or None,
                        sources=render_sources,
                        **render_options,
                    )
                    probed = _probe_served_duration_secs(dest, ffmpeg_binary)
                    try:
                        size = dest.stat().st_size
                    except OSError:
                        size = 0
                    _guard_against_truncated_audio(ep, probed, size_bytes=size)
                    _phase_log("truncated-retry", "done", duration=probed)
                upload_started = time.perf_counter()
                _phase_log("upload", "start", bytes=size, key=key)
                url = storage.put_file(key, dest, CONTENT_TYPE)
                _phase_log("upload", "done", seconds=f"{time.perf_counter() - upload_started:.1f}")
                ep.audio_bytes = size
            # Commit the encode result atomically: the artifact pointer AND the probed served
            # duration are written only after a successful upload. Setting audio_duration_served
            # before put_file (its prior home) left a failed upload partially mutated — the record
            # carried the new artifact's duration while still pointing at the prior artifact — which
            # H16IdentityTracker.verify then misreported as an identity mismatch (GH#353, Audio
            # #54/#56: a transient B2 ServiceUnavailable on a recipe-changed re-encode).
            ep.audio_key = key
            ep.audio_spec_hash = spec
            ep.hosted_audio_url = url
            _mark_audio_verified(ep, key, spec, storage)
            ep.audio_encode_time = now.isoformat()
            if probed is not None:
                set_served_duration_seconds(ep, probed)
            _backfill_served_duration(ep)
            ep.materialize_attempts = 0  # success clears the backoff state (#120)
            ep.materialize_last_attempt = None
            ep.materialize_error = None
            ep.materialize_error_spec_hash = None
            ep.materialize_error_probed_seconds = None
            ep.materialize_error_declared_seconds = None
            if audio_artifact_cache is not None and cache_key is not None:
                audio_artifact_cache.complete(cache_key, _artifact(ep))
                cache_completed = True
            with stats_lock:
                stats.bytes_written += size
                stats.hosted += 1
                stats.encoded += 1
            elapsed = time.perf_counter() - t0
            print(
                f"[enrich] audio encode done slug={city.slug} provider={city.provider} "
                f"source={src_key} uid={label} guid={ep.guid} "
                f"bytes={size} seconds={elapsed:.1f}",
                flush=True,
            )
        except StopRequested as exc:
            # The run's wall-clock budget expired while queued on a coordination wait (host rate
            # limit, distributed lease, source cache) — not a source/provider failure, so no
            # backoff is recorded; this episode is simply retried from the top next run.
            _log_audio_defer(ep, _stop_defer_reason(exc), detail=str(exc))
        except (
            subprocess.TimeoutExpired,
            subprocess.CalledProcessError,
            OSError,
            ProviderError,
            SecurityError,
        ) as exc:
            # SecurityError here is specifically MediaSourceTooLargeError (issue #497): the source
            # preflight rejected an honestly-oversized media URL before ffmpeg started. It must
            # land in the same backoff path as any other encode error, never a silent retry with
            # an unguarded direct stream — record_materialize_failure below + the "media-too-large"
            # `.code` is what lets citypods.audit.check_media_too_large surface it as a visible,
            # human-reviewed finding instead of generic retry noise.
            if isinstance(exc, TruncatedAudioError) and transport_telemetry is not None:
                transport_telemetry.record_truncation(source_urls)
            if isinstance(exc, RateLimitedMediaFetchError):
                with stats_lock:
                    stats.rate_limited += 1
            # Record the failed attempt so this episode backs off (exponentially) instead of being
            # re-tried every run — otherwise a permanently-broken meeting churns budget/time (#120).
            # A timeout is transient (the source may recover), so like a generic ``error`` it backs
            # off + retries rather than counting as ``dead``; it gets its own code only so a stalled
            # source is distinguishable from other failures on the record.
            record_materialize_failure(
                ep,
                "timeout" if isinstance(exc, subprocess.TimeoutExpired) else _failure_code(exc),
                now=now,
                spec_hash=spec,
                probed_seconds=getattr(exc, "probed_seconds", None),
                declared_seconds=getattr(exc, "declared_seconds", None),
                detail=_failure_detail(exc),
            )
            detail = _failure_detail(exc)
            with stats_lock:
                stats.errors.append(f"{ep.uid or ep.guid}: {detail}")
            elapsed = time.perf_counter() - t0
            print(
                f"[enrich] audio encode error slug={city.slug} provider={city.provider} "
                f"source={src_key} uid={label} guid={ep.guid} "
                f"seconds={elapsed:.1f}: {detail}",
                flush=True,
            )
        finally:
            if not cache_completed:
                _abort_cache()
            if gate_acquired and native_work_gate is not None:
                native_work_gate.release(kind="audio")
            if memory_reservation is not None and reserved_bytes:
                memory_reservation.release(reserved_bytes)
            PROGRESS.finish(_progress_entry)

    if max_workers > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            list(pool.map(_encode_one, to_encode))
    else:
        for item in to_encode:
            _encode_one(item)

    return stats
