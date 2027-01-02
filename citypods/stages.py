"""Enrichment-stage pipeline — the extensible backbone for per-episode features.

Each meeting passes through an ordered list of stages; adding a feature
(transcript, auto-summary, chapter markers, resource links) means adding a stage, not
rewiring the build. Stages mirror the provider registry: a small protocol + a default list.

Two invariants make this safe and incremental (see records.py):

  * **Ordering matters.** A stage whose output feeds the audio bytes (e.g. ``chapters``)
    must run *before* ``audio``, because the audio object is content-addressed by
    ``audio_spec_hash`` which includes chapters. A stage that only affects the feed (e.g.
    ``summary``) can run after. ``default_stages()`` encodes the order.

  * **Shared stop signal.** ASR/LLM/audio work is expensive, so each expensive stage checks the
    shared ``StageContext.stop`` predicate before starting new work — True once the run's
    wall-clock window is spent or a newer build is queued behind it. Anything not done this run is
    picked up on the next — a gradual backfill bounded by wall-clock time, not a count estimate.

A stage mutates episodes in place; downstream the split hashes pick up the change
automatically (``audio_spec_hash`` -> re-encode, ``feed_content_hash`` -> re-render).

--------------------------------------------------------------------------------------------
The ``stop`` convention (read this before adding an expensive stage)
--------------------------------------------------------------------------------------------
``ctx.stop()`` is the run's "wrap up and deploy now" signal. It is True once the wall-clock
window is spent OR a newer Build & Deploy run is queued behind this one (graceful yield, so a
push or the next cron takes over without hard-cancelling the in-flight Pages deploy). The
canonical shape for a stage that does expensive per-item work (encode, transcription,
translation, summarization, any multi-second ASR/LLM/network/CPU job) is::

    for ep in _materialize_set(episodes, city.full_artifact_episodes):
        if <already done for ep>:                 # cheap, idempotent — NOT gated by stop
            stats.reused += 1
            continue
        if ctx.stop is not None and ctx.stop():    # check immediately before the costly work
            stats.defer("wall-clock-budget")        # deferred to a later run — not an error
            continue
        <do the expensive, restartable work for ep, persisting enough to resume next run>

Rules:
  1. **Gate only expensive, deferrable work.** Check ``stop()`` right before the costly operation
     for one item. Never gate cheap/idempotent bookkeeping (reuse checks, attaching an
     already-known URL, setting a default link, the audio *credit* path) — that must always finish
     so the run leaves consistent, deployable state.
  2. **Per item, not per stage.** Call it inside the loop so a run can complete N items and defer
     the rest mid-scan. It is cheap to call (throttled + latched), so per-item is fine.
  3. **Restartable or don't gate it.** Anything skipped on ``stop()`` must be safe to retry next
     run, and any item you *did* finish must be persisted (upload the artifact, record its
     key/URL) before moving on — so yielding never loses or half-writes progress. If a unit of
     work can't be made resumable, it doesn't belong behind ``stop()``.
  4. **Deferred is not failed.** Count a stopped item as skipped/deferred; reserve ``errors`` for
     real failures (which get the #120 backoff instead).
  5. **Don't sense supersession yourself.** ``stop()`` already encapsulates the wall-clock
     deadline and the throttled "newer run queued" check; just call it.
  6. **Cheap+uniform+numerous work fills the window by count, not cost.** ``stop()`` self-limits
     work whose per-item cost is large (an encode/transcription fills the window after a sane
     number of items). A *cheap* uniform op (a page scrape) does not — thousands fit — so a single
     run drains its whole backlog. That's fine in production (it backfills over a run or two), but
     too slow for short-lived contexts like the PR preview, so expose an *optional* per-run count
     cap they can set while leaving production bounded only by ``stop()`` — see ``ChaptersStage`` /
     ``StageContext.chapters_per_source`` (wired to ``citypods build --chapters-cap``).

Ordering caveat: a long stage that runs *before* others (e.g. transcription feeding chapters)
spends the same shared window, so everything downstream of it also defers when it yields. Place
the most valuable expensive stages earliest.
"""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import json
import multiprocessing
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from math import nan
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urljoin

from citypods import asr as asr_mod
from citypods.asr import asr_initial_prompt
from citypods.asr_vocab import AsrVocabulary, prior_roster, roster_rows
from citypods.bodies import canonical_body, rank_by_body
from citypods.chapters import (
    served_chapters_basis_for_current_plan,
    served_chapters_plan_is_stale,
)
from citypods.compute import DispatchCoordinator, InferenceJob
from citypods.compute.llm_packing import ValidItems
from citypods.compute.llm_work import LLMWorkTracker
from citypods.compute.local import LocalBackend
from citypods.compute.oversize_report import record_oversize
from citypods.diarize import (
    DEFAULT_DIARIZE_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    TIMED_WORDS_VALIDATION_VERSION,
    attach_transcript_words,
    has_valid_timed_words,
)
from citypods.diarize_engine import (
    EngineKeys,
    attach_for_publish,
    build_engine_artifact,
    engine_keys,
    engine_recipe,
    engine_spec_hash,
)
from citypods.diarize_sidecar import attach_transcript
from citypods.diarize_store import EngineStore
from citypods.durations import (
    episode_duration_hours,
    episode_served_duration_seconds,
    episode_source_duration_seconds,
    set_served_duration_seconds,
)
from citypods.integrity import (
    REPAIR_AUDIO_REMATERIALIZE,
    REPAIR_TIMELINE_REPLAN,
    REPAIR_TRANSCRIPT_REGENERATE,
    ensure_timeline_audio_repair_token,
    needs_timeline_audio_repair,
    timeline_audio_integrity,
    timeline_audio_repair_token,
)
from citypods.known_text import provider_align_ineligible, provider_sections
from citypods.media import (
    AudioArtifactCache,
    HostedKeysCache,
    MaterializeStats,
    ProviderTransportTelemetry,
    RateLimitedMediaFetchError,
    SourceCache,
    _probe_served_duration_secs,
    clear_materialize_failure,
    materialize_audio,
    record_materialize_failure,
)
from citypods.models import City, Episode
from citypods.ops.workqueue import BacklogPolicy, WorkItem, sort_key_for, workitem_from_episode
from citypods.progress import PROGRESS
from citypods.records import (
    AUDIO_HANDLING_REVISION,
    AUDIO_PIPELINE_VERSION,
    SOURCE_CHANGED_ERROR,
    _capped_exponential_backoff,
    _in_backoff,
    _parse_iso_utc,
    availability_recheck_due,
    confirmed_dead_recheck_due,
    transcript_media_hash,
    transcript_timeout_backoff_until,
)
from citypods.resources import (
    MemoryReservation,
    NativeWorkGate,
    ResourceAdmission,
    format_bytes,
)
from citypods.security import MAX_REDIRECTS, validate_source_url
from citypods.speaker_store import SpeakerStore
from citypods.speakers import IDENTITY_PIPELINE_VERSION, TITLE_CUE_KINDS
from citypods.storage import StorageReadUnavailable
from citypods.timeline import Timeline, edl_duration, remap, timeline_digest
from citypods.transcript_quality import (
    TranscriptQualityRoute,
    accepted_recipe_allowed,
    quality_body_key,
    record_l1_sample,
)
from citypods.transcript_versions import ASR_PIPELINE_VERSION, PROVIDER_ALIGN_PIPELINE_VERSION


def _materialize_set(
    episodes: list[Episode],
    max_per_body: int,
    *,
    feed_visible_per_body: int | None = None,
    policy: BacklogPolicy | None = None,
    city_slug: str = "",
    work_class: str = "audio",
) -> list[Episode]:
    """The subset worth processing: the most-recent ``max_per_body`` per body. Every
    per-board feed shows at most that many of its body, and the combined feed is a subset of
    the union, so this is exactly what some feed can display — never the deep archive.

    Selection is unchanged; ``policy`` (H5) only reorders the selected set. With no policy the
    order is byte-identical to before (body-grouped, newest-first per body).

    ``work_class`` labels the transient ``WorkItem`` built for ordering only — it does not need to
    match an episode's *exact* transcript sub-lane (``transcript-asr`` vs ``transcript-align`` vs
    ``provider-transcript-align``, decided per-episode later by ``_transcript_class``), only
    whether this call is a transcript-producing stage (any value in
    ``workqueue.DURATION_AWARE_WORK_CLASSES``) so the ``long_first`` comparator can tell it apart
    from a non-transcript stage's call. Defaults to ``"audio"``: every caller except
    ``TranscriptStage`` processes audio-adjacent work that duration-based external-GPU
    prioritization should never reorder."""
    out: list[Episode] = []
    ranked: list[tuple[Episode, str]] = []
    visible = max_per_body if feed_visible_per_body is None else feed_visible_per_body
    for eps in rank_by_body(episodes, body_of=lambda e: e.body, published_of=lambda e: e.published):
        selected = eps[:max_per_body]
        out.extend(selected)
        ranked.extend(
            (ep, "feed_visible" if index < visible else "recent_archive")
            for index, ep in enumerate(selected)
        )
    if policy is not None and policy.keys:
        key = sort_key_for(policy)
        buckets = {id(ep): bucket for ep, bucket in ranked}
        out.sort(
            key=lambda ep: key(
                workitem_from_episode(
                    ep,
                    city_slug=city_slug,
                    work_class=work_class,
                    priority_bucket=buckets[id(ep)],
                )
            )
        )
    return out


def _playable(episodes: list[Episode]) -> list[Episode]:
    """Drop episodes whose durable media-availability verdict is withheld (H16 PR3).

    Applied only by ``AudioStage`` — the stage that would otherwise encode/host a bad or empty
    recording. ``TimelineStage`` (which runs the silence-detection / availability pass) deliberately
    does NOT use this, so a withheld episode is still re-examined every run and can recover. A
    confirmed-unavailable episode is simply skipped here, keeping its prior record block untouched.
    """
    return [
        ep for ep in episodes if not (ep.media_availability and ep.media_availability.is_withheld())
    ]


def _timeline_ready(episodes: list[Episode]) -> list[Episode]:
    """Drop episodes whose required timeline planning explicitly deferred in this run."""
    return [ep for ep in episodes if not getattr(ep, "timeline_defer_reason", "")]


_TIMELINE_BACKOFF_ERRORS = frozenset(
    {
        "timeline-cache",
        "timeline-decode",
        "timeline-degenerate",
        "timeline-partial-source",
        "rate_limited",
        "timeline-plan-error",
        # A multi-part Swagit meeting the planner has not (or could not) plan: AudioStage records
        # ``deferred``, the concat planner ``concat-*``. Only the planner can clear either.
        "deferred",
        "concat-fetch",
    }
)
_CONCAT_PART_ERROR_PREFIXES = ("concat-probe:", "concat-cache:", "concat-decode:")


def _is_unplanned_multi_part(ep: Episode) -> bool:
    """True for a multi-part meeting that failed while its timeline still has at most one source."""
    code = ep.materialize_error
    multi_part = code in {"deferred", "concat-fetch"} or bool(
        code and code.startswith(_CONCAT_PART_ERROR_PREFIXES)
    )
    return multi_part and len(ep.sources) <= 1


# A render of a planned multi-part meeting that fails this way may be one bad part, which only the
# concat planner can find and leave out.
_CONCAT_RENDER_ERRORS = frozenset({"corrupt-segment", "ffmpeg-error", "error"})


def _needs_part_replan(ep: Episode) -> bool:
    """True when the concat planner has to look at a multi-part meeting's parts again."""
    if _is_unplanned_multi_part(ep):
        return True
    return len(ep.sources) > 1 and ep.materialize_error in _CONCAT_RENDER_ERRORS


def _is_timeline_failure(code: str | None) -> bool:
    """True when a stored materialization failure can only clear by planning the episode again."""
    return bool(code) and (
        code in _TIMELINE_BACKOFF_ERRORS or code.startswith(_CONCAT_PART_ERROR_PREFIXES)
    )


@dataclass(frozen=True)
class _CachedAsrArtifacts:
    artifacts: object
    aligned: bool


class AsrArtifactCache:
    """Thread-safe run-local reuse for identical stable-uid + ASR-recipe work.

    The durable transcript layout remains source-scoped, but one real-world meeting may appear in
    multiple source views. The planner co-locates those aliases on one shard; this cache lets the
    first completed inference supply bytes to every source-local object without re-running ASR.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._values: dict[tuple[str, str], _CachedAsrArtifacts] = {}
        self._inflight: set[tuple[str, str]] = set()

    def get(self, key: tuple[str, str]) -> _CachedAsrArtifacts | None:
        with self._condition:
            return self._values.get(key)

    def claim(self, key: tuple[str, str]) -> tuple[bool, _CachedAsrArtifacts | None]:
        """Wait for an in-flight leader, or reserve ``key`` for the caller.

        Returns ``(True, None)`` to the leader that must run inference, or
        ``(False, artifacts)`` to a follower after the leader completes.
        """
        with self._condition:
            while key in self._inflight:
                self._condition.wait()
            value = self._values.get(key)
            if value is not None:
                return False, value
            self._inflight.add(key)
            return True, None

    def complete(self, key: tuple[str, str], artifacts: object, *, aligned: bool) -> None:
        with self._condition:
            self._values[key] = _CachedAsrArtifacts(artifacts=artifacts, aligned=aligned)
            self._inflight.discard(key)
            self._condition.notify_all()

    def abort(self, key: tuple[str, str]) -> None:
        """Release a failed/deferred reservation so one follower may retry."""
        with self._condition:
            self._inflight.discard(key)
            self._condition.notify_all()


@dataclass
class StageContext:
    """Shared resources passed to every stage for one build.

    ``stop`` is a shared predicate (or None) that goes True once the run's wall-clock window is
    spent or a newer Build & Deploy run is queued behind this one; expensive stages check it
    before starting new work so the run wraps up and deploys instead of running indefinitely. See
    the module docstring's "stop convention" for exactly when (and when not) to gate work on it.

    ``chapters_per_source`` is an *optional* per-run count cap on chapter scraping for one source.
    Default is effectively unbounded: production lets chapters backfill fully, bounded only by the
    wall-clock ``stop``. It exists because chapter fetches are cheap+uniform+numerous (~0.3s, no
    encode), so the wall-clock alone lets *thousands* run — fine when draining a real backlog over
    runs, but too slow for the PR preview (no cached chapters → every episode un-scraped), which
    sets a small cap via ``citypods build --chapters-cap N`` to stay a fast sanity-check."""

    storage: object | None
    ffmpeg: object
    max_kbps: int
    dry_run: bool
    reference_chapter_overlays_enabled: bool = False
    # review/62: whether the chapter-titles lane may queue title jobs (site_config
    # `provider_chapter_titles_enabled`, default false). Serving is gated separately, by
    # `reference_chapter_overlays_enabled`.
    provider_chapter_titles_enabled: bool = False
    # review/62 §14.21: pack several meetings' new title jobs into one request (site_config
    # `provider_chapter_titles_bundle_meetings`, default false).
    chapter_titles_bundle_meetings: bool = False
    # review/62 §14.30: the transcript-window tier for chapters the agenda chain left as provider
    # fallbacks or position-only titles (site_config
    # `provider_chapter_titles_transcript_fallback_enabled`, default false). Off: no transcript is
    # read, nothing reopens, and any pending transcript job is retired so the episode settles.
    chapter_titles_transcript_fallback: bool = False
    # review/76 §6: the private (never publicly served) store for diarization engine artifacts and
    # sidecars, or None when it is not configured (CI, forks): then every diarization is computed
    # in-run exactly as before.
    private_storage: object | None = None
    # review/62 §13.5 (GH#2859): make a chaptered MP3 for each episode whose LLM chapter titles
    # are finished (site_config `embedded_chapter_overlays_enabled`, default false). Serving it
    # also needs `reference_chapter_overlays_enabled`.
    embedded_chapter_overlays_enabled: bool = False
    # Pre-validation switch: encode chaptered MP3s with FLAME (ffmpeg `-flame 1`). Requires the
    # FLAME-built ffmpeg bundle; default false keeps stock LAME and production keys unchanged.
    embedded_chapters_flame_enabled: bool = False
    # Chaptered-MP3 bitrate (site_config `embedded_chapters_mp3_kbps`, default 96). Separate from
    # `max_kbps` (`audio_max_kbps`) so the M4A recipe and audio_spec_hash do not change.
    embedded_chapters_mp3_kbps: int = 96
    # Uploads (transcodes and tag rewrites) per run, shared by every AudioStage call of the run
    # (the global queue calls it once per episode); None = bounded only by ``stop``.
    embedded_chapters_per_run: int | None = None
    embedded_chapters_uploads: int = 0
    embedded_chapters_lock: threading.Lock = field(default_factory=threading.Lock)
    # GPU/ASR execution backend (H13). The pluggable seam ``TranscriptStage`` routes inference
    # through — ``local`` (in-process faster-whisper/WhisperX) by default; H14 swaps in the
    # Modal/Beam dispatch adapters here with no stage change. None ⇒ build an in-process
    # ``LocalBackend`` on the stage's ``asr_mod`` (keeps the default path behavior-preserving).
    llm_work: LLMWorkTracker = field(default_factory=LLMWorkTracker)
    compute_backend: object | None = None
    # Persisted state root; fresh ASR reads earlier meetings' minutes rosters from it. None (tests,
    # ad-hoc callers) falls back to the episodes passed to the stage.
    state_dir: Path | None = None
    # Optional R5 structured tag backend.  It is deliberately separate from the ASR backend so a
    # catalog build can run deterministic tags without installing or configuring the LLM extra.
    tag_backend: object | None = None
    # R6 uses a separate backend/policy so council routes can be restricted to the two configured
    # free Gemini pools without changing the established R5 tag route.
    moment_backend: object | None = None
    # review/53: the judge lane's dispatch backend and the site config `judging` block.
    judge_backend: object | None = None
    judging_config: dict = field(default_factory=dict)
    # Finalized weekly-audit answers as ledger rows by subject id (review/53 PR6).
    judge_audit_rows: dict = field(default_factory=dict)
    # Packets left this run per judge purpose, shared by every pass in the run (the judge lane runs
    # one pass across all sources); filled from the lanes' max_dispatches_per_run on first use.
    judge_run_caps: dict = field(default_factory=dict)
    judge_run_caps_lock: threading.Lock = field(default_factory=threading.Lock)
    # review/61: the site `slides` block (city overrides come from ``city.extra["slides"]``) and
    # the per-run episode/streamed-byte caps shared by every slides worker thread.
    slides_config: dict = field(default_factory=dict)
    # review/64: the default-off ``resource_links`` site block and an optional injected fetcher.
    resource_links_config: dict = field(default_factory=dict)
    resource_fetcher: Any = None
    slides_budget: object | None = None
    moment_evaluation_config: dict = field(default_factory=dict)
    moment_max_dispatches: int | None = None
    moment_dispatches: int = 0
    moment_dispatch_lock: threading.Lock = field(default_factory=threading.Lock)
    # A source preflight can be shared by many quote candidates from one meeting.  Keep the
    # result run-local: signed URLs and availability can legitimately change between runs.
    moment_video_gate_cache: dict[str, bool] = field(default_factory=dict)
    moment_video_gate_lock: threading.Lock = field(default_factory=threading.Lock)
    # R7 keeps private registry/evaluation state separate from the public episode record.  The
    # registry may contain voice embeddings and is never copied into ``docs/`` artifacts.
    speaker_store: SpeakerStore | None = None
    diarize_runtime_log_path: Path | None = None
    speaker_config: dict = field(default_factory=dict)
    taxonomy_path: Path = Path("config/taxonomy.yml")
    # Run-scoped cache for TagsStage's taxonomy + calibration state (populated lazily on its first
    # call). The global queue invokes TagsStage.process() once PER EPISODE, and both are read-only,
    # unchanged local-disk loads for the whole run -- yaml.safe_load on a real ~17KB taxonomy.yml
    # measured ~28ms/call; re-paid across a 13k-episode backlog that's ~6 minutes of pure YAML
    # parsing alone (before evaluation-state JSON parsing, Taxonomy construction, or the admission
    # policy hash), consuming the tag lane's entire wall-clock budget before most episodes ever
    # reached dispatch -- exactly what a real scheduled run showed (2 live LLM calls total). Same
    # object for the whole run since `ctx` itself is constructed once per build.
    tag_taxonomy_cache: dict[str, Any] = field(default_factory=dict)
    # Guards check-then-populate access to `tag_taxonomy_cache` across the global queue's worker
    # thread pool -- see the lock's use in `TagsStage.process()` for why an unguarded cache would
    # let one thread observe another's partially-written cache bundle.
    tag_taxonomy_cache_lock: threading.Lock = field(default_factory=threading.Lock)
    stop: Callable[[], bool] | None = None
    # Called between units of a long stage pass so the run can persist and push what is done so
    # far (the lane's mid-run checkpoint); a no-op until the interval is due. Main thread only.
    progress: Callable[[], None] | None = None
    chapters_per_source: int = 10_000  # ~unbounded; build() lowers it only for the PR preview
    # Swagit transcript endpoint probes are bounded separately because the archive can contain
    # tens of thousands of old episodes, most of which have no transcript.
    provider_transcript_probes_per_source: int = 500
    provider_transcript_probe_remaining: dict[str, int] = field(default_factory=dict)
    provider_transcript_probe_lock: threading.Lock = field(default_factory=threading.Lock)
    # EBU R128 loudness normalization (#151). Empty string = disabled.
    # e.g. "ebuR128:-16LUFS" normalises to -16 LUFS (Apple Podcasts / Spotify speech standard).
    loudness_profile: str = ""
    # Named pre-mastering recipe included in audio_spec_hash. ``podcast-speech-v2`` performs
    # bounded-memory high-pass → dynamic leveling → compression before final linear loudnorm.
    audio_processing_profile: str = ""
    # Silence-trim planner config (#111). Config flows through ctx so SilencePlanner needs no
    # constructor args and enrich_stages() needs no site_config parameter.
    trim_silence: bool = False
    silence_noise_db: float = -40.0
    silence_lead_trail_min_s: float = 1.0
    silence_mid_min_s: float = 10.0
    # Sanity floor on the planner's *result* (audio workflow review, 2026-06): a garbage/short
    # ``source_duration`` (e.g. a throttled fetch silencedetect read as near-silent) must not
    # produce a near-empty served timeline that then gets encoded and hosted. Reject when the kept
    # served duration is below both the absolute floor and the source-duration fraction.
    silence_min_served_seconds: float = 5.0
    silence_min_served_fraction: float = 0.02
    # Parallel episode processing within one source. Workers are I/O-bound (rate-limited HLS
    # streaming), so this can safely exceed CPU count. Set via site_config max_encodes_per_source.
    max_encodes_per_source: int = 1
    # Number of additional audio items kept submitted beyond the active worker set. This is a
    # rolling queue window, not a source-media prefetch count; each audio item releases its raw
    # source cache before the next item is admitted.
    audio_queue_lookahead: int = 4
    # Backlog prioritization policy (H5). None (default) ⇒ behavior-preserving order. When set,
    # ``_materialize_set`` reorders the per-source set by the configured comparator keys.
    backlog_policy: BacklogPolicy | None = None
    # H15 transcript-routing decisions keyed by ``(source_key, body_key)``. Empty keeps the
    # legacy production behavior: align when source text exists, otherwise transcribe.
    transcript_quality_routes: dict[tuple[str, str], TranscriptQualityRoute] = field(
        default_factory=dict
    )
    # Per-run download cache shared across TimelineStage (SilencePlanner) and AudioStage so each
    # source is streamed at most once per episode, even when both stages need it.
    source_cache: SourceCache | None = None
    # Per-run cache of each source's hosted-object listing (issue #344). The global queue (H5 PR3)
    # calls AudioStage once per episode rather than once per source, so without this cache
    # materialize_audio() would re-list the same source's storage prefix once per episode instead
    # of once per source/pass.
    hosted_keys_cache: HostedKeysCache | None = None
    # Run-local audio coalescing for stable meetings exposed through distinct source views.
    audio_artifact_cache: AudioArtifactCache = field(default_factory=AudioArtifactCache)
    # Admission guard for expensive native work. It waits for memory/CPU headroom before
    # starting another ffmpeg encode or ASR inference, preventing runner-level kills.
    resource_admission: ResourceAdmission | None = None
    # Resource-class gate for native work. Audio encodes may overlap audio, but ASR is exclusive
    # and must not overlap ffmpeg encodes on the small GitHub-hosted runner.
    native_work_gate: NativeWorkGate | None = None
    # Predicted-memory admission for audio encodes: reserves each encode's estimated peak RSS so a
    # new encode begins only with real budget headroom (supersedes the instantaneous mem_available
    # gate for audio). See ``citypods/resources.py:MemoryReservation``.
    memory_reservation: MemoryReservation | None = None
    # Per-tenant Granicus transport telemetry (direct vs Worker-fallback vs truncation) for the H16
    # acceptance report. Observational only — it never defers or gates media work.
    transport_telemetry: ProviderTransportTelemetry | None = None
    # Global semaphore that caps concurrent ASR inference calls across ALL sources in the run.
    # ASR is CPU-bound and uses all cpu_threads — running N sources' alignment/transcription
    # simultaneously divides effective CPU by N, making each job N× slower.  With max_workers=20
    # sources and one 4-hour meeting per source, 20 simultaneous calls would each take 20× longer,
    # blowing the 6-hour job ceiling.  Serialising to 1 (default) keeps total time predictable.
    # Set via site_config asr_workers (same field that drives cpu_threads per inference call).
    asr_semaphore: threading.Semaphore | None = None
    # Identical stable-uid + recipe work can occur in multiple configured source views. The
    # canonical planner co-locates those aliases; this cache fans one inference result out to each
    # source-scoped transcript object. Run-local only: no durable identity or backfill change.
    asr_artifact_cache: AsrArtifactCache = field(default_factory=AsrArtifactCache)
    # ASR inference is native C++ work and can occasionally stop making visible progress. Bound
    # one item by wall-clock so the run can persist completed work instead of waiting for Actions
    # to SIGTERM the whole process. The timeout is (base + per-audio-hour) * safety margin;
    # <=0 base/per-hour disables it.
    asr_timeout_base_seconds: float = 15 * 60
    asr_timeout_per_hour_seconds: float = 30 * 60
    # Headroom over the assumed real-time ratio baked into the two fields above. Run #32 (review/12
    # §H6b) showed a real episode finishing at ratio=0.503 against a budget assuming ratio=0.5 —
    # only ~3% of margin — so a slightly-slower-than-average transcription gets killed mid-flight
    # even though it was never actually hung. 1.2 gives genuinely-progressing inference ~20% more
    # runway before the per-item timeout (not the hard backstop) fires.
    asr_timeout_safety_margin: float = 1.2
    # Monotonic deadline after which no new ASR item should start (285m in production). Active
    # inference is allowed to continue past this cutoff so completed work is not thrown away.
    asr_start_deadline: float | None = None
    # Monotonic hard backstop for one ASR item (350m in production). A recording that ran past this
    # can be abandoned; the next scheduled ASR run will resume from persisted state.
    asr_deadline: float | None = None
    asr_timeout_budget_reserve_seconds: float = 0
    # Rolling state-backed runtime log used to estimate whether a recording can fit before the start
    # cutoff. Stores the previous 100 successful ASR runtime/recording-duration ratios, seeded
    # with a conservative estimate until real samples replace it.
    asr_runtime_log_path: Path | None = None
    # R7 learns its own local pyannote runtime ratio.  It deliberately never borrows ASR
    # coefficients: the first pilot run records a sample, then later runs defer work that cannot
    # fit before the diarization lane cutoff.
    diarize_start_deadline: float | None = None
    diarize_start_reserve_seconds: float = 15 * 60
    # Second tier below the start cutoff, mirroring asr_backstop_minutes: the start cutoff bounds
    # what may *begin*, this bounds how long an already-running item may keep the job alive
    # (review/31 §A.4). None disables it.
    diarize_backstop_deadline: float | None = None
    # Predicted-peak-RSS admission for concurrent diarize workers, so several long meetings
    # running at once cannot OOM the runner. None disables it (single-worker runs don't need it).
    diarize_memory_reservation: MemoryReservation | None = None
    # H15 Layer 1: state dir for the capped raw-evidence log. Every successful align()/
    # transcribe() call appends a near-zero-cost coverage + word-logprob sample here (see
    # record_l1_sample). None (e.g. dry-run/tests) skips L1 recording.
    transcript_quality_state_dir: Path | None = None
    transcript_quality_raw_log_cap: int = 200
    # Local/in-process faster-whisper memory-safety ceiling. External dispatch backends are not
    # subject to it. A non-positive value disables the guard; unknown durations remain eligible.
    asr_local_max_duration_hours: float = 0
    # Set after an ASR timeout so other source workers skip starting more ASR in this run. The
    # timed-out daemon thread may still be burning CPU until process exit, so don't pile on.
    asr_abort_event: threading.Event | None = None
    # Set whenever an ASR inference thread is abandoned because stop()/timeout fired. The build
    # epilogue uses this after state persistence to avoid Python interpreter teardown while native
    # CTranslate2/BLAS work is still alive, which has been observed to segfault in Actions.
    asr_abandoned_event: threading.Event | None = None
    # Called only for a human/code-change supersession after the post-deploy enrich phase has
    # already abandoned in-flight ASR work. This is deliberately not used for scheduled-run
    # supersession or wall-clock budget stops: those should finish/persist as much completed work
    # as possible.
    fast_yield_exit: Callable[[], None] | None = None
    # Work-class lane for the sharded H6b workflows. None ⇒ the combined behavior (audio pass +
    # auto align/transcribe per episode). ``"audio"`` runs only the audio pass; ``"transcribe"``
    # runs the transcript pass forcing fresh faster-whisper transcription (never loads WhisperX);
    # ``"align"`` runs the transcript pass align-only (WhisperX, episodes with a source transcript)
    # so the two ASR models never co-load in one runner. The pass selection lives in run.py; this
    # field tells TranscriptStage which ASR model path to take.
    lane: str | None = None
    # Run-scoped signal that the LLM tag backend has no dispatch capacity left this run (its
    # daily/per-minute provider quota is spent -- the first dispatch that comes back deferred sets
    # it). ``TagsStage`` reads it to stop RE-FETCHING agenda/transcript text for the large backlog
    # of episodes whose rules tags are already computed and cached and that only await a (now
    # unavailable) LLM tag: those defer in memory, untouched, and are retried on a later run once
    # quota frees. New/changed episodes still fetch, since they need the text for their rules tags.
    # One Event per build, shared across the global queue's per-episode ``process()`` calls; a
    # monotonic ``set()`` that is safe to race under the worker threads.
    tag_llm_dispatch_exhausted: threading.Event = field(default_factory=threading.Event)
    # Per-run cap on newly queued dispatches to avoid flooding worker queues on broad backfills.
    tag_max_dispatches: int | None = None
    tag_dispatches_count: int = 0
    tag_dispatches_reserved: int = 0
    tag_dispatches_lock: threading.Lock = field(default_factory=threading.Lock)
    # Per-run producer cap for chapter agenda candidate extraction to bound runner submissions
    # to what the Worker's daily write budget funds (site_config.yml llm_lanes: chapter-agenda).
    chapter_agenda_dispatch_exhausted: threading.Event = field(default_factory=threading.Event)
    chapter_agenda_max_dispatches: int | None = None
    chapter_agenda_dispatches_count: int = 0
    chapter_agenda_dispatches_reserved: int = 0
    chapter_agenda_dispatches_lock: threading.Lock = field(default_factory=threading.Lock)
    # Per-run producer cap for chapter boundary locator jobs (llm_lanes: chapter-locator).
    chapter_locator_dispatch_exhausted: threading.Event = field(default_factory=threading.Event)
    chapter_locator_max_dispatches: int | None = None
    chapter_locator_dispatches_count: int = 0
    chapter_locator_dispatches_reserved: int = 0
    chapter_locator_dispatches_lock: threading.Lock = field(default_factory=threading.Lock)
    # Per-run producer cap for provider chapter title jobs (llm_lanes: chapter-titles).
    chapter_titles_dispatch_exhausted: threading.Event = field(default_factory=threading.Event)
    chapter_titles_max_dispatches: int | None = None
    chapter_titles_dispatches_count: int = 0
    chapter_titles_dispatches_reserved: int = 0
    chapter_titles_dispatches_lock: threading.Lock = field(default_factory=threading.Lock)
    # UTC wall-clock deadline handed to the LLM tag scheduler as its dispatch ``deadline_at``.
    # Topic tags use asynchronous dispatch without an artificial deadline (None), avoiding
    # runner-side sleep pacing and preventing queued worker tasks from timing out.
    tag_llm_deadline: datetime | None = None

    def reserve_tag_dispatch(self) -> bool:
        """Atomically reserve one per-run tag dispatch slot before submitting work."""
        with self.tag_dispatches_lock:
            if self.tag_llm_dispatch_exhausted.is_set():
                return False
            if (
                self.tag_max_dispatches is not None
                and self.tag_dispatches_count + self.tag_dispatches_reserved
                >= self.tag_max_dispatches
            ):
                # In-flight reservations can fail or resolve from cache. Only committed
                # dispatches may latch exhaustion for the rest of the run.
                if self.tag_dispatches_count >= self.tag_max_dispatches:
                    self.tag_llm_dispatch_exhausted.set()
                return False
            self.tag_dispatches_reserved += 1
            return True

    def settle_tag_dispatch(self, dispatched: bool) -> None:
        """Release a reservation and count it only when a deferred job was actually queued."""
        with self.tag_dispatches_lock:
            self.tag_dispatches_reserved = max(0, self.tag_dispatches_reserved - 1)
            if not dispatched:
                return
            self.tag_dispatches_count += 1
            if (
                self.tag_max_dispatches is not None
                and self.tag_dispatches_count >= self.tag_max_dispatches
            ):
                self.tag_llm_dispatch_exhausted.set()

    def reserve_chapter_agenda_dispatch(self) -> bool:
        """Atomically reserve one per-run chapter-agenda dispatch slot before submitting work."""
        with self.chapter_agenda_dispatches_lock:
            if self.chapter_agenda_dispatch_exhausted.is_set():
                return False
            if (
                self.chapter_agenda_max_dispatches is not None
                and self.chapter_agenda_dispatches_count + self.chapter_agenda_dispatches_reserved
                >= self.chapter_agenda_max_dispatches
            ):
                # In-flight reservations can fail or resolve from cache. Only committed
                # dispatches may latch exhaustion for the rest of the run.
                if self.chapter_agenda_dispatches_count >= self.chapter_agenda_max_dispatches:
                    self.chapter_agenda_dispatch_exhausted.set()
                return False
            self.chapter_agenda_dispatches_reserved += 1
            return True

    def settle_chapter_agenda_dispatch(self, dispatched: bool) -> None:
        """Release an agenda reservation and count it only when work was queued."""
        with self.chapter_agenda_dispatches_lock:
            self.chapter_agenda_dispatches_reserved = max(
                0, self.chapter_agenda_dispatches_reserved - 1
            )
            if not dispatched:
                return
            self.chapter_agenda_dispatches_count += 1
            if (
                self.chapter_agenda_max_dispatches is not None
                and self.chapter_agenda_dispatches_count >= self.chapter_agenda_max_dispatches
            ):
                self.chapter_agenda_dispatch_exhausted.set()

    def reserve_embedded_chapters_upload(self) -> bool:
        """Atomically take one of the run's chaptered-MP3 uploads (review/62 §13.5)."""
        with self.embedded_chapters_lock:
            cap = self.embedded_chapters_per_run
            if cap is not None and self.embedded_chapters_uploads >= cap:
                return False
            self.embedded_chapters_uploads += 1
            return True

    def release_embedded_chapters_upload(self) -> None:
        """Return a reserved chaptered-MP3 upload slot when no upload was needed."""
        with self.embedded_chapters_lock:
            if self.embedded_chapters_uploads > 0:
                self.embedded_chapters_uploads -= 1

    def chapter_titles_dispatch_capped(self) -> bool:
        """Return whether the per-run chapter-titles cap can admit no more new dispatches."""
        with self.chapter_titles_dispatches_lock:
            if self.chapter_titles_dispatch_exhausted.is_set():
                return True
            if (
                self.chapter_titles_max_dispatches is not None
                and self.chapter_titles_dispatches_count + self.chapter_titles_dispatches_reserved
                >= self.chapter_titles_max_dispatches
            ):
                if self.chapter_titles_dispatches_count >= self.chapter_titles_max_dispatches:
                    self.chapter_titles_dispatch_exhausted.set()
                return True
            return False

    def reserve_chapter_titles_dispatch(self) -> bool:
        """Atomically reserve one per-run chapter-titles dispatch slot before submitting work."""
        with self.chapter_titles_dispatches_lock:
            if self.chapter_titles_dispatch_exhausted.is_set():
                return False
            if (
                self.chapter_titles_max_dispatches is not None
                and self.chapter_titles_dispatches_count + self.chapter_titles_dispatches_reserved
                >= self.chapter_titles_max_dispatches
            ):
                # Only committed dispatches may latch exhaustion for the rest of the run.
                if self.chapter_titles_dispatches_count >= self.chapter_titles_max_dispatches:
                    self.chapter_titles_dispatch_exhausted.set()
                return False
            self.chapter_titles_dispatches_reserved += 1
            return True

    def settle_chapter_titles_dispatch(self, dispatched: bool) -> None:
        """Release a title reservation and count it only when work was queued."""
        with self.chapter_titles_dispatches_lock:
            self.chapter_titles_dispatches_reserved = max(
                0, self.chapter_titles_dispatches_reserved - 1
            )
            if not dispatched:
                return
            self.chapter_titles_dispatches_count += 1
            if (
                self.chapter_titles_max_dispatches is not None
                and self.chapter_titles_dispatches_count >= self.chapter_titles_max_dispatches
            ):
                self.chapter_titles_dispatch_exhausted.set()

    def reserve_chapter_locator_dispatch(self) -> bool:
        """Atomically reserve one per-run locator dispatch slot before submitting work."""
        with self.chapter_locator_dispatches_lock:
            if self.chapter_locator_dispatch_exhausted.is_set():
                return False
            if (
                self.chapter_locator_max_dispatches is not None
                and self.chapter_locator_dispatches_count + self.chapter_locator_dispatches_reserved
                >= self.chapter_locator_max_dispatches
            ):
                # In-flight reservations can fail or resolve from cache. Only committed
                # dispatches may latch exhaustion for the rest of the run.
                if self.chapter_locator_dispatches_count >= self.chapter_locator_max_dispatches:
                    self.chapter_locator_dispatch_exhausted.set()
                return False
            self.chapter_locator_dispatches_reserved += 1
            return True

    def settle_chapter_locator_dispatch(self, dispatched: bool) -> None:
        """Release a locator reservation and count it only when work was queued."""
        with self.chapter_locator_dispatches_lock:
            self.chapter_locator_dispatches_reserved = max(
                0, self.chapter_locator_dispatches_reserved - 1
            )
            if not dispatched:
                return
            self.chapter_locator_dispatches_count += 1
            if (
                self.chapter_locator_max_dispatches is not None
                and self.chapter_locator_dispatches_count >= self.chapter_locator_max_dispatches
            ):
                self.chapter_locator_dispatch_exhausted.set()


@dataclass
class StageStats:
    name: str
    ran: int = 0  # newly produced this run
    reused: int = 0  # already up to date
    skipped: int = 0  # deferred to a later run (budget) — i.e. the remaining backlog for this stage
    errors: list[str] = field(default_factory=list)
    # Cost accounting (for the resource projection / run history). Additive; default 0.
    seconds: float = 0.0  # wall time spent in this stage this run (set by run_stages)
    bytes_written: int = 0  # object bytes uploaded by this stage this run
    # Audio-only breakdown of ``ran``: expensive encodes vs near-free storage re-credits. Lets the
    # build log show how much of ``ran`` actually consumed encode time (the rest is metadata-only).
    encoded: int = 0
    credited: int = 0
    # Transcript-only breakdown of ``ran``: forced-alignment (Path A) vs fresh transcription
    # (Path B). Shown in the status dashboard as ``Naln·Nasr`` alongside the stage row.
    aligned: int = 0  # Path A: WhisperX known-text alignment from source text
    transcribed: int = 0  # Path B: fresh faster-whisper transcription
    dispatched: int = 0  # H14a: handed to an external GPU backend (off-runner); pending next render
    asr_migration_copied: int = 0
    asr_migration_already_present: int = 0
    asr_migration_missing: int = 0
    asr_migration_regenerated: int = 0
    rate_limited: int = 0  # audio encodes that hit HTTP 403 / provider throttle (GH#300)
    defer_reasons: dict[str, int] = field(default_factory=dict)
    defer_samples: list[str] = field(default_factory=list)
    quality_counts: dict[str, int] = field(default_factory=dict)

    def defer(self, reason: str, count: int = 1, *, sample: str | None = None) -> None:
        """Record restartable work left for a later run, grouped by a stable reason token."""
        self.skipped += count
        self.defer_reasons[reason] = self.defer_reasons.get(reason, 0) + count
        if sample and len(self.defer_samples) < 5:
            self.defer_samples.append(sample)

    def quality(self, outcome: str, count: int = 1) -> None:
        self.quality_counts[outcome] = self.quality_counts.get(outcome, 0) + count

    def note(self) -> str:
        if not (self.ran or self.reused or self.skipped or self.errors):
            return ""
        parts = [f"{self.name} {self.ran}+{self.reused}"]
        if self.skipped:
            parts.append(f"{self.skipped} queued")
        if self.errors:
            parts.append(f"{len(self.errors)} errors")
        return " ".join(parts) if len(parts) == 1 else parts[0] + " (" + ", ".join(parts[1:]) + ")"


@runtime_checkable
class EnrichmentStage(Protocol):
    name: str
    version: str

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        """Enrich the ``_materialize_set`` of ``episodes`` in place, within budget."""
        ...


_STAGE_EMPTY_OK = frozenset(
    {
        "chapters",
        "timeline",
        "remap",
        "links",
        "agenda_text",
        "minutes_text",
        "tags",
        "chapter_agenda",
        "chapter_locator",
        "generated_chapters",
        "moments",
        "moment-admission",
        "video-clips",
        "slides",
        "resources",
    }
)


def stage_output_pointer(name: str, ep: Episode) -> str | None:
    """Return the durable output identity used to self-heal cached completion markers."""
    if name == "audio":
        return ep.audio_key or ep.hosted_audio_url
    if name == "transcript":
        return ep.transcript_key or ep.transcript_hosted_url
    if name == "diarize":
        return ep.speakers_key or ep.speakers_url or ep.speakers_error
    if name == "native_diarize":
        return ep.speakers_key or ep.speakers_url
    if name == "moments":
        return ep.moments_llm_recipe_hash or (ep.moment_pullquote_candidates and "moments")
    if name == "moment-admission":
        return hashlib.sha256(
            json.dumps(ep.moment_pullquote_candidates, sort_keys=True, default=str).encode()
        ).hexdigest()
    if name == "video-clips":
        return (ep.moment_video_clip or {}).get("key") or (ep.moment_video_clip or {}).get("status")
    if name == "slides":
        return (ep.slides or {}).get("status")
    if name == "resources":
        return ep.resources_recipe_hash
    if name == "chapter_agenda":
        artifact = ep.generated_agenda_candidates or {}
        return artifact.get("artifact_key") or artifact.get("recipe") or artifact.get("status")
    if name in {"chapter_locator", "generated_chapters"}:
        artifact = ep.generated_agenda_candidates or {}
        return artifact.get("boundary_artifact_key") or ep.generated_chapters_spec_hash
    if name == "tags":
        return ep.tags_llm_recipe_hash or ("rule-only" if ep.tags else None)
    return None


_TIMELINE_REPAIR_STAGE_ACTIONS: dict[str, tuple[str, ...]] = {
    "timeline": (REPAIR_TIMELINE_REPLAN,),
    "audio": (REPAIR_TIMELINE_REPLAN, REPAIR_AUDIO_REMATERIALIZE),
}


def _timeline_repair_cohort(stage_name: str, ep: Episode) -> str:
    """The repair cohort marking ``ep`` for ``stage_name``, or ``""`` when it is not flagged."""
    actions = _TIMELINE_REPAIR_STAGE_ACTIONS.get(stage_name)
    if not actions or not any(needs_timeline_audio_repair(ep, action) for action in actions):
        return ""
    block = timeline_audio_integrity(ep)
    return str(block.get("repair_cohort") or "unspecified")


def stage_input_fingerprint(
    stage: EnrichmentStage | str,
    ep: Episode,
    city: City,
    *,
    speaker_config: Mapping[str, Any] | None = None,
) -> str:
    """Hash only the inputs that can invalidate one stage.

    This intentionally excludes derived output pointers: a new provider row with the same media
    and metadata therefore keeps its prior completion marker, while a changed URL/chapter/timeline
    or recipe version invalidates only the affected stage.
    """
    name = stage if isinstance(stage, str) else stage.name
    common = {"uid": ep.uid or ep.guid, "provider": city.provider, "stage": name}
    # An audit-persisted timeline repair flag is an input to the stages that consume it. Without
    # it the stage looks clean (the flag never changed its other inputs), ``run_stages`` never
    # hands the episode to ``process``, and the flag is never acted on. Keyed by the dispatch
    # cohort so one dispatch re-processes once; only flagged episodes gain the key, so every
    # unflagged episode keeps its existing fingerprint (no mass invalidation).
    repair_cohort = _timeline_repair_cohort(name, ep)
    if repair_cohort:
        common["timeline_repair"] = repair_cohort
    if name in {"links", "agenda_text", "minutes_text"}:
        payload = {**common, "links": ep.links or {}, "video": ep.video_url}
    elif name == "chapters":
        payload = {
            **common,
            "video": ep.video_url,
            "duration": ep.source_duration_seconds,
            "kind": ep.media_kind,
        }
    elif name == "timeline":
        payload = {
            **common,
            "video": ep.video_url,
            "duration": ep.source_duration_seconds,
            "chapters": ep.source_chapters or ep.chapters,
        }
    elif name == "remap":
        payload = {
            **common,
            "timeline": dataclasses.asdict(ep.timeline) if ep.timeline else None,
            "chapters": ep.source_chapters or ep.chapters,
        }
    elif name == "audio":
        payload = {
            **common,
            "video": ep.video_url,
            "duration": ep.source_duration_seconds,
            "chapters": ep.chapters,
            "timeline": dataclasses.asdict(ep.timeline) if ep.timeline else None,
            "audio_rebuild": ep.audio_rebuild,
            "audio_recipe": AUDIO_PIPELINE_VERSION,
        }
    elif name == "transcript":
        payload = {
            **common,
            "audio": ep.audio_key or ep.hosted_audio_url,
            "audio_spec": ep.audio_spec_hash,
            "timeline": timeline_digest(ep.timeline, ep.sources) if ep.timeline else "",
            "recipe": TRANSCRIPT_PIPELINE_VERSION,
            "word_validation": TIMED_WORDS_VALIDATION_VERSION,
        }
    elif name == "native_diarize":
        config = speaker_config or {}
        from citypods.speakers import PILOT_SCOPE_VERSION

        payload = {
            **common,
            "audio": ep.audio_key or ep.hosted_audio_url,
            "transcript": ep.transcript_key or ep.transcript_hosted_url,
            "transcript_words": ep.transcript_words_key,
            "recipe": {
                "pipeline": DIARIZE_PIPELINE_VERSION,
                "pilot_scope": PILOT_SCOPE_VERSION,
                "word_validation": TIMED_WORDS_VALIDATION_VERSION,
                "model": config.get("model", DEFAULT_DIARIZE_MODEL),
                "embedding_model": config.get("embedding_model", DEFAULT_EMBEDDING_MODEL),
            },
        }
    elif name == "chapter_agenda":
        from citypods.chapter_jobs import AGENDA_PROMPT_VERSION
        from citypods.chapter_titles import AGENDA_PRODUCTION_MODEL

        recipe = (
            f"{AGENDA_PROMPT_VERSION}:{AGENDA_PRODUCTION_MODEL}:{CHAPTER_AGENDA_PIPELINE_VERSION}"
        )
        payload = {
            **common,
            "agenda_artifact": (ep.links or {}).get("agenda_text_artifact_key"),
            "recipe": recipe,
        }
    elif name in {"chapter_locator", "generated_chapters"}:
        from citypods.chapter_jobs import LOCATOR_MODELS, LOCATOR_PROMPT_VERSION
        from citypods.chapter_locator import LOCATOR_ROUTING_VERSION

        recipe = (
            f"{LOCATOR_PROMPT_VERSION}:{','.join(LOCATOR_MODELS)}:"
            f"{LOCATOR_ROUTING_VERSION}:{CHAPTER_LOCATOR_PIPELINE_VERSION}"
        )
        payload = {
            **common,
            "agenda_recipe": (ep.generated_agenda_candidates or {}).get("recipe"),
            "agenda_artifact": (ep.generated_agenda_candidates or {}).get("artifact_key"),
            "transcript": ep.transcript_key,
            "transcript_words": ep.transcript_words_key,
            "recipe": recipe,
        }
    elif name == "tags":
        payload = {
            **common,
            "input": ep.tags_input_fingerprint,
            "transcript": ep.transcript_key,
            "agenda": ep.agenda_text_url,
            "chapters": ep.chapters,
        }
    elif name == "moments":
        from citypods.moments import (
            COUNCIL_MOMENT_MODELS,
            DEFAULT_MOMENT_MODELS,
            MOMENTS_PIPELINE_VERSION,
            MOMENTS_PROMPT_VERSION,
        )

        payload = {
            **common,
            "transcript": ep.transcript_key or ep.transcript_hosted_url,
            "transcript_words": ep.transcript_words_key,
            "chapters": ep.chapters,
            "video": ep.video_url,
            "meeting_family": city.extra.get("meeting_family", "default"),
            "agenda_artifact": (ep.links or {}).get("agenda_text_artifact_key"),
            "recipe": {
                "pipeline": MOMENTS_PIPELINE_VERSION,
                "prompt": MOMENTS_PROMPT_VERSION,
                "council_models": COUNCIL_MOMENT_MODELS,
                "default_models": DEFAULT_MOMENT_MODELS,
            },
        }
    elif name == "moment-admission":
        payload = {**common, "candidates": ep.moment_pullquote_candidates}
    elif name == "slides":
        from citypods.slides import SLIDES_RECIPE

        payload = {
            **common,
            "video": ep.video_url,
            "sources": [source.ref for source in ep.sources],
            "recipe": SLIDES_RECIPE,
            "city_config": city.extra.get("slides"),
        }
    elif name == "resources":
        from citypods.resource_flag import RESOLVER_TABLE_VERSION, RESOURCES_PIPELINE_VERSION

        # The stage's real inputs (review/64 §9): without them the generic fallback would leave a
        # "complete-empty" marker stamped before a transcript existed looking clean forever.
        payload = {
            **common,
            "transcript": ep.transcript_key,
            "agenda": ep.agenda_text_url,
            "pipeline": RESOURCES_PIPELINE_VERSION,
            "resolvers": RESOLVER_TABLE_VERSION,
        }
    elif name == "video-clips":
        payload = {
            **common,
            "moments": ep.moments_llm_recipe_hash,
            "candidates": ep.moment_pullquote_candidates,
            "video": ep.video_url,
            "timeline": dataclasses.asdict(ep.timeline) if ep.timeline else None,
        }
    else:
        payload = {
            **common,
            "video": ep.video_url,
            "title": ep.title,
            "published": ep.published.isoformat(),
            "description": ep.description,
        }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _legacy_stage_complete(name: str, ep: Episode) -> bool:
    """Infer terminal completion for pre-1013 records without forcing a backfill."""
    if name == "audio":
        return bool(ep.hosted_audio_url or (ep.media_kind == "direct" and ep.audio_spec_hash))
    if name == "timeline":
        return ep.timeline is not None
    if name == "remap":
        return not ep.chapters or ep.chapters_basis.startswith("served") or ep.timeline is None
    if name == "chapters":
        return bool(ep.source_chapters or ep.chapters)
    if name == "links":
        return bool(ep.links)
    if name == "agenda_text":
        return not (ep.links or {}).get("agenda") and not (ep.links or {}).get("agenda_portal")
    if name == "minutes_text":
        return not (ep.links or {}).get("minutes")
    if name == "transcript":
        return bool(ep.transcript_key or ep.transcript_hosted_url)
    if name == "diarize":
        return bool(ep.speakers_key or ep.speakers_url or ep.speakers_error)
    if name == "native_diarize":
        # Native failures can be transient audio/model/storage errors, so never synthesize a
        # completion marker from the error string alone.
        return bool(ep.speakers_key or ep.speakers_url)
    if name == "tags":
        return ep.tags_input_fingerprint is not None or bool(ep.tags or ep.chapter_tags)
    if name == "moments":
        return bool(ep.moments_llm_recipe_hash or ep.moment_pullquote_candidates)
    if name == "video-clips":
        return bool(ep.moment_video_clip)
    if name == "resources":
        return bool(ep.resources_recipe_hash)
    if name == "slides":
        return (ep.slides or {}).get("status") in {"ready", "none-found", "no-video"}
    if name == "chapter_agenda":
        return (ep.generated_agenda_candidates or {}).get("status") in {
            "completed",
            "accepted",
            "not_found",
            "not_applicable",
            "rejected",
        }
    if name in {"chapter_locator", "generated_chapters"}:
        return bool(
            (ep.generated_agenda_candidates or {}).get("locator_status")
            in {"completed", "rejected", "not_found"}
            or ep.generated_chapters_spec_hash
        )
    return False


def judge_episode_dirty(
    ep: Episode,
    judging_config: Mapping[str, Any] | None,
    audit_rows: Mapping[str, Any] | None = None,
) -> bool:
    """Whether the judge stage has work for ``ep`` under the given ``judging`` config."""
    config = judging_config or {}
    if not (config.get("enabled") or os.environ.get("CITYPODS_JUDGE_DRY_RUN") == "1"):
        return False
    from citypods.compute.llm_lanes import lane_for, load_families
    from citypods.judging.runner import episode_needs_judging
    from citypods.judging.tasks import task

    configured = config.get("tasks") or {}
    tasks = [task(name) for name in sorted(configured) if isinstance(configured[name], Mapping)]
    return episode_needs_judging(
        ep,
        tasks,
        anchor=lane_for("judge:anchor"),
        sibling=lane_for("judge:sibling"),
        families=load_families(),
        all_tiers_sample_rate=float(config.get("all_tiers_sample_rate", 0.05)),
        adjudicator=lane_for("judge:adjudicator") if _adjudication_enabled(config) else None,
        calibration_sample_rate=float(config.get("calibration_sample_rate", 0.03)),
        stability_sample_rate=float(config.get("stability_sample_rate", 0.02)),
        audit_rows=audit_rows,
    )


def _sibling_size_arms(config: Mapping[str, Any]) -> dict[str, float]:
    """``judging.sibling_size_arms`` (review/78 §11): off unless enabled, and off on any bad value
    or with ``CITYPODS_ADAPTIVE_PACKING=0``."""
    block = config.get("sibling_size_arms")
    if not isinstance(block, Mapping) or block.get("enabled") is not True:
        return {}
    scales = block.get("scales")
    if os.environ.get("CITYPODS_ADAPTIVE_PACKING") == "0" or not isinstance(scales, Mapping):
        return {}
    if not all(
        isinstance(scale, int | float) and not isinstance(scale, bool) and 0 < scale <= 2
        for scale in scales.values()
    ):
        print("[judge] sibling_size_arms has an invalid scale; packing at the usual sizes")
        return {}
    return {str(name): float(scale) for name, scale in scales.items()}


def _adjudication_enabled(config: Mapping[str, Any]) -> bool:
    """The judging config's adjudication switch (review/53 PR5), off unless set."""
    block = config.get("adjudication")
    return bool(block.get("enabled")) if isinstance(block, Mapping) else False


def stage_is_dirty(
    stage: EnrichmentStage,
    ep: Episode,
    city: City,
    *,
    speaker_config: Mapping[str, Any] | None = None,
    judging_config: Mapping[str, Any] | None = None,
    judge_audit_rows: Mapping[str, Any] | None = None,
    tag_llm_enabled: bool = False,
    embedded_chapters_enabled: bool = False,
    embedded_chapters_flame_enabled: bool = False,
    embedded_chapters_mp3_kbps: int = 96,
    chapter_titles_transcript_fallback: bool = False,
) -> bool:
    # review/62 §13.5: the MP3 step runs inside the audio stage, whose marker covers only the
    # M4A. Finished (or reset) titles must re-admit an episode whose M4A is already current.
    if stage.name == "audio" and embedded_chapters_enabled:
        from citypods.embedded_chapters import episode_needs_embedded_audio, slide_art_refs

        encoder = "flame" if embedded_chapters_flame_enabled else "lame"
        if episode_needs_embedded_audio(
            ep, slide_art_refs, encoder=encoder, kbps=embedded_chapters_mp3_kbps
        ):
            return True
    # review/53: the judge stage's state is its candidates' judgments, not an input fingerprint.
    # A completion marker would stop it after one visit and strand every in-flight answer, so it
    # is dirty exactly while an answer is pending or a judgment is missing (no transcript read).
    # A stored audio failure is retried on its own backoff, not when an input changes, so a
    # completion marker left by an earlier successful encode must not hide it (#2781).
    if stage.name == "audio" and ep.materialize_error:
        return True
    if stage.name == "timeline" and (
        _is_timeline_failure(ep.materialize_error)
        or _needs_part_replan(ep)
        or ep.materialize_error == SOURCE_CHANGED_ERROR
    ):
        return True
    if stage.name == "judge":
        return judge_episode_dirty(ep, judging_config, judge_audit_rows)
    # Admission state is external to episode inputs. The stage is a cheap projection, so always
    # revisit it rather than making a human decision wait for a transcript/media mutation before
    # it can take effect.
    if stage.name in {"moment-admission", "speaker_identity"}:
        return True
    if (
        stage.name == "tags"
        and tag_llm_enabled
        and bool(ep.chapters)
        and ep.tags_llm_recipe_hash is None
    ):
        return True
    # Provider chapter markers are canonical.  A one-time visit converts any historical
    # generated-chapter state into an explicit fallback exclusion (and, where possible, cancels
    # its queued job); after that, avoid re-running either LLM stage for the episode.
    if stage.name == "chapter_agenda" and ep.source_chapters:
        return (ep.generated_agenda_candidates or {}).get("status") != "not_applicable"
    if stage.name in {"chapter_locator", "generated_chapters"} and ep.source_chapters:
        return (ep.generated_agenda_candidates or {}).get("locator_status") != "not_applicable"
    # review/58 §12.3: the lane prefilter and the census call this episode ready work, so the
    # completion marker must not hide it from process(). A marker stamped while the record kept a
    # stale locator result's metadata otherwise strands the episode as "ready" but never planned.
    if stage.name == "chapter_locator" and episode_needs_chapter_locator(ep):
        return True
    # review/62: dirty exactly while a provider chapter's title is missing, stale or in flight.
    if stage.name == "chapter_titles":
        return episode_needs_chapter_titles(
            ep, transcript_fallback=chapter_titles_transcript_fallback
        )
    # GH#2782: archived episodes are outside `_materialize_set`, so an explicit older parser
    # version on their stored roster is never revisited by process() unless it is marked dirty.
    if stage.name == "minutes_text" and _minutes_roster_needs_reparse(ep):
        return True
    # The availability verdict is re-judged by a fresh fetch in TimelineStage, not by any input
    # the fingerprint sees. Without this, a completion marker stamped on the first silent fetch
    # hid the episode forever and a suspected_empty verdict never got its confirming fetch.
    if stage.name == "timeline" and availability_recheck_due(ep, datetime.now(UTC)):
        return True
    marker = ep.stage_completion.get(stage.name) if isinstance(ep.stage_completion, dict) else None
    if stage.name == "native_diarize" and isinstance(marker, dict):
        # A prior R7 run could have marked an unselected or prerequisite-missing episode complete
        # with no speaker artifact.  Revisit those records after the pilot scope/readiness fix.
        if marker.get("state") == "complete" and not marker.get("output"):
            return True
    if stage.name == "slides" and slides_repair_pending(ep):
        # The audio lane deferred art for this ready block because a stored slide JPEG is missing.
        # Re-run detection to re-upload the content-addressed object, then let audio retag the MP3.
        return True
    if stage.name == "slides" and isinstance(marker, dict):
        # A prior slides run could have marked an episode complete with failed output before the
        # Granicus Worker fallback was wired up. Revisit those records if attempts remain or
        # eligible for one-time proxy recovery.
        if marker.get("output") == "failed":
            slides = ep.slides if isinstance(ep.slides, dict) else {}
            if int(slides.get("attempts") or 0) < SLIDES_MAX_ATTEMPTS:
                return True
            if slides.get("reason") in {"CalledProcessError", "HTTP403"} and not slides.get(
                "proxy_recovered"
            ):
                return True
            return False
    fingerprint = stage_input_fingerprint(stage, ep, city, speaker_config=speaker_config)
    if not isinstance(marker, dict):
        if not _legacy_stage_complete(stage.name, ep):
            return True
        ep.stage_completion[stage.name] = {
            "state": "complete-empty" if stage.name in _STAGE_EMPTY_OK else "complete",
            "version": stage.version,
            "input_fingerprint": fingerprint,
            "output": stage_output_pointer(stage.name, ep),
        }
        return False
    expected_output = stage_output_pointer(stage.name, ep)
    marker_output = marker.get("output")
    output_matches = marker_output == expected_output
    if (
        not output_matches
        and stage.name == "tags"
        and marker_output is None
        and not (tag_llm_enabled and bool(ep.chapters))
    ):
        output_matches = True
    return not (
        marker.get("state") in {"complete", "complete-empty"}
        and marker.get("version") == stage.version
        and marker.get("input_fingerprint") == fingerprint
        and output_matches
    )


def _mark_stage_complete(
    stage: EnrichmentStage,
    episodes: list[Episode],
    city: City,
    stat: StageStats,
    *,
    speaker_config: Mapping[str, Any] | None = None,
) -> None:
    if stat.errors or stat.skipped:
        return
    if stage.name == "native_diarize":
        from citypods.speakers import pilot_selected

        canonical_city_slug = city.city_entity or city.slug
        episodes = [
            ep
            for ep in episodes
            if pilot_selected(speaker_config or {}, canonical_city_slug, ep.body)
            and stage_output_pointer(stage.name, ep)
        ]
    state = "complete-empty" if stage.name in _STAGE_EMPTY_OK else "complete"
    for ep in episodes:
        ep.stage_completion[stage.name] = {
            "state": state,
            "version": stage.version,
            "input_fingerprint": stage_input_fingerprint(
                stage, ep, city, speaker_config=speaker_config
            ),
            "output": stage_output_pointer(stage.name, ep),
            "completed_at": datetime.now(UTC).isoformat(),
        }


class LLMProducerStage:
    """Required storage-free eligibility census for a registered LLM stage.

    The runner invokes this before filtering/stop gates. Producers implement eligibility only;
    purpose binding, unit deduplication, backend outcomes and serialization are shared.
    """

    def telemetry_purposes(self, ctx):
        raise NotImplementedError("Registered LLM stages must declare their enabled purposes")

    def work_items(self, city, episodes, ctx):
        raise NotImplementedError("Registered LLM stages must declare eligible work")

    def census(self, city, episodes, ctx):
        for purpose in self.telemetry_purposes(ctx):
            ctx.llm_work.activate(purpose, producer=self.name)
        selected = episodes
        if self.name in {"tags", "chapter_agenda", "chapter_locator"}:
            selected = _materialize_set(episodes, city.full_artifact_episodes)
        for purpose, identity, state in self.work_items(city, selected, ctx):
            work = ctx.llm_work.item(purpose, identity, producer=self.name, state=state)
            if state == "reused":
                work.consumed(reused=True)


def _moments_returned_counts(payload: Any, required_chapters: set[str]) -> dict[str, Any]:
    """What one moments response held, before any row is dropped (GH#3272 audit).

    Stored beside the attempt so a dropped row is countable after the fact: a point repeated for
    one chapter or naming no real chapter, quotes and decisions that later fail grounding, and
    whether the model wrote an episode summary at all.
    """
    if not isinstance(payload, dict):
        return {}
    points = [row for row in payload.get("summary_points") or [] if isinstance(row, dict)]
    chapters = [str(row.get("chapter_id")) for row in points]
    return {
        "summary_points": len(points),
        "summary_duplicate_chapters": len(chapters) - len(set(chapters)),
        "summary_unknown_chapters": sum(1 for c in set(chapters) if c not in required_chapters),
        "pull_quotes": len(payload.get("pull_quotes") or []),
        "decisions": len(payload.get("decisions") or []),
        "episode_summary_chars": len(str(payload.get("episode_summary") or "")),
    }


def _usage_counts(output: Any) -> dict[str, Any]:
    """Token use and the finish reason of one model reply, when the provider sent them.

    Stored on the attempt so a reply cut off by its output budget (finish_reason ``length``) or a
    packet that nears it can be found afterwards; empty when the reply carries neither.
    """
    if not isinstance(output, dict):
        return {}
    out: dict[str, Any] = {}
    usage = output.get("usage")
    if isinstance(usage, dict):
        details = usage.get("completion_tokens_details") or {}
        for key, value in (
            ("prompt", usage.get("prompt_tokens")),
            ("completion", usage.get("completion_tokens")),
            ("reasoning", details.get("reasoning_tokens") if isinstance(details, dict) else None),
        ):
            if isinstance(value, int):
                out[key] = value
    choices = output.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        reason = choices[0].get("finish_reason")
        if isinstance(reason, str):
            out["finish_reason"] = reason
    return out


def _sum_counts(rows: Any) -> dict[str, int]:
    total: dict[str, int] = {}
    for row in rows:
        for key, value in row.items():
            total[key] = total.get(key, 0) + int(value)
    return total


def _episode_summary_record(text: Any, *, model: str, recipe: str, source: str) -> dict[str, Any]:
    """The whole-meeting summary the moments call wrote, stored as written (GH#3272).

    Empty when the model returned none. Untrusted model text: stored for display work later,
    never used as an ``ep.summary`` (RSS/search) value or as markup here.
    """
    from citypods.moments import MOMENTS_PIPELINE_VERSION, MOMENTS_PROMPT_VERSION

    value = str(text or "").strip()
    if not value:
        return {}
    return {
        "text": value,
        "provider_model": model,
        "prompt_version": MOMENTS_PROMPT_VERSION,
        "pipeline_version": MOMENTS_PIPELINE_VERSION,
        "source": source,
        "recipe_hash": recipe,
    }


class MomentsStage(LLMProducerStage):
    """Extract grounded R6 moments and apply the manual/calibrated admission policy."""

    name = "moments"
    version = "2"

    def telemetry_purposes(self, ctx):
        return ("r6-moments",) if ctx.moment_backend is not None and ctx.storage is not None else ()

    def work_items(self, city, episodes, ctx):
        if not self.telemetry_purposes(ctx):
            return
        rollout = (ctx.moment_evaluation_config or {}).get("rollout_meeting_families") or []
        family = str(city.extra.get("meeting_family") or "default")
        for ep in episodes:
            if not (ep.uid or ep.guid):
                continue
            state = "ready"
            if rollout and family not in rollout:
                state = "policy_held"
            elif not ep.transcript_key:
                state = "blocked"
            elif not stage_is_dirty(self, ep, city):
                state = "reused"
            # Exact recipe validation belongs to process(), which already reads source inputs.
            yield "r6-moments", ep.uid or ep.guid, state

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods.chapters import episode_served_chapters
        from citypods.compute.base import InferenceJob, JobHandle, JobResult
        from citypods.compute.llm_deferred import discard_completed_result
        from citypods.compute.llm_policy import LLMRequestPolicy
        from citypods.moments import (
            MOMENTS_CONTRACT,
            MOMENTS_OUTPUT_TOKEN_BUDGET,
            MOMENTS_PROMPT_VERSION,
            MOMENTS_SYSTEM_PROMPT,
            candidate_matrix_key,
            carry_manual_controls,
            ensure_moment_contract,
            moment_recipe_models,
            normalize_decision_candidate,
            normalize_quote_candidate,
            parse_transcript_segments,
            parse_words_sidecar,
            recipe_hash,
            response_payload,
            select_moment_models,
        )

        stats = StageStats(self.name)
        self.census(city, episodes, ctx)
        if ctx.moment_backend is None or ctx.storage is None:
            return stats
        family = str(city.extra.get("meeting_family") or "default")
        rollout = (ctx.moment_evaluation_config or {}).get("rollout_meeting_families") or []
        rollout_families = {str(value) for value in rollout}
        if rollout_families and family not in rollout_families:
            return stats
        ensure_moment_contract()

        for ep in episodes:
            if not (ep.uid or ep.guid):
                continue
            work = ctx.llm_work.item("r6-moments", ep.uid or ep.guid, producer=self.name)
            if ctx.stop is not None and ctx.stop():
                work.defer("stopped")
                stats.defer("stop")
                continue
            if not ep.transcript_key:
                work.defer("blocked")
                stats.quality("shadow-no-transcript")
                continue
            raw = _read_storage_bytes(ctx.storage, ep.transcript_key)
            segments = parse_transcript_segments(raw or b"", ep.transcript_format or "vtt")
            if not segments:
                work.defer("blocked")
                stats.quality("shadow-no-captions")
                continue
            # Served-time word timing, so each quote keeps its exact spoken span for share clips;
            # cue-level timing remains the fallback when there is no sidecar.
            words = parse_words_sidecar(
                _read_storage_bytes(ctx.storage, ep.transcript_words_key or "")
            )
            chapters = episode_served_chapters(ep)
            chapter_rows = [
                {
                    "chapter_id": str(row.get("id") or row.get("chapter_id") or index),
                    "title": str(row.get("title") or ""),
                    "start": row.get("start"),
                    "end": row.get("end"),
                }
                for index, row in enumerate(chapters)
                if isinstance(row, dict)
            ]
            transcript_text = " ".join(str(row.get("text") or "") for row in segments)
            agenda_key = (ep.links or {}).get("agenda_text_artifact_key")
            agenda_data = _read_storage_bytes(ctx.storage, agenda_key or "")
            agenda_text = (agenda_data or b"").decode("utf-8", errors="replace")[:80_000]
            messages = [
                {"role": "system", "content": MOMENTS_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "scope": "moments",
                            "chapters": chapter_rows,
                            "transcript": transcript_text,
                            "agenda_text": agenda_text,
                        },
                        ensure_ascii=False,
                    ),
                },
            ]
            from citypods.compute.llm_policy import estimate_tokens

            input_tokens = estimate_tokens(messages)
            allowed_models, backup_models = select_moment_models(input_tokens)
            # The recipe is computed before any hold so the reuse check below runs
            # first: a packet whose result already exists must be consumed, never
            # held. Route caps are not part of the recipe, so a cap decrease after
            # a packet completed must not strand its completed result behind a hold.
            moments_recipe = recipe_hash(
                transcript_key=ep.transcript_key,
                transcript_words_key=ep.transcript_words_key,
                chapters=chapter_rows,
                agenda_text_key=agenda_key,
                route_models=moment_recipe_models(input_tokens),
                meeting_family=family,
                evaluation_policy="candidate-generation-v1",
            )
            if ep.moments_llm_recipe_hash == moments_recipe:
                work.consumed(reused=True)
                stats.reused += 1
                continue
            # Opt-in fit-smallest hold: when enabled, a packet above every main-route
            # tested cap is held as oversize (tracker reason over_input_cap) instead of
            # submitting a job the Worker cannot admit. Backups stay fallback-only.
            # Hierarchical split of the held packet is the follow-up path. A completed
            # deferred result for this recipe bypasses the hold via the normal cached
            # path below, as does a packet the tokenizer-first backend would admit
            # (the chars/4 estimate overstates dense transcripts), so only genuinely
            # new, genuinely oversize work is ever held.
            from citypods.moments import (
                _moment_model_static_cap,
                _moments_fit_smallest_enabled,
                moment_main_models,
                moment_packet_counted_fits,
            )

            if _moments_fit_smallest_enabled():
                main_caps = [
                    cap
                    for model in moment_main_models()
                    if (cap := _moment_model_static_cap(model, MOMENTS_OUTPUT_TOKEN_BUDGET))
                    is not None
                ]
                max_main_cap = max(main_caps) if main_caps else None
                if max_main_cap is not None and input_tokens > max_main_cap:
                    from citypods.compute.base import JobResult
                    from citypods.compute.llm_deferred import look_up_deferred

                    existing = look_up_deferred(ctx.storage, moments_recipe)
                    if not isinstance(existing, JobResult) and not moment_packet_counted_fits(
                        messages, moment_main_models()
                    ):
                        record_oversize(
                            lane="r6-moments",
                            reason="over_input_cap",
                            uid=ep.uid or ep.guid,
                            input_tokens=input_tokens,
                            limit=max_main_cap,
                            output_budget=MOMENTS_OUTPUT_TOKEN_BUDGET,
                            static_fit=False,
                        )
                        work.defer("policy_held")
                        stats.defer("over-input-cap", sample=ep.uid or ep.guid)
                        continue
            # review/68 split path (default off): a packet that does not fit unsplit is
            # cut at chapter boundaries and merged in code, plus the two merge calls.
            # Unsplit recipes and hashes are untouched; this branch only runs when
            # CITYPODS_MOMENTS_SPLIT is on and the packet fails the counted fit test.
            if self._moments_split_path(
                ep=ep,
                work=work,
                stats=stats,
                ctx=ctx,
                family=family,
                chapters=chapter_rows,
                segments=segments,
                words=words,
                agenda_key=agenda_key,
                agenda_text=agenda_text,
                messages=messages,
                input_tokens=input_tokens,
                moments_recipe=moments_recipe,
            ):
                continue
            inputs: dict[str, Any] = {
                "messages": messages,
                "structured_output": MOMENTS_CONTRACT,
                "max_tokens": MOMENTS_OUTPUT_TOKEN_BUDGET,
                "max_tokens_mode": "route_max",
            }
            inputs["packet"] = {"items": 1, "splittable": _moments_can_split(segments)}
            inputs["llm_policy"] = LLMRequestPolicy(
                allowed_models=allowed_models,
                backup_models=backup_models,
                backup_after_attempts=2,
                allow_paid=False,
                purpose="r6-moments",
                queue_only=True,
                timeout_class="long",
            )
            admission = _admit_r6_dispatch(ctx, stats, moments_recipe, ep.uid or ep.guid)
            if admission in {"pending", "cap", "exhausted"}:
                work.defer("queued" if admission == "pending" else "policy_held")
                continue
            try:
                outcome = work.backend(ctx.moment_backend).run_inference(
                    InferenceJob(
                        task="moment-extraction",
                        inputs=inputs,
                        recipe_hash=moments_recipe,
                    )
                )
                if isinstance(outcome, JobHandle):
                    stats.defer("llm-pending", sample=ep.uid or ep.guid)
                    continue
                if not isinstance(outcome, JobResult):
                    raise ValueError("moment backend returned an invalid result")
                try:
                    if not isinstance(outcome.output, dict):
                        raise ValueError("moment result is not an object")
                    payload = response_payload(outcome.output)
                except (ValueError, TypeError) as exc:
                    discard_completed_result(ctx.storage, moments_recipe, outcome, error=exc)
                    raise ValueError("moment response failed schema validation") from None
                model = str(outcome.model or allowed_models[0])
                usage = _usage_counts(outcome.output)
            except Exception as exc:  # noqa: BLE001 - one bad model response cannot stop a feed.
                work.defer("errored")
                stats.errors.append(f"{ep.uid or ep.guid}: moment extraction deferred ({exc})")
                stats.defer("llm-error", sample=ep.uid or ep.guid)
                continue

            summary_by_chapter = {
                str(row.get("chapter_id")): row
                for row in payload.get("summary_points", [])
                if isinstance(row, dict)
            }
            required_chapters = {item["chapter_id"] for item in chapter_rows}
            returned = _moments_returned_counts(payload, required_chapters)
            if required_chapters and set(summary_by_chapter) != required_chapters:
                ep.moment_summary_candidates = []
                ep.moment_episode_summary = {}
                ep.moment_pullquote_candidates = []
                ep.moment_decision_candidates = []
                ep.moments_llm_recipe_hash = moments_recipe
                ep.moments_llm_call_attempts.append(
                    {
                        "purpose": "r6-moments",
                        "status": "rejected",
                        "reason": "summary-chapter-coverage",
                        "provider_model": model,
                        "recipe_hash": moments_recipe,
                        "returned": returned,
                        "missing_chapters": sorted(required_chapters - set(summary_by_chapter))[
                            :25
                        ],
                    }
                )
                work.defer("errored")
                stats.quality("summary-chapter-coverage")
                continue
            ep.moment_summary_candidates = [
                {
                    "chapter_id": row["chapter_id"],
                    "text": row["text"],
                    "confidence": row.get("confidence", 0.0),
                    "source_kind": "llm",
                    "provider_model": model,
                    "prompt_version": MOMENTS_PROMPT_VERSION,
                }
                for row in summary_by_chapter.values()
                if row.get("chapter_id") in {item["chapter_id"] for item in chapter_rows}
            ]
            ep.moment_episode_summary = _episode_summary_record(
                payload.get("episode_summary"),
                model=model,
                recipe=moments_recipe,
                source="single-call",
            )
            candidates: list[dict[str, Any]] = []
            for raw_candidate in payload.get("pull_quotes", []):
                if not isinstance(raw_candidate, dict):
                    continue
                candidate = normalize_quote_candidate(
                    raw_candidate,
                    episode_uid=ep.uid or ep.guid,
                    provider_model=model,
                    recipe=moments_recipe,
                    meeting_family=family,
                    transcript_segments=segments,
                    transcript_words=words,
                )
                if candidate:
                    candidates.append(candidate)
            ep.moment_pullquote_candidates = carry_manual_controls(
                ep.moment_pullquote_candidates, candidates
            )
            ep.moment_decision_candidates = [
                normalized
                for row in payload.get("decisions", [])
                if isinstance(row, dict)
                if (
                    normalized := normalize_decision_candidate(
                        row,
                        provider_model=model,
                        transcript_segments=segments,
                        transcript_words=words,
                    )
                )
                is not None
            ]
            ep.moments_llm_recipe_hash = moments_recipe
            ep.moments_llm_call_attempts.append(
                {
                    "purpose": "r6-moments",
                    "status": "completed",
                    "provider_model": model,
                    "recipe_hash": moments_recipe,
                    "candidate_count": len(candidates),
                    "calibration_cells": [candidate_matrix_key(row) for row in candidates],
                    "returned": returned,
                    **({"usage": usage} if usage else {}),
                    "kept": {
                        "summary_points": len(ep.moment_summary_candidates),
                        "pull_quotes": len(candidates),
                        "decisions": len(ep.moment_decision_candidates),
                    },
                }
            )
            work.consumed()
            stats.ran += 1
        return stats

    # --- review/68 moments split (default off) -------------------------------
    # Mirrors the locator split wiring: the split path only runs when the flag is on
    # and the unsplit packet fails the counted fit test. Each part is an ordinary
    # r6-moments job; the merge is code for the deterministic fields and two model
    # calls for the judgement fields (final summary, global quote ranking).

    def _moments_split_path(
        self,
        *,
        ep,
        work,
        stats,
        ctx,
        family,
        chapters,
        segments,
        words,
        agenda_key,
        agenda_text,
        messages,
        input_tokens,
        moments_recipe,
    ) -> bool:
        """Run the split path for one oversize episode. True = handled (skip unsplit)."""
        from citypods.compute.llm_policy import estimate_tokens
        from citypods.compute.token_count import count_input_tokens
        from citypods.moments import (
            MOMENTS_OUTPUT_TOKEN_BUDGET,
            MomentPackingPreflight,
            _moment_model_counted_cap,
            _moment_model_static_cap,
            counted_moment_inputs,
            moment_contract_payload,
            moment_main_models,
            moment_packet_counted_fits,
            moment_packet_fits_any_tier,
            moments_pack_preflight,
        )
        from citypods.moments_split import (
            DEFAULT_OVERLAP_S,
            moments_split_enabled,
            part_budget_tokens,
            plan_moment_windows,
        )

        if not moments_split_enabled():
            return False
        from citypods.compute.base import JobHandle, JobResult
        from citypods.compute.llm_deferred import (
            discard_deferred,
            discard_legacy_moments_request,
            look_up_deferred,
            needs_moments_replan,
            needs_split,
        )

        uid = ep.uid or ep.guid
        if isinstance(look_up_deferred(ctx.storage, moments_recipe), JobResult):
            return False
        # The unsplit job already failed on every route: split it whatever the fit tests say.
        forced = False
        if ctx.storage and _moments_can_split(segments):
            try:
                forced = needs_split(ctx.storage, moments_recipe)
            except Exception as exc:  # noqa: BLE001 - unreadable marker leaves the fit tests
                stats.errors.append(f"{uid}: reading unsplit moment failure ({exc})")
        mains = moment_main_models()
        try:
            preflight = moments_pack_preflight(
                ctx.moment_backend, mains, output_budget=MOMENTS_OUTPUT_TOKEN_BUDGET
            )
        except Exception:  # noqa: BLE001 - preflight is advisory; catalog caps still apply
            preflight = MomentPackingPreflight()
        tiers = preflight.tiers
        tier_models = tuple(dict.fromkeys(tier.model for tier in tiers))
        counted_tiers = any(tier.counted for tier in tiers)
        counted_sizes = (
            counted_moment_inputs(
                messages, tier_models, structured_output=moment_contract_payload()
            )
            if counted_tiers
            else {}
        )
        live_tiers = bool(tiers) and (not counted_tiers or bool(counted_sizes))
        if not live_tiers:
            tiers = ()
        budget = part_budget_tokens(mains, tiers=tiers)
        if budget is None:
            return False
        if live_tiers:
            # Fit trigger (section 6): unsplit if the packet fits ANY usable primary route on
            # the Worker's active admission basis. Only a packet over every usable primary
            # route splits. Parts target the smaller usable primary ceiling via part_budget_tokens.
            if not forced and moment_packet_fits_any_tier(
                messages,
                input_tokens,
                tiers,
                counted_admission=counted_tiers,
            ):
                return False
            counted_unit = counted_tiers
            oversize_limit = max(tier.limit for tier in tiers)
        else:
            # Fallback when the Worker preflight is unreadable or uncountable.
            if not forced and moment_packet_counted_fits(messages, mains):
                return False
            counted_caps = [
                cap
                for model in mains
                if (cap := _moment_model_counted_cap(model, MOMENTS_OUTPUT_TOKEN_BUDGET))
                is not None
            ]
            counted_sizes = counted_moment_inputs(
                messages, mains, structured_output=moment_contract_payload()
            )
            counted_unit = bool(counted_sizes and counted_caps)
            if counted_unit:
                oversize_limit = max(counted_caps)
            else:
                caps = [
                    cap
                    for model in mains
                    if (cap := _moment_model_static_cap(model, MOMENTS_OUTPUT_TOKEN_BUDGET))
                    is not None
                ]
                if not forced and (not caps or input_tokens <= max(caps)):
                    return False
                oversize_limit = max(caps, default=input_tokens)
        if forced:
            # Under every stated limit, so cut by the failed packet's own size.
            size = max(counted_sizes.values()) if counted_unit and counted_sizes else input_tokens
            budget = min(budget, int(size * 0.6))
            oversize_limit = min(oversize_limit, size)
        if counted_unit:
            cost_model = tier_models[0] if tier_models else mains[0]
        else:
            cost_model = None
        overhead = None
        if cost_model:
            head = count_input_tokens(cost_model, messages[:1])
            agenda_count = count_input_tokens(cost_model, [{"content": agenda_text[:80_000]}])
            if head is not None and agenda_count is not None:
                overhead = head + agenda_count
        if overhead is None:
            overhead = estimate_tokens(messages[:1]) + estimate_tokens([{"content": agenda_text}])
        try:
            windows = plan_moment_windows(
                chapters,
                segments,
                budget=budget,
                overhead_tokens=overhead,
                overlap_s=DEFAULT_OVERLAP_S,
                cost_model=cost_model,
            )
        except ValueError as exc:
            record_oversize(
                lane="r6-moments",
                reason="over_input_cap",
                uid=ep.uid or ep.guid,
                input_tokens=input_tokens,
                limit=oversize_limit,
                output_budget=MOMENTS_OUTPUT_TOKEN_BUDGET,
                static_fit=False,
                detail=str(exc),
            )
            work.defer("policy_held")
            stats.defer("over-input-cap", sample=ep.uid or ep.guid)
            return True
        if len(windows) < 2:
            return False
        # Only a packet confirmed oversize and split may replace its pending unsplit job.
        existing = look_up_deferred(ctx.storage, moments_recipe)
        if isinstance(existing, JobResult):
            return False
        if isinstance(existing, JobHandle):
            waiting = False
            ref = existing.ref if isinstance(existing.ref, str) else ""
            if existing.deferred_request is not None:
                # Unsubmitted capsules have no Worker job to cancel; remove the exact pending
                # record so the split parts can queue instead of retrying the old unsplit work.
                if needs_moments_replan(existing):
                    try:
                        if discard_legacy_moments_request(ctx.storage, existing):
                            stats.quality("legacy-request-replanned")
                        else:
                            waiting = True
                    except Exception as exc:  # noqa: BLE001 - keep pending record untouched
                        stats.errors.append(f"{uid}: unsplit moment replan failed ({exc})")
                        waiting = True
                else:
                    try:
                        waiting = not (
                            ref and discard_deferred(ctx.storage, moments_recipe, expected_ref=ref)
                        )
                    except Exception as exc:  # noqa: BLE001 - keep pending record untouched
                        stats.errors.append(f"{uid}: unsplit moment discard failed ({exc})")
                        waiting = True
            else:
                cancel = getattr(work.backend(ctx.moment_backend), "cancel_batch", None)
                gone: set[str] = set()
                if ref and callable(cancel):
                    try:
                        result = cancel([ref])
                        if isinstance(result, Mapping):
                            # ``not_found`` lets a retry recover when the Worker purged a job
                            # after a lost cancel response, instead of waiting forever.
                            gone = set(result.get("cancelled", ())) | set(
                                result.get("not_found", ())
                            )
                    except Exception as exc:  # noqa: BLE001 - leave old job authoritative
                        stats.errors.append(f"{uid}: unsplit moment cancellation failed ({exc})")
                if ref and ref in gone:
                    try:
                        waiting = not discard_deferred(
                            ctx.storage, moments_recipe, expected_ref=ref
                        )
                    except Exception as exc:  # noqa: BLE001 - keep pending record untouched
                        stats.errors.append(f"{uid}: unsplit moment discard failed ({exc})")
                        waiting = True
                else:
                    waiting = True
            if waiting:
                work.defer("queued")
                stats.defer("llm-pending", sample=uid)
                return True
        return self._moments_split_run(
            ep=ep,
            work=work,
            stats=stats,
            ctx=ctx,
            family=family,
            chapters=chapters,
            segments=segments,
            words=words,
            agenda_key=agenda_key,
            agenda_text=agenda_text,
            windows=windows,
            budget=budget,
            counted=counted_unit,
        )

    def _moments_split_run(
        self,
        *,
        ep,
        work,
        stats,
        ctx,
        family,
        chapters,
        segments,
        words,
        agenda_key,
        agenda_text,
        windows,
        budget,
        counted: bool = False,
    ) -> bool:
        from citypods.compute.base import InferenceJob, JobHandle, JobResult
        from citypods.compute.llm_deferred import discard_completed_result
        from citypods.compute.llm_policy import LLMRequestPolicy, estimate_tokens
        from citypods.moments import (
            MOMENTS_CONTRACT,
            MOMENTS_OUTPUT_TOKEN_BUDGET,
            MOMENTS_PROMPT_VERSION,
            candidate_matrix_key,
            moment_recipe_models,
            normalize_decision_candidate,
            normalize_quote_candidate,
            response_payload,
            select_moment_models,
        )
        from citypods.moments_split import (
            MOMENTS_SPLIT_VERSION,
            RANKING_CONTRACT,
            RANKING_MERGE_OUTPUT_BUDGET,
            RANKING_PROMPT_VERSION,
            SUMMARY_MERGE_CONTRACT,
            SUMMARY_MERGE_OUTPUT_BUDGET,
            SUMMARY_MERGE_PROMPT_VERSION,
            PartAnswer,
            apply_ranking,
            build_ranking_messages,
            build_split_part_messages,
            build_summary_merge_messages,
            chapter_segment_bounds,
            dedupe_pull_quotes,
            ensure_merge_contracts,
            merge_decisions,
            merge_recipe_hash,
            merge_summary_points,
            part_summary_points,
            resplit_window,
            split_part_recipe_hash,
        )

        ensure_merge_contracts()
        uid = ep.uid or ep.guid
        answers: list[PartAnswer] = []
        part_hashes: list[str] = []
        pending = list(windows)
        # One answer is due per window; halving a window makes it two.
        due = len(windows)
        while pending:
            window = pending.pop(0)
            part_segments = segments[window.seg_first : window.seg_last]
            transcript_text = " ".join(str(row.get("text") or "") for row in part_segments)
            part_messages = build_split_part_messages(
                window,
                chapter_rows=chapters,
                transcript_text=transcript_text,
                agenda_text=agenda_text,
            )
            input_tokens = estimate_tokens(part_messages)
            allowed_models, backup_models = select_moment_models(input_tokens)
            base_payload = {
                "pipeline": "2",
                "prompt": MOMENTS_PROMPT_VERSION,
                "transcript": ep.transcript_key,
                "words": ep.transcript_words_key,
                "chapters": [dict(row) for row in chapters[window.first : window.last]],
                "agenda": agenda_key,
                "models": moment_recipe_models(input_tokens),
                "meeting_family": family,
                "evaluation_policy": "candidate-generation-v1",
            }
            part_recipe = split_part_recipe_hash(
                base_payload=base_payload,
                window=window,
                part_budget_tokens=budget,
                counted=counted,
            )
            part_hashes.append(part_recipe)
            if ep.moments_llm_recipe_hash == part_recipe and answers:
                continue
            admission = _admit_r6_dispatch(ctx, stats, part_recipe, uid)
            if admission in {"pending", "cap", "exhausted"}:
                work.defer("queued" if admission == "pending" else "policy_held")
                return True
            inputs: dict[str, Any] = {
                "messages": part_messages,
                "structured_output": MOMENTS_CONTRACT,
                "max_tokens": MOMENTS_OUTPUT_TOKEN_BUDGET,
                "max_tokens_mode": "route_max",
                "packet": {
                    "items": 1,
                    "splittable": resplit_window(window, segments) is not None,
                },
                "llm_policy": LLMRequestPolicy(
                    allowed_models=allowed_models,
                    backup_models=backup_models,
                    backup_after_attempts=2,
                    allow_paid=False,
                    purpose="r6-moments",
                    queue_only=True,
                    timeout_class="long",
                ),
            }
            try:
                outcome = work.backend(ctx.moment_backend).run_inference(
                    InferenceJob(
                        task="moment-extraction",
                        inputs=inputs,
                        recipe_hash=part_recipe,
                    )
                )
                if isinstance(outcome, JobHandle):
                    stats.defer("llm-pending", sample=uid)
                    return True
                if not isinstance(outcome, JobResult):
                    raise ValueError("moment backend returned an invalid result")
                if not isinstance(outcome.output, dict):
                    raise ValueError("moment result is not an object")
                payload = response_payload(outcome.output)
                model = str(outcome.model or allowed_models[0])
            except Exception as exc:  # noqa: BLE001 - one bad part cannot stop a feed.
                # Section 9: a part no route could take or finish is halved, down to the floor.
                from citypods.compute.llm_deferred import needs_split

                refused = False
                try:
                    refused = bool(ctx.storage) and needs_split(ctx.storage, part_recipe)
                except Exception:  # noqa: BLE001 - unreadable marker keeps original error
                    refused = False
                halves = resplit_window(window, segments) if refused else None
                if halves is not None:
                    pending[:0] = list(halves)
                    due += len(halves) - 1
                    stats.quality("moments-split-resplit")
                    continue
                work.defer("errored")
                stats.errors.append(f"{uid}: moment extraction deferred ({exc})")
                stats.defer("llm-error", sample=uid)
                return True
            if not chapters and not str(payload.get("episode_summary") or "").strip():
                error = ValueError("chapterless split part has no episode_summary")
                try:
                    discard_completed_result(ctx.storage, part_recipe, outcome, error=error)
                except Exception as cleanup_exc:  # noqa: BLE001 - cleanup must not abort the feed.
                    stats.errors.append(
                        f"{uid}: moment extraction deferred (discard failed: {cleanup_exc})"
                    )
                ep.moments_llm_call_attempts.append(
                    {
                        "purpose": "r6-moments",
                        "status": "rejected",
                        "reason": "episode-summary-missing",
                        "provider_model": model,
                        "returned": _moments_returned_counts(payload, set()),
                        "recipe_hash": part_recipe,
                        "split": MOMENTS_SPLIT_VERSION,
                    }
                )
                work.defer("errored")
                stats.quality("episode-summary-missing")
                return True
            required = {str(row.get("chapter_id")) for row in chapters[window.first : window.last]}
            summary_by_chapter = {
                str(row.get("chapter_id")): row
                for row in payload.get("summary_points", [])
                if isinstance(row, dict)
            }
            owned_ids = {str(row.get("chapter_id")) for row in chapters}
            if required and not required <= set(summary_by_chapter):
                ep.moments_llm_call_attempts.append(
                    {
                        "purpose": "r6-moments",
                        "status": "rejected",
                        "reason": "summary-chapter-coverage",
                        "provider_model": model,
                        "returned": _moments_returned_counts(payload, required),
                        "missing_chapters": sorted(required - set(summary_by_chapter))[:25],
                        "recipe_hash": part_recipe,
                        "split": MOMENTS_SPLIT_VERSION,
                    }
                )
                work.defer("errored")
                stats.quality("summary-chapter-coverage")
                return True
            points = part_summary_points(payload, owned_ids=owned_ids, model=model)
            quotes: list[dict[str, Any]] = []
            for raw_candidate in payload.get("pull_quotes", []):
                if not isinstance(raw_candidate, dict):
                    continue
                candidate = normalize_quote_candidate(
                    raw_candidate,
                    episode_uid=uid,
                    provider_model=model,
                    recipe=part_recipe,
                    meeting_family=family,
                    transcript_segments=segments,
                    transcript_words=words,
                )
                if candidate:
                    quotes.append(candidate)
            decisions = tuple(
                normalized
                for row in payload.get("decisions", [])
                if isinstance(row, dict)
                if (
                    normalized := normalize_decision_candidate(
                        row,
                        provider_model=model,
                        transcript_segments=segments,
                        transcript_words=words,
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
                    recipe_hash=part_recipe,
                    model=model,
                )
            )
        if len(answers) != due:
            work.defer("errored")
            stats.defer("llm-error", sample=uid)
            return True
        chapter_order = [str(row.get("chapter_id")) for row in chapters]
        summary_points = merge_summary_points(
            answers,
            chapter_order=chapter_order,
            chapter_segment_bounds=chapter_segment_bounds(chapters, segments),
        )
        if {row["chapter_id"] for row in summary_points} != set(chapter_order):
            merged_recipe = merge_recipe_hash(
                part_hashes=part_hashes,
                kind="merged",
                prompt_version=MOMENTS_PROMPT_VERSION,
            )
            ep.moments_llm_recipe_hash = merged_recipe
            ep.moments_llm_call_attempts.append(
                {
                    "purpose": "r6-moments",
                    "status": "rejected",
                    "reason": "summary-chapter-coverage",
                    "recipe_hash": merged_recipe,
                    "split": MOMENTS_SPLIT_VERSION,
                }
            )
            work.defer("errored")
            stats.quality("summary-chapter-coverage")
            return True
        deduped = dedupe_pull_quotes(
            [quote for answer in answers for quote in answer.pull_quotes], segments
        )
        decisions = merge_decisions(answers, segments)
        summary_merge_rows = summary_points
        if not chapter_order:
            summary_merge_rows = [
                {
                    "chapter_id": None,
                    "text": str(answer.payload.get("episode_summary") or "").strip(),
                    "confidence": 0.0,
                }
                for answer in answers
            ]
        # Merge call 1: final episode summary over the per-part summaries.
        summary_model, summary_text = self._moments_merge_call(
            work=work,
            ctx=ctx,
            stats=stats,
            uid=uid,
            recipe=merge_recipe_hash(
                part_hashes=part_hashes,
                kind="summary-merge",
                prompt_version=SUMMARY_MERGE_PROMPT_VERSION,
            ),
            messages=build_summary_merge_messages(
                part_summaries=summary_merge_rows, agenda_text=agenda_text
            ),
            contract=SUMMARY_MERGE_CONTRACT,
            output_budget=SUMMARY_MERGE_OUTPUT_BUDGET,
        )
        if summary_text is None:
            return True
        # Merge call 2: global ranking over all deduplicated candidates.
        ranking_model, ranked_ids = self._moments_merge_call(
            work=work,
            ctx=ctx,
            stats=stats,
            uid=uid,
            recipe=merge_recipe_hash(
                part_hashes=part_hashes,
                kind="quote-ranking",
                prompt_version=RANKING_PROMPT_VERSION,
            ),
            messages=build_ranking_messages(deduped),
            contract=RANKING_CONTRACT,
            output_budget=RANKING_MERGE_OUTPUT_BUDGET,
            field="ranked_quote_ids",
        )
        if ranked_ids is None:
            return True
        try:
            final_quotes = apply_ranking(ranked_ids, deduped)
        except ValueError as exc:
            work.defer("errored")
            stats.errors.append(f"{uid}: moment ranking merge deferred ({exc})")
            stats.defer("llm-error", sample=uid)
            stats.quality("moments-split-ranking-invalid")
            return True
        merged_recipe = merge_recipe_hash(
            part_hashes=part_hashes,
            kind="merged",
            prompt_version=MOMENTS_PROMPT_VERSION,
        )
        ep.moment_summary_candidates = [dict(row) for row in summary_points]
        ep.moment_episode_summary = _episode_summary_record(
            summary_text, model=summary_model, recipe=merged_recipe, source="split-merge"
        )
        from citypods.moments import carry_manual_controls

        ep.moment_pullquote_candidates = carry_manual_controls(
            ep.moment_pullquote_candidates, final_quotes
        )
        ep.moment_decision_candidates = decisions
        ep.moments_llm_recipe_hash = merged_recipe
        ep.moments_llm_call_attempts.append(
            {
                "purpose": "r6-moments",
                "status": "completed",
                "provider_model": summary_model,
                "recipe_hash": merged_recipe,
                "split": MOMENTS_SPLIT_VERSION,
                "part_recipes": part_hashes,
                "summary_recipe": merge_recipe_hash(
                    part_hashes=part_hashes,
                    kind="summary-merge",
                    prompt_version=SUMMARY_MERGE_PROMPT_VERSION,
                ),
                "ranking_recipe": merge_recipe_hash(
                    part_hashes=part_hashes,
                    kind="quote-ranking",
                    prompt_version=RANKING_PROMPT_VERSION,
                ),
                "episode_summary": summary_text,
                "candidate_count": len(final_quotes),
                "calibration_cells": [candidate_matrix_key(row) for row in final_quotes],
                # Summed over the parts, before the code merge and the ranking drop anything.
                "returned": _sum_counts(
                    _moments_returned_counts(answer.payload, set(chapter_order))
                    for answer in answers
                ),
                "kept": {
                    "summary_points": len(summary_points),
                    "pull_quotes": len(final_quotes),
                    "decisions": len(decisions),
                    "episode_summary_chars": len(summary_text or ""),
                },
            }
        )
        work.consumed()
        stats.ran += 1
        return True

    def _moments_merge_call(
        self,
        *,
        work,
        ctx,
        stats,
        uid,
        recipe,
        messages,
        contract,
        output_budget,
        field="summary_text",
        retry=0,
    ):
        """Submit one merge call. Returns (model, value) or (None, None) on failure.

        A summary merge whose answer fails validation (over the 3,000-character limit, or not
        JSON) is retried ``SUMMARY_MERGE_RETRY_LIMIT`` times with a stricter note and a
        derived recipe hash, so the terminal failure of the first recipe is not re-read.
        """
        from citypods.compute.base import InferenceJob, JobHandle, JobResult
        from citypods.compute.llm_policy import LLMRequestPolicy, estimate_tokens
        from citypods.moments import select_moment_models
        from citypods.moments_split import merge_call_payload

        input_tokens = estimate_tokens(messages)
        allowed_models, backup_models = select_moment_models(input_tokens)
        admission = _admit_r6_dispatch(ctx, stats, recipe, uid)
        if admission in {"pending", "cap", "exhausted"}:
            work.defer("queued" if admission == "pending" else "policy_held")
            return None, None
        inputs: dict[str, Any] = {
            "messages": messages,
            "structured_output": contract,
            "max_tokens": output_budget,
            "max_tokens_mode": "route_max",
            "packet": {"items": 1},
            "llm_policy": LLMRequestPolicy(
                allowed_models=allowed_models,
                backup_models=backup_models,
                backup_after_attempts=2,
                allow_paid=False,
                purpose="r6-moments",
                queue_only=True,
                timeout_class="long",
            ),
        }
        try:
            outcome = work.backend(ctx.moment_backend).run_inference(
                InferenceJob(
                    task="moment-extraction",
                    inputs=inputs,
                    recipe_hash=recipe,
                )
            )
            if isinstance(outcome, JobHandle):
                stats.defer("llm-pending", sample=uid)
                return None, None
            if not isinstance(outcome, JobResult):
                raise ValueError("moment backend returned an invalid result")
            payload = merge_call_payload(outcome.output, contract)
            model = str(outcome.model or allowed_models[0])
            value = payload.get(field)
            if field == "summary_text" and not str(value or "").strip():
                raise ValueError("summary merge returned empty text")
            if field == "ranked_quote_ids" and not isinstance(value, list):
                raise ValueError("ranking merge returned no id list")
            return model, value
        except Exception as exc:  # noqa: BLE001 - a failed merge fails the episode work.
            from citypods.compute.llm import LLMStructuredOutputError
            from citypods.moments_split import (
                SUMMARY_MERGE_CONTRACT,
                SUMMARY_MERGE_RETRY_LIMIT,
                build_summary_merge_retry_messages,
            )

            if (
                contract == SUMMARY_MERGE_CONTRACT
                and retry < SUMMARY_MERGE_RETRY_LIMIT
                and isinstance(exc, LLMStructuredOutputError | ValueError)
            ):
                retry_recipe = hashlib.sha256(f"{recipe}:retry{retry + 1}".encode()).hexdigest()[
                    :24
                ]
                return self._moments_merge_call(
                    work=work,
                    ctx=ctx,
                    stats=stats,
                    uid=uid,
                    recipe=retry_recipe,
                    messages=build_summary_merge_retry_messages(messages),
                    contract=contract,
                    output_budget=output_budget,
                    field=field,
                    retry=retry + 1,
                )
            work.defer("errored")
            stats.errors.append(f"{uid}: moment merge deferred ({exc})")
            stats.defer("llm-error", sample=uid)
            return None, None


def _ffprobe_binary(ctx: StageContext) -> str:
    binary = str(getattr(ctx.ffmpeg, "binary", "ffmpeg"))
    path = Path(binary)
    return str(path.with_name("ffprobe")) if path.name == "ffmpeg" else "ffprobe"


def _moment_source(
    provider, city: City, ep: Episode, candidate: dict[str, Any]
) -> tuple[str, str] | None:
    """Resolve the exact source media used by a served quote, never the provider page URL."""
    from citypods.clips import _clip_timeline

    source_id = ep.sources[0].id if ep.sources else "s0"
    if ep.timeline is not None:
        _timeline, cuts = _clip_timeline(
            ep.timeline, float(candidate.get("start") or 0), float(candidate.get("end") or 0)
        )
        if len(cuts) != 1:
            return None
        source_id = cuts[0][0]
    if ep.sources and len(ep.sources) > 1:
        source = next((item for item in ep.sources if item.id == source_id), None)
        if source is None:
            return None
        return source.ref, f"{source.id}:{source.ref}"
    resolved = provider.resolve_media_url(ep, city.source)
    identity = ep.sources[0].ref if ep.sources else ep.video_url
    return resolved, f"{source_id}:{identity}"


def _admit_r6_dispatch(ctx: StageContext, stats: StageStats, recipe_hash: str, sample: str) -> str:
    """Reserve the shared R6 budget only for a genuinely new queue admission."""
    from citypods.compute.base import JobHandle, JobResult
    from citypods.compute.llm_deferred import (
        discard_legacy_moments_request,
        look_up_deferred,
        needs_moments_replan,
        terminal_failure_budget_exhausted,
    )

    existing = look_up_deferred(ctx.storage, recipe_hash)
    replan = isinstance(existing, JobHandle) and needs_moments_replan(existing)
    if isinstance(existing, JobHandle) and not replan:
        stats.defer("llm-pending", sample=sample)
        return "pending"
    if isinstance(existing, JobResult):
        return "cached"
    if terminal_failure_budget_exhausted(ctx.storage, recipe_hash):
        stats.defer("llm-retry-exhausted", sample=sample)
        return "exhausted"
    with ctx.moment_dispatch_lock:
        if (
            ctx.moment_max_dispatches is not None
            and ctx.moment_dispatches >= ctx.moment_max_dispatches
        ):
            stats.defer("rollout-dispatch-cap", sample=sample)
            return "cap"
        ctx.moment_dispatches += 1
    if replan:
        try:
            removed = discard_legacy_moments_request(ctx.storage, existing)
        except Exception:  # noqa: BLE001 - unavailable state must not trigger a new submission.
            with ctx.moment_dispatch_lock:
                ctx.moment_dispatches -= 1
            stats.defer("llm-replan-unavailable", sample=sample)
            return "pending"
        if not removed:
            with ctx.moment_dispatch_lock:
                ctx.moment_dispatches -= 1
            stats.defer("llm-pending", sample=sample)
            return "pending"
        stats.quality("legacy-request-replanned")
    return "admitted"


# Seconds one pending-packet record read may take before it is reported unavailable. The records
# are small JSON objects that normally read in a third of a second; the default client would wait
# 60 s per socket read and retry several times, so a stalled connection cost minutes per record.
JUDGE_RECORD_READ_SECONDS = 30


class JudgeStage(LLMProducerStage):
    """Shadow judging of tag and moment candidates by JEV plus one sibling (review/53 PR3).

    Reads persisted candidates and writes only the episode's own ``judging`` block (per subject:
    judgments, pending recipe pointers, unbuildable tiers); candidates, display, admission and
    publication are never touched. The judge lane runs it once across every source
    (``process_sources``), so planning and the shared run caps go to the newest episodes overall
    and packets span sources; ``process`` is the single-source form.
    """

    name = "judge"
    version = "1"
    PURPOSES = ("judge:anchor", "judge:sibling", "judge:adjudicator")

    @staticmethod
    def _dry_run() -> bool:
        # The judge workflow's dry_run input: plan and pack every packet, submit nothing. It runs
        # even while `judging.enabled` is false, so PR4 can rehearse before turning judging on.
        return os.environ.get("CITYPODS_JUDGE_DRY_RUN") == "1"

    def _enabled(self, ctx) -> bool:
        if self._dry_run():
            return True
        config = ctx.judging_config or {}
        return bool(config.get("enabled")) and ctx.judge_backend is not None

    def telemetry_purposes(self, ctx):
        return self.PURPOSES if self._enabled(ctx) else ()

    def _tasks(self, ctx):
        from citypods.judging.tasks import task

        configured = (ctx.judging_config or {}).get("tasks") or {}
        return [task(name) for name in sorted(configured) if isinstance(configured[name], dict)]

    def work_items(self, city, episodes, ctx):
        if not self._enabled(ctx):
            return
        tasks = self._tasks(ctx)
        for ep in episodes:
            uid = ep.uid or ep.guid
            if not uid or not any(spec.subjects(ep) for spec in tasks):
                continue
            # The same question the stage's dirtiness check asks (`judge_episode_dirty`), so the
            # census cannot call an episode `ready` that no pass will ever visit. It used to call
            # every episode with candidates ready for all three roles: ~16,200 per role against
            # ~900 episodes with real work. Every tier but a tag's matched spans needs a
            # transcript, so an episode without one is waiting on it, not ready.
            if not ep.transcript_key:
                state = "blocked"
            elif judge_episode_dirty(ep, ctx.judging_config, ctx.judge_audit_rows):
                state = "ready"
            else:
                state = "reused"
            for purpose in self.PURPOSES:
                yield purpose, uid, state

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        return self.process_sources([(city, episodes)], ctx)

    def process_sources(
        self, sources: Sequence[tuple[City, list[Episode]]], ctx: StageContext
    ) -> StageStats:
        """Judge every source's episodes in one pass, newest first across all of them.

        One source at a time let the first sources alphabetically spend the whole run's caps (the
        capped PR4 dry run: Addison's zoning board took all 166 sibling packets)."""
        stats = StageStats(self.name)
        for city, city_episodes in sources:
            self.census(city, city_episodes, ctx)
        episodes = [ep for _city, city_episodes in sources for ep in city_episodes]
        if not self._enabled(ctx) or ctx.storage is None:
            return stats
        from citypods.compute.llm_deferred import content_refused, look_up_deferred, needs_split
        from citypods.compute.llm_lanes import lane_for, load_families
        from citypods.judging import runner
        from citypods.judging.probes import load_probes
        from citypods.judging.tasks import EpisodeTexts
        from citypods.judging.texts import build_episode_texts, tag_definitions

        definitions = tag_definitions()
        transcript_read_metrics: collections.Counter = collections.Counter()
        cdn_session = None

        def build_texts_for(ep: Episode, *, prefer_cdn: bool) -> EpisodeTexts:
            try:
                raw = (
                    _read_judge_transcript_bytes(
                        storage,
                        ep.transcript_key or "",
                        cdn_session,
                        transcript_read_metrics,
                        prefer_cdn=prefer_cdn,
                    )
                    if ep.transcript_key
                    else None
                )
            except StorageReadUnavailable as exc:
                # A transient B2/R2 outage after retries: skip this episode for the pass instead
                # of aborting the lane (the first PR4 dry run died here on one transcript).
                print(
                    f"[judge] texts-unavailable uid={ep.uid or ep.guid} "
                    f"key={ep.transcript_key!r} error={exc}",
                    flush=True,
                )
                raise runner.TextsUnavailable(str(exc)) from exc
            return build_episode_texts(ep, raw, definitions)

        def texts_for(ep: Episode) -> EpisodeTexts:
            return build_texts_for(ep, prefer_cdn=True)

        def texts_for_origin(ep: Episode) -> EpisodeTexts:
            return build_texts_for(ep, prefer_cdn=False)

        backend = ctx.judge_backend
        storage = getattr(getattr(backend, "_backend", backend), "storage", None) or ctx.storage
        cdn_enabled = _judge_storage_uses_b2_cdn(storage)
        if cdn_enabled:
            from citypods.http import make_session

            cdn_session = make_session()
        dry_run = self._dry_run() or backend is None
        uids = {ep.uid or ep.guid for ep in episodes if ep.uid or ep.guid}

        def submit(packet, job):
            first = packet.items[0].subjects[0].episode_uid
            identity = first if first in uids else next(iter(uids))
            work = ctx.llm_work.item(packet.purpose, identity, producer=self.name)
            return work.backend(backend).run_inference(job)

        anchor = lane_for("judge:anchor")
        sibling = lane_for("judge:sibling")
        # Size anchor packets with the Worker's own input ratio for the anchor's route (None when
        # it cannot be read: the packer then assumes the unmeasured default and errs small).
        from citypods.compute.llm import (
            dispatch_v2_learned_input_ratio,
            dispatch_v2_model_headroom,
            dispatch_v2_pack_limits,
        )
        from citypods.judging.backends import (
            ANCHOR_BACKENDS,
            CHAT_JUDGE_OUTPUT_RESERVATION,
            anchor_backend_class,
        )

        anchor_backend = anchor_backend_class(anchor.primary_model)
        anchor_ratio = dispatch_v2_learned_input_ratio(
            anchor_backend.route_id, "judge", backend=getattr(backend, "_backend", backend)
        )
        anchor_pack_details = dispatch_v2_pack_limits(
            [anchor.primary_model],
            "judge",
            backend=getattr(backend, "_backend", backend),
            output_budget=anchor_backend.output_reservation,
        )
        anchor_details = anchor_pack_details.get(anchor.primary_model, {})
        anchor_pack_token_limit = (
            anchor_details.get("pack_ceiling_token_limit")
            if anchor_details.get("counted_admission") is True
            else None
        )
        if not isinstance(anchor_pack_token_limit, int):
            anchor_pack_token_limit = None
        print(
            f"[judge] anchor {anchor.primary_model} input ratio="
            f"{anchor_ratio if anchor_ratio else 'unread'} "
            f"packet ceiling={anchor_backend(anchor_ratio).max_total_tokens} tokens",
            flush=True,
        )
        config = ctx.judging_config or {}
        adjudicator = lane_for("judge:adjudicator") if _adjudication_enabled(config) else None
        probe_config = config.get("probes") if isinstance(config.get("probes"), Mapping) else {}
        probes_per_pass = int(probe_config.get("per_pass", 2)) if probe_config.get("enabled") else 0
        probes = (
            [p for spec in self._tasks(ctx) for p in load_probes(spec)] if probes_per_pass else []
        )
        # Which sibling takes a new subject is decided by load: packets waiting per model and the
        # Worker's usable route capacity (the cheap ?routes=1 view; empty when unreadable).
        sibling_headroom = dispatch_v2_model_headroom(
            sibling.models, backend=getattr(backend, "_backend", backend)
        )
        print(f"[judge] sibling route headroom={sibling_headroom or 'unread'}", flush=True)
        # Packet sizes follow what the Worker will admit on each model's smallest route.
        sibling_pack_details = dispatch_v2_pack_limits(
            sibling.models,
            "judge",
            backend=getattr(backend, "_backend", backend),
            output_budget=CHAT_JUDGE_OUTPUT_RESERVATION,
        )
        sibling_pack_ceilings = {
            model: info["pack_ceiling_input_estimate"]
            for model, info in sibling_pack_details.items()
            if isinstance(info.get("pack_ceiling_input_estimate"), int)
        }
        sibling_pack_token_limits = {
            model: info["pack_ceiling_token_limit"]
            for model, info in sibling_pack_details.items()
            if info.get("counted_admission") is True
            and isinstance(info.get("pack_ceiling_token_limit"), int)
        }
        print(f"[judge] sibling packing ceilings={sibling_pack_ceilings or 'unread'}", flush=True)
        print(
            f"[judge] sibling packing token limits={sibling_pack_token_limits or 'unread'}",
            flush=True,
        )
        with ctx.judge_run_caps_lock:
            ctx.judge_run_caps.setdefault("judge:anchor", anchor.max_dispatches_per_run)
            ctx.judge_run_caps.setdefault("judge:sibling", sibling.max_dispatches_per_run)
            if adjudicator is not None:
                ctx.judge_run_caps.setdefault(
                    "judge:adjudicator", adjudicator.max_dispatches_per_run
                )
        judging = runner.JudgingContext(
            tasks=self._tasks(ctx),
            anchor=anchor,
            sibling=sibling,
            families=load_families(),
            texts_for=texts_for,
            texts_for_origin=texts_for_origin if cdn_enabled else None,
            look_up=lambda recipe: look_up_deferred(
                storage,
                recipe,
                deadline_at=datetime.now(UTC) + timedelta(seconds=JUDGE_RECORD_READ_SECONDS),
            ),
            submit=submit,
            needs_split=lambda recipe: needs_split(storage, recipe),
            content_refused=lambda recipe: content_refused(storage, recipe),
            record_valid=lambda valid: valid.write(storage),
            sibling_size_arms=_sibling_size_arms(config),
            all_tiers_sample_rate=float(config.get("all_tiers_sample_rate", 0.05)),
            stop=ctx.stop,
            run_caps=ctx.judge_run_caps,
            run_caps_lock=ctx.judge_run_caps_lock,
            later_anchor_packets=int(
                config.get("later_anchor_packets_per_run", runner.DEFAULT_LATER_ANCHOR_PACKETS)
            ),
            dry_run=dry_run,
            anchor_input_ratio=anchor_ratio,
            sibling_headroom=sibling_headroom,
            sibling_pack_ceilings=sibling_pack_ceilings,
            sibling_pack_token_limits=sibling_pack_token_limits,
            anchor_pack_token_limit=anchor_pack_token_limit,
            max_outstanding={
                f"judge:{role}": int(limit)
                for role, limit in (config.get("max_outstanding_packets") or {}).items()
                if role in ("anchor", "sibling", "adjudicator") and limit is not None
            },
            sibling_max_outstanding={
                str(model): int(limit)
                for model, limit in (config.get("max_outstanding_per_sibling") or {}).items()
                if limit is not None
            },
            adjudicator=adjudicator,
            shadow_anchors={
                str(model): int(cap)
                for model, cap in (config.get("shadow_anchors") or {}).items()
                if model in ANCHOR_BACKENDS and cap and int(cap) > 0
            },
            calibration_sample_rate=float(config.get("calibration_sample_rate", 0.03)),
            stability_sample_rate=float(config.get("stability_sample_rate", 0.02)),
            probes=probes,
            probes_per_pass=probes_per_pass,
            quote_check_reads=max(
                1, int(config.get("quote_check_reads", runner.DEFAULT_QUOTE_CHECK_READS))
            ),
            audit_rows=ctx.judge_audit_rows,
        )
        try:
            result = runner.run(episodes, judging)
        finally:
            if cdn_session is not None:
                cdn_session.close()
        result.counts.update(transcript_read_metrics)
        for key, count in sorted(result.counts.items()):
            # Restartable leftovers are deferrals (they feed the backlog trend); the rest are
            # quality/volume counters for the run log.
            if key.startswith(("run_cap", "stopped")) or key in {
                "still_pending",
                "texts_unavailable",
                "plan_stopped",
                "plan_budget_reached",
                "quote_check_deferred",
                "adjudication_plan_stopped",
                "adjudication_budget_reached",
            }:
                stats.defer("llm-pending" if key == "still_pending" else f"judge-{key}", count)
            else:
                stats.quality(f"judge-{key}", count)
        stats.ran += result.counts.get("judgments_appended", 0)
        for ep in episodes:
            uid = ep.uid or ep.guid
            if not uid:
                continue
            for purpose in self.PURPOSES:
                work = ctx.llm_work.item(purpose, uid, producer=self.name)
                if uid in result.episodes_complete:
                    work.consumed(reused=uid not in result.episodes_with_work)
                elif uid in result.episodes_with_work:
                    work.defer("queued")
        for purpose in self.PURPOSES:
            role = purpose.partition(":")[2]
            # Packet-level funnel counts the runner already computed (review/58 section 9).
            ctx.llm_work.packet_counts(
                purpose,
                {
                    "outstanding": result.counts.get(f"outstanding:{purpose}", 0),
                    "submitted": result.counts.get(f"packets:{role}", 0),
                    "run_cap_hit": result.counts.get(f"run_cap:{purpose}", 0),
                    "run_cap_outstanding": result.counts.get(f"run_cap_outstanding:{purpose}", 0),
                },
            )
        label = (
            getattr(sources[0][0], "slug", "")
            if len(sources) == 1
            else f"{len(sources)} sources, {len(episodes)} episodes"
        )
        print(
            f"[judge] {label}: " + " ".join(f"{k}={v}" for k, v in sorted(result.counts.items())),
            flush=True,
        )
        return stats


class MomentAdmissionStage:
    """Apply a maintainer's explicit decisions to candidates; the rest stay hidden shadows."""

    name = "moment-admission"
    version = "1"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods.moments import apply_admission, parse_transcript_segments, quote_safety_gate
        from citypods.video_clips import technical_video_gate

        stats = StageStats(self.name)
        if ctx.storage is None:
            return stats
        for ep in episodes:
            if ctx.stop is not None and ctx.stop():
                stats.defer("stop")
                continue
            raw = _read_storage_bytes(ctx.storage, ep.transcript_key or "")
            segments = parse_transcript_segments(raw or b"", ep.transcript_format or "vtt")
            updated: list[dict[str, Any]] = []
            for candidate in ep.moment_pullquote_candidates:
                if not isinstance(candidate, dict):
                    continue
                # Apply manual controls before resolving media: an explicit served range may map
                # to a different source cut, and must be what both the safety gate and renderer use.
                prepared = apply_admission(candidate, technical_gate=False)
                try:
                    source = _moment_source(provider, city, ep, prepared)
                except Exception:  # noqa: BLE001 - unresolved provider media is text-only.
                    source = None
                gate = False
                if source:
                    cache_key = source[1]
                    with ctx.moment_video_gate_lock:
                        cached = ctx.moment_video_gate_cache.get(cache_key)
                    if cached is None:
                        cached = technical_video_gate(
                            source[0],
                            probe_binary=_ffprobe_binary(ctx),
                            captions_available=bool(segments),
                            withheld=bool(
                                ep.media_availability and ep.media_availability.is_withheld()
                            ),
                        )
                        with ctx.moment_video_gate_lock:
                            ctx.moment_video_gate_cache[cache_key] = cached
                    gate = cached
                admitted = apply_admission(prepared, technical_gate=gate)
                if admitted.get("admission") == "admitted" and not quote_safety_gate(
                    admitted, segments
                ):
                    admitted.update(
                        {
                            "admission": "admitted_text_only",
                            "display": True,
                            "admission_reason": "timing-override-gate",
                        }
                    )
                updated.append(admitted)
            ep.moment_pullquote_candidates = updated
            if updated:
                stats.ran += 1
        return stats


class ResourcesStage:
    """review/64 (GH#2250): deterministic Tier 0 resource links, SHADOW mode (PR 4).

    Runs only when ``resource_links.enabled`` is true (it is never registered otherwise). Finds
    statute/code cites in the transcript, resolves them with the closed resolver table, verifies
    each
    URL live (``resource_verify.verify``: every redirect hop re-validated, soft-404 content check),
    then writes the full ledger to a content-addressed sidecar and the admitted rows to
    ``ep.resource_links_verified``. It renders nothing (PR 5) and never touches ``ep.links``.
    Feed-only: no audio bytes, no recipe/pipeline hash of any other stage. Network work is
    ``stop()``-gated; a deferred fetch leaves the recipe hash unset so the next run retries.
    """

    name = "resources"
    version = "1"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from datetime import UTC
        from datetime import datetime as _dt

        from citypods import resource_links as rl
        from citypods import resource_verify as rv
        from citypods.moments import parse_transcript_segments

        stats = StageStats(self.name)
        cfg = ctx.resource_links_config or {}
        if not rl.resource_links_enabled({"resource_links": cfg}) or ctx.storage is None:
            return stats
        if ctx.dry_run:
            return stats
        families = {str(f) for f in cfg.get("rollout_meeting_families") or []}
        if families and str(city.extra.get("meeting_family") or "default") not in families:
            stats.quality("policy-held")
            return stats
        fetcher = ctx.resource_fetcher
        for ep in episodes:
            if not ep.transcript_key:
                stats.quality("blocked")
                continue
            recipe = rl.recipe_hash(transcript_key=ep.transcript_key, agenda_key=ep.agenda_text_url)
            if ep.resources_recipe_hash == recipe:
                stats.reused += 1
                continue
            if ctx.stop is not None and ctx.stop():
                stats.defer("stop")
                continue
            raw = _read_storage_bytes(ctx.storage, ep.transcript_key)
            segments = parse_transcript_segments(raw or b"", ep.transcript_format or "vtt")
            rows, dropped = rl.tier0_candidates(segments, rl.EpisodeContext())
            if fetcher is None:
                from citypods.resource_fetch import make_fetcher

                fetcher = ctx.resource_fetcher = make_fetcher()
            now = _dt.now(UTC)
            ledger: list[dict[str, Any]] = []
            admitted: list[dict[str, Any]] = []
            deferred = False
            for row in rows:
                entry = rl.ledger_entry(row)
                if row.admitted:
                    if ctx.stop is not None and ctx.stop():
                        deferred = True
                        stats.defer("stop")
                        break
                    cand = rl.Candidate(
                        resolver=row.resolver or "",
                        label=row.label or "",
                        url=row.candidate_url or "",
                        allowed_hosts=row.allowed_hosts,
                        verify_needle=row.verify_needle,
                    )
                    result = rv.verify(cand, fetch_once=fetcher, now=now)
                    if result.deferred:
                        deferred = True
                        stats.defer("network")
                        break
                    entry["verify"] = {
                        "ok": result.ok,
                        "reject_reason": result.reject_reason,
                        "final_url": result.final_url,
                        "verified_at": result.verified_at,
                    }
                    if result.ok:
                        admitted.append(
                            {
                                "label": row.label,
                                "url": result.final_url,
                                "category": row.category,
                                "resolver": row.resolver,
                                "t_start": row.t_start,
                                "verified_at": result.verified_at,
                                "status": "ok",
                            }
                        )
                    else:
                        entry["reject_reason"] = result.reject_reason
                ledger.append(entry)
            if deferred:
                continue  # leave the recipe hash unset: retry next run (deferred != failed)
            sidecar_key = f"resources/{recipe}.json"
            import json as _json
            import tempfile as _tmp

            payload = _json.dumps(
                {
                    "recipe_hash": recipe,
                    "pipeline": rl.RESOURCES_PIPELINE_VERSION,
                    "ungrounded_dropped": dropped,
                    "rows": ledger,
                },
                indent=1,
                sort_keys=True,
            )
            with _tmp.TemporaryDirectory() as t:
                path = Path(t) / "ledger.json"
                path.write_text(payload)
                ctx.storage.put_file(sidecar_key, path, "application/json")
            ep.resource_links_verified = admitted[: rl.MAX_ROWS]
            ep.resources_recipe_hash = recipe
            ep.resources_sidecar_key = sidecar_key
            stats.ran += 1
        return stats


class VideoClipsStage:
    """Materialize the highest-ranked admitted R6 quote as a social video."""

    name = "video-clips"
    version = "2"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods.moments import parse_transcript_segments, parse_words_sidecar
        from citypods.video_clips import render_video_clip

        stats = StageStats(self.name)
        if ctx.storage is None or ctx.dry_run:
            return stats
        for ep in episodes:
            if ctx.stop is not None and ctx.stop():
                stats.defer("stop")
                continue
            admitted = [
                candidate
                for candidate in ep.moment_pullquote_candidates
                if isinstance(candidate, dict) and candidate.get("admission") == "admitted"
            ]
            if not admitted:
                continue
            selected = max(
                admitted,
                key=lambda candidate: (
                    float(candidate.get("quality_score") or 0),
                    float(candidate.get("start") or 0),
                ),
            )
            raw = _read_storage_bytes(ctx.storage, ep.transcript_key or "")
            segments = parse_transcript_segments(raw or b"", ep.transcript_format or "vtt")
            # Word timing bounds the captions to speech inside the clip window.
            words = parse_words_sidecar(
                _read_storage_bytes(ctx.storage, ep.transcript_words_key or "")
            )
            try:
                source = _moment_source(provider, city, ep, selected)
            except Exception:  # noqa: BLE001 - provider resolution is a text-only failure.
                source = None
            if source is None:
                clip = {"status": "video-unavailable", "reason": "source-timeline"}
            else:
                clip = render_video_clip(
                    ep,
                    selected,
                    source_url=source[0],
                    source_identity=source[1],
                    binary=str(getattr(ctx.ffmpeg, "binary", "ffmpeg")),
                    probe_binary=_ffprobe_binary(ctx),
                    storage=ctx.storage,
                    segments=segments,
                    timeline_version=(
                        timeline_digest(ep.timeline, ep.sources) if ep.timeline else "identity"
                    ),
                    crop_anchor=selected.get("crop_anchor"),
                    caption_override=selected.get("caption"),
                    profile=str(selected.get("output_profile") or "vertical-9x16-square-pane-v1"),
                    words=words,
                )
            if clip.get("status") == "ready":
                ep.moment_video_clip = {
                    **clip,
                    "candidate_id": selected.get("candidate_id"),
                    "served_start": selected.get("start"),
                    "served_end": selected.get("end"),
                }
            elif (ep.moment_video_clip or {}).get("key"):
                ep.moment_video_clip = {
                    **ep.moment_video_clip,
                    "last_error": clip.get("reason"),
                    "last_error_candidate_id": selected.get("candidate_id"),
                }
            else:
                ep.moment_video_clip = {
                    **clip,
                    "candidate_id": selected.get("candidate_id"),
                    "served_start": selected.get("start"),
                    "served_end": selected.get("end"),
                }
            if clip.get("status") == "ready":
                stats.ran += 1
            else:
                stats.quality(clip.get("reason") or "video-unavailable")
        return stats


SLIDES_MAX_ATTEMPTS = 3


def slides_eligible(ep: Episode) -> bool:
    """Whether the slides lane should look at ``ep``: published media with a video source."""
    availability = ep.media_availability
    if availability is not None and availability.is_withheld():
        return False
    return bool(ep.video_url or ep.sources)


def slides_repair_pending(ep: Episode) -> bool:
    """Whether the audio lane deferred this ready slides block for missing stored JPEGs."""
    from citypods.slides import slides_repair_token

    slides = ep.slides if isinstance(ep.slides, dict) else {}
    if slides.get("status") != "ready":
        return False
    embedded = ep.embedded_audio if isinstance(ep.embedded_audio, dict) else {}
    marker = embedded.get("art_unavailable")
    if not isinstance(marker, dict):
        return False
    repair = slides.get("repair") if isinstance(slides.get("repair"), dict) else {}
    if int(repair.get("attempts") or 0) >= SLIDES_MAX_ATTEMPTS:
        return False
    token = marker.get("slides_token")
    return isinstance(token, str) and bool(token) and token == slides_repair_token(ep)


# Guards the lazy creation of ``ctx.slides_budget`` so concurrent workers share one run budget.
_SLIDES_BUDGET_LOCK = threading.Lock()


def _slides_sources(provider, city: City, ep: Episode) -> list[tuple[str, str]]:
    """``(source_id, playable_url)`` per source, resolved like R6's ``_moment_source``."""
    if ep.sources and len(ep.sources) > 1:
        return [(source.id, source.ref) for source in ep.sources]
    source_id = ep.sources[0].id if ep.sources else "s0"
    return [(source_id, provider.resolve_media_url(ep, city.source))]


class SlidesStage:
    """review/61: detect static presentation slides in the meeting video, store one JPEG per slide
    (content-addressed under ``slides/<uid>/``) and record them in source time on ``ep.slides``.

    Feed-only: the block merges into the chapters JSON at render time (``feeds.chapters_json``)
    and never into the M4A chapter atoms, so it cannot change ``audio_spec_hash``. Runs only in the
    ``slides`` lane. Detection is restartable per episode and gated on ``ctx.stop``; the per-run
    episode and streamed-byte caps live on ``ctx.slides_budget``."""

    name = "slides"
    version = "1"

    def __init__(
        self, run: Callable[..., Any] | None = None, stream_run: Callable[..., Any] | None = None
    ) -> None:
        import subprocess

        self._custom_run = run is not None
        self._run = run or subprocess.run
        self._stream_run = stream_run

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods import slides as sl

        stats = StageStats(self.name)
        if ctx.storage is None or ctx.dry_run:
            return stats
        try:
            config = sl.effective_config(ctx.slides_config, city.extra.get("slides"))
        except sl.SlidesConfigError as exc:
            stats.errors.append(f"{city.slug}: {exc}")
            return stats
        with _SLIDES_BUDGET_LOCK:
            budget = ctx.slides_budget
            if budget is None:
                # Run caps are site-wide: build them from the site block, never one city's
                # override. Created once under the lock so every worker shares the same caps.
                site_config = sl.effective_config(ctx.slides_config, None)
                budget = ctx.slides_budget = sl.SlidesRunBudget.from_config(site_config)
        for ep in episodes:
            if not config["enabled"]:
                stats.quality("city-disabled")
                continue
            if not slides_eligible(ep):
                stats.quality("ineligible")
                continue
            if ctx.stop is not None and ctx.stop():
                stats.defer("stop")
                continue
            if not budget.admit_episode():
                stats.defer("run-cap")
                continue
            if (
                ep.slides
                and ep.slides.get("status") == "failed"
                and ep.slides.get("attempts", 0) >= SLIDES_MAX_ATTEMPTS
                and not ep.slides.get("proxy_recovered")
                and ep.slides.get("reason") in {"CalledProcessError", "HTTP403"}
            ):
                ep.slides["attempts"] = 0
                ep.slides["proxy_recovered"] = True
            try:
                outcome = self._detect(provider, city, ep, ctx, config, budget)
            except Exception as exc:  # noqa: BLE001 - one episode's media must not stop the lane.
                from citypods.security import redact_subprocess_text

                detail = redact_subprocess_text(str(exc))
                if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
                    raw_stderr = getattr(exc, "stderr", None)
                    if raw_stderr:
                        stderr_tail = (
                            raw_stderr.decode("utf-8", errors="replace")
                            if isinstance(raw_stderr, bytes)
                            else str(raw_stderr)
                        ).strip()
                        if stderr_tail:
                            detail = f"{detail} stderr={stderr_tail}"
                slides_before = ep.slides if isinstance(ep.slides, dict) else {}
                if slides_before.get("status") == "ready":
                    # A repair failure must not replace the ready block that still serves the
                    # surviving slides. Keep it and the audio marker; after the attempt cap the
                    # episode stops re-running detection while the ready block stays usable.
                    repair = (
                        dict(slides_before.get("repair"))
                        if isinstance(slides_before.get("repair"), dict)
                        else {}
                    )
                    attempts = int(repair.get("attempts") or 0) + 1
                    ep.slides = {
                        **slides_before,
                        "repair": {
                            "attempts": attempts,
                            "reason": type(exc).__name__,
                            "detail": detail,
                        },
                    }
                    stats.errors.append(f"slides repair {ep.uid}: {type(exc).__name__}: {detail}")
                    continue
                attempts = int((ep.slides or {}).get("attempts") or 0) + 1
                ep.slides = {
                    "status": "failed",
                    "recipe": sl.SLIDES_RECIPE,
                    "attempts": attempts,
                    "reason": type(exc).__name__,
                }
                if attempts < SLIDES_MAX_ATTEMPTS:
                    stats.errors.append(f"slides {ep.uid}: {type(exc).__name__}: {detail}")
                else:
                    stats.quality("failed")
                continue
            if outcome == "byte-budget":
                stats.defer("byte-budget")
                continue
            stats.ran += 1
            stats.quality(str((ep.slides or {}).get("status") or "unknown"))
            stats.bytes_written += int((ep.slides or {}).get("bytes_written") or 0)
        return stats

    def _run_text(
        self,
        command: list[str],
        timeout: float,
        *,
        url: str | None = None,
        ctx: StageContext | None = None,
    ) -> str:
        try:
            completed = self._run(
                command, check=True, capture_output=True, text=True, timeout=timeout
            )
            return completed.stdout or ""
        except subprocess.CalledProcessError as exc:
            fallback = self._maybe_fallback_command(command, url, exc.stderr)
            if fallback is not None:
                worker_ok = False
                if ctx and ctx.transport_telemetry:
                    ctx.transport_telemetry.record_direct_fetch((url,), outcome="403")
                try:
                    completed = self._run(
                        fallback, check=True, capture_output=True, text=True, timeout=timeout
                    )
                    worker_ok = True
                    return completed.stdout or ""
                except subprocess.TimeoutExpired as fallback_exc:
                    self._raise_redacted_timeout(fallback_exc, command, fallback)
                except subprocess.CalledProcessError as fallback_exc:
                    self._raise_redacted_error(fallback_exc, command, fallback)
                finally:
                    if ctx and ctx.transport_telemetry:
                        ctx.transport_telemetry.record_worker_fallback(
                            (url,), outcome="success" if worker_ok else "failure"
                        )
            self._raise_redacted_error(exc, command)

    def _run_bytes(
        self,
        command: list[str],
        timeout: float,
        *,
        url: str | None = None,
        ctx: StageContext | None = None,
    ) -> bytes:
        try:
            completed = self._run(command, check=True, capture_output=True, timeout=timeout)
            return completed.stdout or b""
        except subprocess.CalledProcessError as exc:
            fallback = self._maybe_fallback_command(command, url, exc.stderr)
            if fallback is not None:
                worker_ok = False
                if ctx and ctx.transport_telemetry:
                    ctx.transport_telemetry.record_direct_fetch((url,), outcome="403")
                try:
                    completed = self._run(
                        fallback, check=True, capture_output=True, timeout=timeout
                    )
                    worker_ok = True
                    return completed.stdout or b""
                except subprocess.TimeoutExpired as fallback_exc:
                    self._raise_redacted_timeout(fallback_exc, command, fallback)
                except subprocess.CalledProcessError as fallback_exc:
                    self._raise_redacted_error(fallback_exc, command, fallback)
                finally:
                    if ctx and ctx.transport_telemetry:
                        ctx.transport_telemetry.record_worker_fallback(
                            (url,), outcome="success" if worker_ok else "failure"
                        )
            self._raise_redacted_error(exc, command)

    def _maybe_fallback_command(
        self,
        command: list[str],
        url: str | None,
        stderr: bytes | str | None,
    ) -> list[str] | None:
        if not url:
            return None
        from citypods.media import _worker_fallback_for_403

        return _worker_fallback_for_403(
            command=command,
            stderr=stderr,
            rate_limit_urls=(url,),
        )

    def _raise_redacted_error(
        self,
        exc: subprocess.CalledProcessError,
        original_cmd: list[str],
        executed_cmd: list[str] | None = None,
    ) -> None:
        from citypods.granicus_proxy import redact_worker_endpoint
        from citypods.media import _stderr_tail
        from citypods.security import redact_subprocess_command, redact_subprocess_text

        cmd_for_redaction = executed_cmd or original_cmd
        raw_stderr = _stderr_tail(exc.stderr)
        stderr_tail = redact_worker_endpoint(raw_stderr, cmd_for_redaction) if raw_stderr else ""
        err = subprocess.CalledProcessError(
            exc.returncode,
            redact_subprocess_command(original_cmd),
            output=redact_subprocess_text(exc.output),
            stderr=stderr_tail or redact_subprocess_text(exc.stderr),
        )
        err.__cause__ = None
        raise err

    def _raise_redacted_timeout(
        self,
        exc: subprocess.TimeoutExpired,
        original_cmd: list[str],
        executed_cmd: list[str] | None = None,
    ) -> None:
        from citypods.granicus_proxy import redact_worker_endpoint
        from citypods.media import _stderr_tail
        from citypods.security import redact_subprocess_command, redact_subprocess_text

        cmd_for_redaction = executed_cmd or original_cmd
        raw_stderr = _stderr_tail(exc.stderr)
        stderr_tail = redact_worker_endpoint(raw_stderr, cmd_for_redaction) if raw_stderr else ""
        err = subprocess.TimeoutExpired(
            redact_subprocess_command(original_cmd),
            exc.timeout,
            output=redact_subprocess_text(exc.output),
            stderr=stderr_tail or redact_subprocess_text(exc.stderr),
        )
        err.__cause__ = None
        raise err

    def _stream_motion(self, command: list[str], timeout: float) -> tuple[list[float], list[Any]]:
        import subprocess
        import threading

        import numpy as np

        from citypods import slides as sl

        if self._stream_run is not None:
            return self._stream_run(command, timeout)
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stderr_chunks: list[bytes] = []
        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            proc.kill()

        def _drain() -> None:
            assert proc.stderr is not None
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    break
                stderr_chunks.append(chunk)

        timer = threading.Timer(timeout, _on_timeout)
        drainer = threading.Thread(target=_drain, daemon=True)
        timer.start()
        drainer.start()
        frame_bytes = sl.MOTION_WIDTH * sl.MOTION_HEIGHT
        frames: list[Any] = []
        assert proc.stdout is not None
        try:
            while True:
                buf = proc.stdout.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                frames.append(
                    np.frombuffer(buf, dtype=np.uint8)
                    .reshape(sl.MOTION_HEIGHT, sl.MOTION_WIDTH)
                    .copy()
                )
            rc = proc.wait(timeout=max(0.1, timeout))
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            drainer.join(timeout=5.0)
            if proc.stderr is not None:
                proc.stderr.close()
        stderr_bytes = b"".join(stderr_chunks)
        if timed_out.is_set():
            self._raise_redacted_timeout(
                subprocess.TimeoutExpired(command, timeout, stderr=stderr_bytes),
                command,
            )
        if rc != 0:
            raise subprocess.CalledProcessError(rc, command, stderr=stderr_bytes)
        pts = sl.parse_showinfo_pts(stderr_bytes.decode("utf-8", errors="replace"))
        return pts, frames

    def _detect_with_pip(
        self,
        binary: str,
        url: str,
        config: dict[str, Any],
        timeout: float,
        *,
        ctx: StageContext | None = None,
    ) -> tuple[list[Any], tuple[float, float, float, float] | None, list[Any]]:
        import subprocess

        from citypods import slides as sl

        command = sl.motion_command(binary, url, config)
        try:
            pts, frames = self._stream_motion(command, timeout)
        except subprocess.CalledProcessError as exc:
            fallback = self._maybe_fallback_command(command, url, exc.stderr)
            if fallback is None:
                self._raise_redacted_error(exc, command)
            try:
                pts, frames = self._stream_motion(fallback, timeout)
                if ctx and ctx.transport_telemetry:
                    ctx.transport_telemetry.record_worker_fallback((url,), outcome="success")
            except subprocess.CalledProcessError as fb_exc:
                if ctx and ctx.transport_telemetry:
                    ctx.transport_telemetry.record_worker_fallback((url,), outcome="failure")
                self._raise_redacted_error(fb_exc, command, fallback)
        return sl.detect_freeze_and_pip(
            pts,
            frames,
            noise_db=float(config["noise_db"]),
            min_duration_seconds=float(config["min_duration_seconds"]),
        )

    def _detect(self, provider, city, ep, ctx, config, budget) -> str:
        from citypods import slides as sl
        from citypods.http import HOST_LIMITER
        from citypods.provider_leases import DISTRIBUTED_PROVIDER_LEASES

        binary = str(getattr(ctx.ffmpeg, "binary", "ffmpeg"))
        probe_binary = _ffprobe_binary(ctx)
        sources = _slides_sources(provider, city, ep)
        candidates: list[sl.Candidate] = []
        rejected: dict[str, int] = {}
        streamed = 0
        saw_video = False
        capture_limit = int(config["max_slides_per_episode"]) * 2
        captured = 0
        capped = False
        first_chapter = None
        if len(sources) == 1:
            starts = [
                float(ch["start"])
                for ch in (ep.source_chapters or ep.chapters or [])
                if isinstance(ch, dict) and ch.get("start") is not None
            ]
            first_chapter = min(starts) if starts else None
        # Probe every source first and reserve the episode's whole estimate at once, so a deferral
        # happens before any detection work and the next run does not repeat a half-done episode.
        videos = []
        for source_id, url in sources:
            # Every source, whatever its scheme: the gate rejects anything but public https.
            validate_source_url(url, resolve=True)
            with (
                HOST_LIMITER.slot(url),
                DISTRIBUTED_PROVIDER_LEASES.slots((url,), stop=ctx.stop),
            ):
                probe = sl.parse_probe(
                    self._run_text(sl.probe_command(probe_binary, url), 60, url=url, ctx=ctx)
                )
            if probe.has_video:
                videos.append((source_id, url, probe))
        if videos:
            saw_video = True
            streamed = sum(probe.estimated_bytes for _, _, probe in videos)
            if not budget.admit_bytes(streamed):
                return "byte-budget"
        for source_id, url, probe in videos:
            timeout = (probe.duration or 4 * 3600) * 1.0 + 600
            with (
                HOST_LIMITER.slot(url),
                DISTRIBUTED_PROVIDER_LEASES.slots((url,), stop=ctx.stop),
            ):
                if not self._custom_run or self._stream_run is not None:
                    full_ivs, pip_rect, pip_ivs = self._detect_with_pip(
                        binary, url, config, timeout, ctx=ctx
                    )
                else:
                    text = self._run_text(
                        sl.detect_command(binary, url, config), timeout, url=url, ctx=ctx
                    )
                    full_ivs = sl.parse_freeze_intervals(text, probe.duration)
                    pip_rect, pip_ivs = None, []
            full_ivs, trimmed = sl.edge_trim(
                full_ivs,
                duration=probe.duration,
                edge_seconds=float(config["edge_trim_seconds"]),
                first_chapter_start=first_chapter,
            )
            if trimmed:
                rejected["edge_trim"] = rejected.get("edge_trim", 0) + trimmed
            pip_ivs, pip_trimmed = sl.edge_trim(
                pip_ivs,
                duration=probe.duration,
                edge_seconds=float(config["edge_trim_seconds"]),
                first_chapter_start=first_chapter,
            )
            if pip_trimmed:
                rejected["edge_trim"] = rejected.get("edge_trim", 0) + pip_trimmed
            tagged = [(iv, None) for iv in full_ivs] + [(iv, pip_rect) for iv in pip_ivs]
            tagged.sort(key=lambda pair: pair[0].start)
            for interval, crop_rect in tagged:
                if captured >= capture_limit:
                    capped = True
                    break
                captured += 1
                with (
                    HOST_LIMITER.slot(url),
                    DISTRIBUTED_PROVIDER_LEASES.slots((url,), stop=ctx.stop),
                ):
                    frame = self._run_bytes(
                        sl.capture_command(binary, url, sl.settle_time(interval)),
                        120,
                        url=url,
                        ctx=ctx,
                    )
                image = sl.decode_png(frame)
                if image is None:
                    rejected["capture"] = rejected.get("capture", 0) + 1
                    continue
                if crop_rect is not None:
                    image = sl.crop_region(image, crop_rect)
                metrics = sl.frame_metrics(image)
                reason = sl.pixel_rejection(metrics, config)
                if reason is not None:
                    rejected[reason] = rejected.get(reason, 0) + 1
                    continue
                # Keep the small encoded JPEG, not the decoded native-resolution frame.
                data = sl.encode_slide(image, max_kb=int(config["max_image_kb"]))
                del image
                candidates.append(sl.Candidate(source_id, interval, metrics, data=data))
        kept, selection_rejects, over_cap = sl.select_slides(
            candidates,
            max_recurrence=int(config["max_recurrence"]),
            max_slides=int(config["max_slides_per_episode"]),
        )
        for reason, count in selection_rejects.items():
            rejected[reason] = rejected.get(reason, 0) + count
        items: list[dict] = []
        written = 0
        uid = ep.uid or ep.guid
        with tempfile.TemporaryDirectory() as temporary:
            for index, candidate in enumerate(kept):
                assert candidate.data is not None
                data = candidate.data
                key = sl.slide_key(uid, data)
                if not ctx.storage.exists(key):
                    path = Path(temporary) / f"{index}.jpg"
                    path.write_bytes(data)
                    url = ctx.storage.put_file(key, path, "image/jpeg")
                    written += len(data)
                else:
                    url = ctx.storage.public_url(key)
                validate_source_url(url, resolve=False)
                items.append(
                    {
                        "source_id": candidate.source_id,
                        "source_start": round(candidate.interval.start, 3),
                        "source_end": round(candidate.interval.end, 3),
                        "key": key,
                        "url": url,
                        "dhash": sl.dhash_hex(candidate.metrics.dhash),
                        "bytes": len(data),
                    }
                )
        if not saw_video:
            status = "no-video"
        else:
            status = "ready" if items else "none-found"
        ep.slides = {
            "status": status,
            "recipe": sl.SLIDES_RECIPE,
            "detect_fingerprint": hashlib.sha256(
                json.dumps(sl.detection_fingerprint(config), sort_keys=True).encode()
            ).hexdigest()[:24],
            "items": items,
            "rejected": rejected,
            "capped": bool(capped or over_cap),
            "streamed_bytes_estimate": streamed,
            "bytes_written": written,
            "detected_at": datetime.now(UTC).isoformat(),
        }
        return status


class TagsStage(LLMProducerStage):
    """Populate the versioned taxonomy from agenda titles/transcripts.

    Rules are cheap and always run. Instructor-backed LLM suggestions are dispatched and retained
    as shadow candidates; the generic calibration policy decides which candidates become visible.
    A pending dispatch or a stop signal leaves the deterministic result persisted for the next run.
    """

    name = "tags"
    version = "2"

    def telemetry_purposes(self, ctx):
        if ctx.tag_backend is None:
            return ()
        return ("topic-tags:tagger",)

    def _load_cache(self, ctx):
        """Initialize taxonomy and evaluation inputs before census or processing."""
        import yaml

        from citypods.tags import TAG_ADMISSION_POLICY, load_taxonomy

        # Load the taxonomy at most ONCE for the whole run (cached on `ctx`,
        # which is the same object across every one of this lane's per-episode process() calls --
        # see `StageContext.tag_taxonomy_cache`), not once per episode. A prior failure is cached
        # too (as an error string) so a broken taxonomy/state file reports itself on every call
        # without re-attempting the same failing local-disk read thousands of times.
        #
        # The global queue runs this across a worker thread pool sharing one `ctx`, so the whole
        # check-then-populate sequence is guarded by `tag_taxonomy_cache_lock`: without it, one
        # thread's cache writes (three separate dict assignments, not atomic as a group) could be
        # interleaved with another thread's read of a still-incomplete cache -- e.g. a second
        # thread seeing `evaluation_state` already written but `admission_policy` not yet, skipping
        # (re-)population entirely, and then KeyError-ing on the read below. Contention only matters
        # for the first handful of calls (a warm cache read is a fast, lock-guarded dict lookup).
        with ctx.tag_taxonomy_cache_lock:
            cache = ctx.tag_taxonomy_cache
            if "taxonomy_error" in cache:
                return cache
            if "taxonomy" not in cache:
                try:
                    cache["taxonomy"] = load_taxonomy(ctx.taxonomy_path)
                except (OSError, ValueError, KeyError, IndexError, yaml.YAMLError) as exc:
                    # yaml.YAMLError (parse/scan errors) is NOT a ValueError subclass, and PyYAML
                    # is documented to leak raw ValueError/KeyError/IndexError for some malformed
                    # explicit-tag scalars (e.g. `!!int nope`) instead of wrapping them in
                    # yaml.YAMLError -- both must be caught here for a genuinely corrupt
                    # taxonomy.yml to degrade gracefully (cached, reported once) rather than
                    # propagate uncaught out of every one of this run's per-episode calls.
                    cache["taxonomy_error"] = f"taxonomy unavailable: {exc}"
                    return cache
            cache.setdefault("admission_policy", TAG_ADMISSION_POLICY)

        return cache

        return cache

    def work_items(self, city, episodes, ctx):
        from citypods.chapters import episode_served_chapters
        from citypods.tags import tag_accepted_routes, tag_inputs_current

        purposes = self.telemetry_purposes(ctx)
        if not purposes:
            return
        cache = self._load_cache(ctx)
        if "taxonomy_error" in cache:
            ctx.llm_work.partial(self.name)
        taxonomy = cache.get("taxonomy")
        route = (
            f"{getattr(ctx.tag_backend, 'name', 'litellm')}:"
            f"{getattr(getattr(ctx.tag_backend, 'config', None), 'model', '')}"
        )
        accepted_routes = tag_accepted_routes(ctx.tag_backend)
        for ep in episodes:
            uid = ep.uid or ep.guid
            if not uid:
                continue
            current_inputs = False
            if taxonomy is not None:
                current_inputs = tag_inputs_current(
                    ep,
                    taxonomy,
                    llm_enabled=True,
                    llm_route=route,
                    accepted_routes=accepted_routes,
                    admission_policy=ctx.tag_taxonomy_cache.get("admission_policy", ""),
                )
            if episode_served_chapters(ep):
                yield (
                    "topic-tags:tagger",
                    uid,
                    ("reused" if current_inputs and ep.tags_llm_recipe_hash else "ready"),
                )

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:

        from citypods.chapters import episode_served_chapters
        from citypods.compute.llm import BatchingDispatchBackend
        from citypods.tags import (
            TAG_PROMPT_VERSION,
            TAGGER_PURPOSE,
            TAGGER_VERSION,
            agenda_document_context,
            apply_admission,
            candidate_id,
            chapter_tag_inputs,
            decorate_llm_candidates,
            decorate_rule_candidates,
            episode_tag_inputs,
            llm_tag_suggestions,
            merge_tag_sources,
            rollup_tags,
            rule_phrase_audit,
            tag_accepted_routes,
            tag_episode,
            tag_input_fingerprint,
            tag_inputs_current,
            tag_recipe_hash,
            visible_candidates,
        )

        stats = StageStats(self.name)
        accepted_routes = tag_accepted_routes(ctx.tag_backend)

        def remember_call_attempt(
            episode: Episode,
            *,
            purpose: str,
            recipe_hash: str,
            status: str,
            metadata: dict[str, Any] | None = None,
            model: str = "",
            reason: str = "",
        ) -> None:
            """Persist compact provenance for every actual tag/evaluator call.

            Candidate rows carry the same metadata when a call returns a candidate. This sidecar
            list covers empty, deferred, oversized, and failed calls without creating synthetic tag
            candidates that could enter calibration or public projection.
            """
            payload = dict(metadata or {})
            payload.update(
                {
                    "purpose": purpose,
                    "recipe_hash": recipe_hash,
                    "status": status,
                    "model": model or "",
                    "reason": reason,
                    "attempted_at": datetime.now(UTC).isoformat(),
                }
            )
            # Rule observations are deterministic for a recipe/scope and can be re-encountered
            # while an unrelated evaluator call is pending. Keep one such audit instead of
            # copying the same telemetry into the record on every scheduled run.
            if purpose == "topic-tags:rules" and any(
                prior.get("purpose") == purpose
                and prior.get("recipe_hash") == recipe_hash
                and prior.get("scope") == payload.get("scope")
                and prior.get("chapter_id") == payload.get("chapter_id")
                for prior in episode.tags_llm_call_attempts
                if isinstance(prior, dict)
            ):
                return
            # One model invocation is one durable event. Bound this sidecar because records are
            # restored wholesale; candidate history itself remains append-only for audit.
            payload["attempt_id"] = (
                "tag-attempt-"
                + hashlib.sha1(
                    json.dumps(payload, sort_keys=True, default=str).encode()
                ).hexdigest()[:20]
            )
            episode.tags_llm_call_attempts = [
                *episode.tags_llm_call_attempts,
                payload,
            ][-200:]

        cache = self._load_cache(ctx)
        if "taxonomy_error" in cache:
            ctx.llm_work.partial(self.name)
            stats.errors.append(cache["taxonomy_error"])
            return stats
        with ctx.tag_taxonomy_cache_lock:
            taxonomy = cache["taxonomy"]
            admission_policy = cache["admission_policy"]

        for ep in _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
        ):
            llm_route = (
                f"{getattr(ctx.tag_backend, 'name', 'litellm')}:"
                f"{getattr(getattr(ctx.tag_backend, 'config', None), 'model', '')}"
                if ctx.tag_backend is not None
                else ""
            )
            llm_enabled = ctx.tag_backend is not None
            persisted_candidates: list[dict[str, Any]] = []
            for raw_candidate in ep.llm_tag_candidates or []:
                if not isinstance(raw_candidate, dict):
                    continue
                candidate = dict(raw_candidate)
                candidate.setdefault("source_kind", "llm")
                candidate.setdefault("assessment_kind", "tagger-admission")
                candidate.setdefault(
                    "scope", "chapter" if candidate.get("chapter_id") else "episode"
                )
                candidate["candidate_id"] = str(
                    candidate.get("candidate_id") or candidate_id(candidate)
                )
                persisted_candidates.append(candidate)
            self.census(city, [ep], ctx)
            tag_work = (
                ctx.llm_work.item(TAGGER_PURPOSE, ep.uid or ep.guid, producer=self.name)
                if llm_enabled and episode_served_chapters(ep)
                else None
            )
            tag_resolved = False
            ledger_missing = bool(ep.tags or ep.chapter_tags) and not persisted_candidates
            cheap_fingerprint = tag_input_fingerprint(
                ep,
                taxonomy,
                llm_enabled=llm_enabled,
                llm_route=llm_route,
                prompt_version=TAG_PROMPT_VERSION,
                admission_policy=admission_policy,
            )
            inputs_current = tag_inputs_current(
                ep,
                taxonomy,
                llm_enabled=llm_enabled,
                llm_route=llm_route,
                accepted_routes=accepted_routes,
                prompt_version=TAG_PROMPT_VERSION,
                admission_policy=admission_policy,
            )
            # ---- In-memory triage, BEFORE any storage fetch -----------------------------------
            # Everything needed to decide what to do with this episode is already in the loaded
            # record + the storage-free `tag_input_fingerprint`. The two agenda/transcript fetches
            # below are the real cost of walking this lane's ~backlog-sized queue, so we classify
            # first and only fetch for episodes that will actually be tagged this run.
            has_chapters = bool(episode_served_chapters(ep))
            inputs_unchanged = (
                inputs_current
                and ep.tags_spec_hash is not None
                and (not has_chapters or ep.chapter_tags)
            )
            # Whether this episode still wants a *new* LLM tag is decidable purely in memory: for
            # unchanged inputs a set `tags_llm_recipe_hash` means the LLM tag is already current;
            # `None` means it never resolved (dispatched-and-deferred, quota-parked, or errored).
            llm_pending = llm_enabled and ep.tags_llm_recipe_hash is None
            if tag_work is not None and inputs_unchanged and not llm_pending:
                tag_work.consumed(reused=True)

            if inputs_unchanged and not llm_pending and not ledger_missing:
                # Fully resolved for the current inputs (or LLM disabled). Nothing to do -- skip
                # WITHOUT any storage fetch. This is the steady state for the whole catalog and has
                # to stay an in-memory O(1) check, never a storage round trip.
                if tag_work is not None:
                    tag_work.consumed(reused=True)
                stats.reused += 1
                continue

            if ctx.stop is not None and ctx.stop():
                # Wall-clock budget spent: defer everything still outstanding WITHOUT fetching
                # (untouched, retried next run) so the pass drains cheaply to its end-of-run
                # persist instead of grinding the backlog's fetches into GitHub's hard job timeout.
                if tag_work is not None:
                    tag_work.defer("stopped")
                stats.defer("tag-budget-stop", sample=ep.uid or ep.guid)
                continue

            (
                titles,
                agenda_text,
                transcript_text,
                transcript_data,
            ) = episode_tag_inputs(ep, ctx.storage, return_transcript_data=True)
            chapters = chapter_tag_inputs(ep, ctx.storage, transcript_data=transcript_data)
            chapter_fingerprint = [
                {
                    "chapter_id": item["chapter_id"],
                    "title": item["title"],
                    "start": item["start"],
                    "end": item["end"],
                    "agenda_text": item.get("agenda_text", ""),
                    "transcript_text": item.get("transcript_text", ""),
                    "transcript_segments": item.get("transcript_segments", []),
                }
                for item in chapters
            ]
            rules_hash = tag_recipe_hash(
                taxonomy,
                agenda_item_titles=titles,
                agenda_text=agenda_text,
                transcript_text=transcript_text,
                llm_enabled=False,
                chapter_inputs=chapter_fingerprint,
            )
            llm_recipe = tag_recipe_hash(
                taxonomy,
                # The initial production LLM contract is chapter-only. Chapter title, mapped
                # agenda evidence, transcript window, and timestamped segments are supplied below;
                # episode-wide/backup text remains deterministic-only context.
                agenda_item_titles="",
                agenda_text="",
                transcript_text="",
                llm_enabled=llm_enabled,
                chapter_inputs=chapter_fingerprint,
                llm_route=llm_route,
                prompt_version=TAG_PROMPT_VERSION,
            )
            projection_hash = tag_recipe_hash(
                taxonomy,
                agenda_item_titles=titles,
                agenda_text=agenda_text,
                transcript_text=transcript_text,
                llm_enabled=llm_enabled,
                chapter_inputs=chapter_fingerprint,
                llm_route=llm_route,
                prompt_version=TAG_PROMPT_VERSION,
                admission_policy=admission_policy,
            )
            if (
                ep.tags_spec_hash == projection_hash
                and (not chapters or ep.chapter_tags)
                and not ledger_missing
            ):
                # Backfill the cheap fingerprint so the pre-check above can short-circuit this
                # episode next run without the storage fetch just paid for above. Without this,
                # every episode that was already fully resolved *before* tags_input_fingerprint
                # existed (i.e. the entire pre-existing backlog on the first run after it was
                # added) hits this branch, not the pre-check, forever -- it's a terminal state
                # (tags_spec_hash already equals this run's full projection_hash) exactly like the
                # bottom-of-loop `fingerprint_after` case, just reached without a diff to persist.
                if ep.tags_input_fingerprint != cheap_fingerprint:
                    ep.tags_input_fingerprint = cheap_fingerprint
                    stats.ran += 1
                else:
                    stats.reused += 1
                continue

            def project_visible_tags(
                candidates: list[dict[str, Any]], annotations: list[dict[str, Any]]
            ) -> list[dict[str, Any]]:
                """Project the active ledger consistently after every state transition."""
                projectable = [
                    candidate
                    for candidate in candidates
                    if candidate.get("source_kind", "llm") == "rule" or candidate.get("chapter_id")
                ]
                visible = visible_candidates(projectable) if projectable else []
                episode_tags = merge_tag_sources(
                    [], [tag for tag in visible if not tag.get("chapter_id")]
                )
                for annotation in annotations:
                    annotation["tags"] = merge_tag_sources(
                        [],
                        [
                            tag
                            for tag in visible
                            if tag.get("chapter_id") == annotation["chapter_id"]
                        ],
                    )
                return rollup_tags(episode_tags, annotations, taxonomy)

            def rule_audit_for(
                tags: list[dict[str, Any]], agenda: str, transcript: str
            ) -> list[dict[str, Any]]:
                # `tag_episode(..., include_rule_metadata=True)` already scanned includes to
                # produce rule evidence. Reuse those observations and scan only excludes here.
                includes = [
                    observation
                    for tag in tags
                    for observation in tag.get("rule_audit", [])
                    if isinstance(observation, dict)
                ]
                return includes + rule_phrase_audit(agenda, transcript, taxonomy, include=False)

            rule_tags = tag_episode(
                titles + "\n" + agenda_text,
                transcript_text,
                taxonomy,
                include_rule_metadata=True,
            )
            episode_rule_audit = rule_audit_for(
                rule_tags, titles + "\n" + agenda_text, transcript_text
            )
            if episode_rule_audit:
                remember_call_attempt(
                    ep,
                    purpose="topic-tags:rules",
                    recipe_hash=rules_hash,
                    status="resolved",
                    metadata={
                        "scope": "episode",
                        "rule_audit": episode_rule_audit,
                    },
                    model=f"rule:{TAGGER_VERSION}",
                )
            chapter_annotations = []
            for chapter in chapters:
                chapter_rules = tag_episode(
                    chapter["title"] + "\n" + chapter.get("agenda_text", ""),
                    chapter.get("transcript_text", ""),
                    taxonomy,
                    include_rule_metadata=True,
                )
                chapter_rule_audit = rule_audit_for(
                    chapter_rules,
                    chapter["title"] + "\n" + chapter.get("agenda_text", ""),
                    chapter.get("transcript_text", ""),
                )
                if chapter_rule_audit:
                    remember_call_attempt(
                        ep,
                        purpose="topic-tags:rules",
                        recipe_hash=rules_hash,
                        status="resolved",
                        metadata={
                            "scope": "chapter",
                            "chapter_id": chapter["chapter_id"],
                            "rule_audit": chapter_rule_audit,
                        },
                        model=f"rule:{TAGGER_VERSION}",
                    )
                for tag in chapter_rules:
                    for evidence in tag.get("evidence", []):
                        evidence["chapter_id"] = chapter["chapter_id"]
                        if evidence.get("where") == "transcript":
                            evidence["t"] = next(
                                (
                                    round(float(segment["start"]), 3)
                                    for segment in chapter.get("transcript_segments", [])
                                    if evidence["span"].casefold() in segment["text"].casefold()
                                ),
                                None,
                            )
                chapter_annotations.append(
                    {"chapter_id": chapter["chapter_id"], "tags": chapter_rules}
                )
            rule_candidates = decorate_rule_candidates(
                rule_tags,
                episode_uid=ep.uid,
                episode_title=ep.title,
                taxonomy=taxonomy,
                recipe_hash=rules_hash,
            )
            for annotation in chapter_annotations:
                rule_candidates.extend(
                    decorate_rule_candidates(
                        annotation["tags"],
                        episode_uid=ep.uid,
                        episode_title=ep.title,
                        taxonomy=taxonomy,
                        recipe_hash=rules_hash,
                        chapter_id_value=annotation["chapter_id"],
                    )
                )
            completed_llm_recipe = ep.tags_llm_recipe_hash
            persisted_rule_candidates = [
                dict(candidate)
                for candidate in persisted_candidates
                if candidate.get("source_kind") == "rule"
            ]
            persisted_llm_candidates = [
                dict(candidate)
                for candidate in persisted_candidates
                if candidate.get("source_kind", "llm") != "rule"
            ]
            prior_by_id = {
                str(candidate.get("candidate_id")): candidate
                for candidate in persisted_rule_candidates
                if candidate.get("candidate_id")
            }
            # A deterministic match with the same recipe identity keeps the retired pre-labeler's
            # stored assessment: it is audit evidence and nothing reads it for display any more.
            for current in rule_candidates:
                prior = prior_by_id.get(str(current.get("candidate_id")))
                if prior is not None:
                    current.update({k: v for k, v in prior.items() if k.startswith("prelabeler_")})
            active_candidate_ids: set[str] = set()
            if llm_enabled:
                active_cached = [
                    candidate
                    for candidate in persisted_llm_candidates
                    if completed_llm_recipe == llm_recipe
                    # R5's LLM projection is chapter-only. Keep legacy episode-level rows in the
                    # ledger for audit/backfill, but never feed them back into public projection.
                    and candidate.get("chapter_id")
                ]
                candidate_tags = active_cached
                active_candidate_ids = {
                    str(candidate.get("candidate_id") or "") for candidate in active_cached
                }
            elif ep.llm_tag_candidates:
                # llm disabled/unavailable this run (dry run, misconfigured LLM_MODEL, ...) must
                # still validate persisted candidates against current inputs, not republish them
                # unconditionally: a taxonomy/transcript/agenda change should invalidate them even
                # though there's no live backend this run to confirm that via llm_recipe (which is
                # a materially different hash shape when llm_enabled=False). Recompute the recipe
                # the candidates were actually generated under, using THEIR OWN recorded route/
                # prompt_version rather than this run's (there may be none) -- if every other input
                # is unchanged, this reproduces completed_llm_recipe exactly; if not, it correctly
                # diverges and the stale candidates are dropped.
                cached = next(
                    (
                        candidate
                        for candidate in ep.llm_tag_candidates
                        if candidate.get("source_kind", "llm") != "rule"
                    ),
                    None,
                )
                if cached is None:
                    candidate_tags = []
                else:
                    cached_recipe = tag_recipe_hash(
                        taxonomy,
                        agenda_item_titles="",
                        agenda_text="",
                        transcript_text="",
                        llm_enabled=True,
                        chapter_inputs=chapter_fingerprint,
                        llm_route=str(cached.get("provider_model") or ""),
                        prompt_version=str(cached.get("prompt_version") or TAG_PROMPT_VERSION),
                    )
                    candidate_tags = (
                        [
                            candidate
                            for candidate in persisted_llm_candidates
                            if completed_llm_recipe == cached_recipe and candidate.get("chapter_id")
                        ]
                        if completed_llm_recipe == cached_recipe
                        else []
                    )
                    active_candidate_ids = {
                        str(candidate.get("candidate_id") or "") for candidate in candidate_tags
                    }
            else:
                candidate_tags = []
            historical_candidates = [
                {
                    **candidate,
                    "candidate_state": "historical",
                    "display": False,
                }
                for candidate in [*persisted_rule_candidates, *persisted_llm_candidates]
                if str(candidate.get("candidate_id") or "") not in active_candidate_ids
                and str(candidate.get("candidate_id") or "")
                not in {str(item.get("candidate_id") or "") for item in rule_candidates}
            ]
            candidate_tags = rule_candidates + candidate_tags
            # Visibility is a pure projection of whatever candidates are already on hand, not of
            # whether *this* run can dispatch a new LLM call: gating it on ``llm_enabled`` would
            # strip already-admitted candidates from ``ep.tags``/``ep.chapter_tags`` the moment
            # tagging is disabled or a dry run has no live backend, even though candidate_tags
            # (preserved above) is untouched.
            final_tags = project_visible_tags(candidate_tags, chapter_annotations)
            final_hash = projection_hash if completed_llm_recipe == llm_recipe else rules_hash
            if llm_enabled and completed_llm_recipe != llm_recipe and chapters:
                tag_work.defer("ready")
                if ctx.stop is not None and ctx.stop():
                    tag_work.defer("stopped")
                    stats.defer("tag-llm-stop", sample=ep.uid or ep.guid)
                    candidate_tags = rule_candidates
                    completed_llm_recipe = None
                elif ctx.tag_llm_dispatch_exhausted.is_set():
                    tag_work.defer("ingress_limited")
                    stats.defer("tag-llm-no-quota", sample=ep.uid or ep.guid)
                    # The LLM request is the only unavailable part of this episode. Keep the
                    # deterministic rules and any applicable cached candidates in the ledger and
                    # projection; only the unresolved recipe remains unset for a later run.
                    completed_llm_recipe = None
                elif not ctx.reserve_tag_dispatch():
                    tag_work.defer("ingress_limited")
                    stats.defer("tag-llm-no-quota", sample=ep.uid or ep.guid)
                    completed_llm_recipe = None
                else:
                    dispatch_settled = False
                    try:
                        # The tag lane's heartbeat prints PROGRESS's snapshot on every tick
                        # ("active work: ..."), but until now nothing in this stage ever
                        # registered with it -- a real live dispatch (which can pace/sleep inside
                        # `llm_tag_suggestions` while waiting out a per-minute quota window) was
                        # indistinguishable from a genuinely stuck run: both showed "no tracked
                        # work active" for the heartbeat's whole run. This is the one call in the
                        # tag lane actually worth tracking (network round trip + pacing waits).
                        tag_call_metadata: dict[str, Any] = {}
                        with PROGRESS.track(
                            source=city.slug,
                            uid=str(ep.uid or ep.guid),
                            phase="tag-llm-dispatch",
                        ):
                            (
                                suggestions,
                                chapter_suggestions,
                                dispatched,
                                resolved_model,
                            ) = llm_tag_suggestions(
                                tag_work.backend(ctx.tag_backend),
                                taxonomy=taxonomy,
                                agenda_item_titles="",
                                agenda_text="",
                                transcript_text="",
                                recipe_hash=llm_recipe,
                                chapter_inputs=chapters,
                                agenda_documents=agenda_document_context(ep),
                                call_metadata_out=tag_call_metadata,
                                # Non-interactive tagging: dispatch calls are unpaced on the runner
                                # and should not carry an expiring deadline to the worker queue.
                                deadline_at=None,
                            )
                        queued_dispatch = bool(
                            dispatched
                            and resolved_model not in {"payload-too-large", "quota-replan-limit"}
                            and (
                                not isinstance(ctx.tag_backend, BatchingDispatchBackend)
                                or tag_work.has_prepared_jobs()
                            )
                        )
                        ctx.settle_tag_dispatch(queued_dispatch)
                        dispatch_settled = True
                        remember_call_attempt(
                            ep,
                            purpose=TAGGER_PURPOSE,
                            recipe_hash=llm_recipe,
                            status="deferred" if dispatched else "resolved",
                            metadata=tag_call_metadata,
                            model=resolved_model or llm_route,
                            reason=(resolved_model or "") if dispatched else "",
                        )
                        if dispatched:
                            tag_work.defer(
                                "blocked"
                                if resolved_model in {"payload-too-large", "quota-replan-limit"}
                                else "queued"
                            )
                            completed_llm_recipe = None
                            if resolved_model == "payload-too-large":
                                record_oversize(
                                    lane=TAGGER_PURPOSE,
                                    reason="chapter_cannot_be_split_further",
                                    uid=str(ep.uid or ep.guid),
                                    input_tokens=tag_call_metadata.get("input_tokens_estimate"),
                                    limit=tag_call_metadata.get("route_input_context_limit"),
                                    city=city.slug,
                                    recipe_hash=llm_recipe,
                                )
                            stats.defer(
                                "tag-llm-oversized"
                                if resolved_model == "payload-too-large"
                                else "tag-llm-quota-replan-limit"
                                if resolved_model == "quota-replan-limit"
                                else "tag-llm-dispatch",
                                sample=ep.uid or ep.guid,
                            )
                        else:
                            tag_resolved = True
                            # Prefer the scheduler's actually-resolved model (a defensive read,
                            # not a load-bearing one: the policy above pins allowed_models to
                            # exactly the configured route, so the two only diverge if that
                            # pinning is ever loosened) over the precomputed llm_route, which is
                            # only known before dispatch and can't reflect a per-call selection.
                            # Same "<backend name>:<model>" shape as llm_route so calibration
                            # matrix keys and config/site_config.yml's fallback route strings
                            # keep matching either way.
                            candidate_provider_model = (
                                f"{getattr(ctx.tag_backend, 'name', 'litellm')}:{resolved_model}"
                                if resolved_model
                                else llm_route
                            )
                            chapter_candidates: list[dict[str, Any]] = []
                            for chapter in chapters:
                                chapter_candidates.extend(
                                    decorate_llm_candidates(
                                        chapter_suggestions.get(chapter["chapter_id"], []),
                                        episode_uid=ep.uid,
                                        episode_title=ep.title,
                                        provider_model=candidate_provider_model,
                                        taxonomy=taxonomy,
                                        recipe_hash=llm_recipe,
                                    )
                                )
                            # Episode-level LLM suggestions are rejected by the contract; keep the
                            # variable for compatibility with deferred/old responses, but the new
                            # rollout persists only chapter candidates alongside fresh rule rows.
                            candidate_tags = rule_candidates + chapter_candidates
                            completed_llm_recipe = llm_recipe
                            final_tags = project_visible_tags(candidate_tags, chapter_annotations)
                            final_hash = projection_hash
                    except Exception as exc:  # noqa: BLE001 — one bad model reply is item-local
                        if not dispatch_settled:
                            ctx.settle_tag_dispatch(False)
                        remember_call_attempt(
                            ep,
                            purpose=TAGGER_PURPOSE,
                            recipe_hash=llm_recipe,
                            status="error",
                            metadata=tag_call_metadata,
                            model=llm_route,
                            reason=str(exc)[:500],
                        )
                        tag_work.defer("errored")
                        stats.errors.append(f"{ep.uid or ep.guid}: LLM tagging failed: {exc}")
                        candidate_tags = rule_candidates
                        completed_llm_recipe = None
            elif llm_enabled and completed_llm_recipe != llm_recipe and not chapters:
                # A chapter-only LLM rollout has no valid subject when the chapter finder has not
                # produced usable chapters yet. Mark the empty LLM projection resolved for this
                # input so the stage does not dispatch the same empty request on every run; the
                # chapter fingerprint will invalidate it naturally when chapters arrive.
                completed_llm_recipe = llm_recipe
                final_hash = projection_hash

            # Re-project from the persisted ledger: display is a pure function of the candidates.
            final_tags = project_visible_tags(candidate_tags, chapter_annotations)

            if llm_enabled and completed_llm_recipe == llm_recipe:
                candidate_tags = [apply_admission(tag) for tag in candidate_tags]
                final_hash = projection_hash

            # Keep superseded/legacy LLM rows in the canonical append-oriented ledger. They are
            # intentionally excluded from `projectable_candidates` above and marked hidden here,
            # so recipe/chapter changes never erase audit evidence or make an old episode-level row
            # public again. Deterministic rows and the active current-recipe candidates remain the
            # live projection set.
            ledger_by_id: dict[str, dict[str, Any]] = {}
            for candidate in historical_candidates + candidate_tags:
                key = str(candidate.get("candidate_id") or "")
                if not key:
                    key = candidate_id(candidate)
                    candidate = {**candidate, "candidate_id": key}
                ledger_by_id[key] = candidate
            ledger_candidates = list(ledger_by_id.values())

            # Cache the input fingerprint whenever this run captured the current inputs -- INCLUDING
            # when the LLM dispatch is still pending (`final_hash == rules_hash`, not
            # `projection_hash`). This is the crux of the no-re-fetch redesign: the next run's
            # in-memory triage recognises the inputs as unchanged and, seeing `tags_llm_recipe_hash`
            # still `None`, decides *from memory + remaining quota* whether to re-attempt the LLM --
            # instead of re-fetching agenda/transcript text just to rediscover "still pending",
            # which is what made the entire quota-parked backlog re-fetch every single run.
            # `tags_llm_recipe_hash` (set only on a resolved LLM tag) stays the sole "LLM done"
            # signal, so caching the fingerprint here never makes a pending episode look resolved.
            fingerprint_after = cheap_fingerprint
            if (
                ep.tags != final_tags
                or ep.chapter_tags != chapter_annotations
                or ep.llm_tag_candidates != ledger_candidates
                or ep.tags_llm_recipe_hash != completed_llm_recipe
                or ep.tags_spec_hash != final_hash
                or ep.tags_input_fingerprint != fingerprint_after
            ):
                ep.tags = final_tags
                ep.chapter_tags = chapter_annotations
                ep.llm_tag_candidates = ledger_candidates
                ep.tags_llm_recipe_hash = completed_llm_recipe
                ep.tags_spec_hash = final_hash
                ep.tags_input_fingerprint = fingerprint_after
                stats.ran += 1
            else:
                stats.reused += 1
            if tag_work is not None and completed_llm_recipe == llm_recipe:
                tag_work.consumed(reused=not tag_resolved)
        return stats


def _requests_fast_yield_exit(stop: Callable[[], bool] | None) -> bool:
    return bool(stop is not None and getattr(stop, "should_exit_immediately", lambda: False)())


def _asr_configured_timeout_seconds(ctx: StageContext, duration_hours: float) -> float | None:
    configured = ctx.asr_timeout_base_seconds + max(0.0, duration_hours) * (
        ctx.asr_timeout_per_hour_seconds
    )
    if configured <= 0:
        return None
    return configured * max(1.0, ctx.asr_timeout_safety_margin)


def _asr_remaining_backstop_seconds(ctx: StageContext) -> float | None:
    if ctx.asr_deadline is None:
        return None
    return ctx.asr_deadline - time.monotonic() - ctx.asr_timeout_budget_reserve_seconds


def _asr_timeout_seconds(ctx: StageContext, duration_hours: float) -> float | None:
    timeout = _asr_configured_timeout_seconds(ctx, duration_hours)
    remaining = _asr_remaining_backstop_seconds(ctx)
    if remaining is None:
        return timeout
    if remaining <= 0:
        return 0.0
    return min(timeout, remaining) if timeout is not None else remaining


def _record_asr_timeout(ep: Episode) -> None:
    ep.transcript_timeout_attempts += 1
    ep.transcript_timeout_last_attempt = datetime.now(UTC).isoformat()


def _reset_asr_timeout_backoff(ep: Episode) -> None:
    ep.transcript_timeout_attempts = 0
    ep.transcript_timeout_last_attempt = None
    ep.transcript_invalid_words_attempts = 0
    ep.transcript_invalid_words_last_attempt = None


def _asr_default_ratio(ctx: StageContext) -> float:
    one_hour = _asr_configured_timeout_seconds(ctx, 1.0)
    return max(0.001, (one_hour if one_hour is not None else 3600.0) / 3600.0)


_ASR_RUNTIME_LOG_LOCK_GUARD = threading.Lock()
_ASR_RUNTIME_LOG_LOCKS: dict[str, threading.Lock] = {}


def _asr_runtime_log_path_lock(path: Path | None) -> threading.Lock:
    if path is None:
        return threading.Lock()
    key = str(path)
    with _ASR_RUNTIME_LOG_LOCK_GUARD:
        return _ASR_RUNTIME_LOG_LOCKS.setdefault(key, threading.Lock())


class AsrRuntimeLog:
    """Rolling ASR runtime/recording-duration ratio log persisted in state."""

    max_samples = 100

    def __init__(self, path: Path | None, *, default_ratio: float):
        self.path = path
        self.default_ratio = max(0.001, float(default_ratio))
        self._lock = threading.Lock()
        self._path_lock = _asr_runtime_log_path_lock(path)
        self._samples: collections.deque[dict[str, float | str]] = collections.deque(
            maxlen=self.max_samples
        )
        self._load()

    @staticmethod
    def _coerce_sample(sample: dict, *, fallback_id: str) -> dict[str, float | str] | None:
        transcribe_seconds = float(sample.get("transcribe_seconds", 0) or 0)
        recording_seconds = float(sample.get("recording_seconds", 0) or 0)
        if transcribe_seconds <= 0 or recording_seconds <= 0:
            return None
        finished_at = float(sample.get("finished_at", sample.get("ts", 0)) or 0)
        sample_id = str(sample.get("id") or sample.get("sample_id") or fallback_id)
        return {
            "id": sample_id,
            "finished_at": finished_at,
            "transcribe_seconds": transcribe_seconds,
            "recording_seconds": recording_seconds,
        }

    @classmethod
    def _normalize_samples(
        cls, raw: list[dict], *, max_samples: int | None = None
    ) -> list[dict[str, float | str]]:
        limit = cls.max_samples if max_samples is None else max_samples
        by_id: dict[str, tuple[int, dict[str, float | str]]] = {}
        for idx, sample in enumerate(raw):
            coerced = cls._coerce_sample(sample, fallback_id=f"legacy-{idx}")
            if coerced is None:
                continue
            by_id[str(coerced["id"])] = (idx, coerced)
        ordered = [
            sample
            for _idx, sample in sorted(
                by_id.values(),
                key=lambda item: (float(item[1].get("finished_at", 0) or 0), item[0]),
            )
        ]
        return ordered[-limit:]

    def _read_samples_from_path_unlocked(self) -> list[dict[str, float | str]]:
        if self.path is not None and self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                return self._normalize_samples(list(data.get("samples", [])))
            except Exception:  # noqa: BLE001 - corrupt telemetry should not stop ASR
                return []
        return []

    def _replace_samples(self, samples: list[dict[str, float | str]]) -> None:
        with self._lock:
            self._samples.clear()
            self._samples.extend(samples[-self.max_samples :])

    def _load(self) -> None:
        with self._path_lock:
            self._replace_samples(self._read_samples_from_path_unlocked())

    def average_ratio(self) -> float:
        with self._lock:
            ratios = [
                s["transcribe_seconds"] / s["recording_seconds"]
                for s in self._samples
                if s.get("recording_seconds", 0) > 0
            ]
        if not ratios:
            return self.default_ratio
        return max(0.001, sum(ratios) / len(ratios))

    def estimate_seconds(self, recording_seconds: float) -> float:
        return max(0.0, recording_seconds) * self.average_ratio()

    def append(self, *, transcribe_seconds: float, recording_seconds: float) -> None:
        if transcribe_seconds <= 0 or recording_seconds <= 0:
            return
        sample = {
            "id": f"{time.time_ns()}-{threading.get_ident()}",
            "finished_at": time.time(),
            "transcribe_seconds": float(transcribe_seconds),
            "recording_seconds": float(recording_seconds),
        }
        if self.path is None:
            with self._lock:
                self._samples.append(sample)
            return
        with self._path_lock:
            samples = self._read_samples_from_path_unlocked()
            samples.append(sample)
            samples = self._normalize_samples(samples)
            self._replace_samples(samples)
            self._persist_unlocked()

    def _persist_unlocked(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "samples": list(self._samples)}
        self.path.write_text(json.dumps(payload, indent=2) + "\n")


# Conservative seed for a recipe with no measured samples yet, in runtime-seconds per
# audio-second. Measured worst case across three GH Actions runner CPUs for the shipped
# sherpa-onnx/TitaNet-Small recipe was ~0.137 single-threaded (review/31 §A.4); this rounds
# up for headroom. It exists so a *cold start does not admit an unbounded first item*: that
# gap is exactly what let one pyannote episode consume an entire run's budget in run 51
# (denton-tx, 2026-09-05), and swapping engines resets every recipe's sample history, which
# would otherwise reopen the same hole on the first run after the swap.
DIARIZE_DEFAULT_RUNTIME_RATIO = 0.2


class DiarizeRuntimeLog:
    """Rolling, recipe-specific diarization runtime observations for the R7 pilot."""

    max_samples = 100

    def __init__(self, path: Path | None, *, default_ratio: float = DIARIZE_DEFAULT_RUNTIME_RATIO):
        self.path = path
        self.default_ratio = max(0.001, float(default_ratio))
        self._samples: list[dict[str, float | str]] = []
        if path is not None and path.exists():
            try:
                raw = json.loads(path.read_text())
                rows = raw.get("samples", []) if isinstance(raw, dict) else []
                self._samples = [
                    row
                    for row in rows
                    if isinstance(row, dict)
                    and isinstance(row.get("diarize_seconds"), int | float)
                    and isinstance(row.get("recording_seconds"), int | float)
                    and float(row["diarize_seconds"]) > 0
                    and float(row["recording_seconds"]) > 0
                ][-self.max_samples :]
            except (OSError, ValueError):
                self._samples = []

    def estimate_seconds(self, recording_seconds: float, *, recipe: str) -> float:
        """Estimated runtime for `recording_seconds` of audio under `recipe`.

        Falls back to `default_ratio` when this recipe has no measured samples yet, so an
        unmeasured recipe is still *bounded* rather than admitted blind. Measured samples
        replace the seed as soon as the first item under this recipe completes.
        """
        ratios = [
            float(row["diarize_seconds"]) / float(row["recording_seconds"])
            for row in self._samples
            if row.get("recipe") == recipe
        ]
        ratio = (sum(ratios) / len(ratios)) if ratios else self.default_ratio
        return max(0.0, recording_seconds) * ratio

    def has_samples_for(self, recipe: str) -> bool:
        """Whether `recipe`'s estimate is measured rather than the seeded default."""
        return any(row.get("recipe") == recipe for row in self._samples)

    def append(self, *, diarize_seconds: float, recording_seconds: float, recipe: str) -> None:
        if diarize_seconds <= 0 or recording_seconds <= 0:
            return
        self._samples.append(
            {
                "id": f"{time.time_ns()}-{threading.get_ident()}",
                "finished_at": time.time(),
                "diarize_seconds": float(diarize_seconds),
                "recording_seconds": float(recording_seconds),
                "recipe": recipe,
            }
        )
        self._samples = self._samples[-self.max_samples :]
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps({"version": 1, "samples": self._samples}, indent=2) + "\n"
            )


# Threads for a diarize worker running on its own. 2 was the measured single-job latency
# optimum on every GH Actions CPU sampled -- 3 and 4 were consistently *worse* than 2 for one
# job, and a pool of single-threaded workers beat all of them on aggregate throughput
# (review/31 §A.4), which is why this only applies when the pool is one worker wide.
_DIARIZE_SOLO_THREADS = 2
_DIARIZE_MAX_WORKERS = 8


@dataclasses.dataclass
class _DiarizeCandidate:
    """One episode that passed every cheap filter and is ready for a worker.

    Deliberately holds the timed-words *key*, not its bytes: unlike the serial loop this replaced,
    every candidate is now live at once, and a backlog is thousands of episodes deep. Retaining
    each sidecar here would trade a bounded per-item read for an unbounded whole-backlog spike.
    The bytes are re-read once the item is actually admitted.
    """

    ep: Episode
    uid: str
    spec: str
    key: str
    words_key: str
    recording_seconds: float
    # Set by `_DiarizeAdmission.claim()` when it already committed the memory reservation as
    # part of picking this candidate (the memory-aware fast path below) -- `_run_one` must not
    # reserve it a second time. Left False for the fallback path, where `claim()` deliberately
    # hands out a candidate it could *not* currently reserve and `_run_one`'s blocking
    # `reserve()` call is still what makes the worker wait for it.
    memory_reserved: bool = False
    # Set by `_DiarizeAdmission.claim()` -- the default (1 when several workers run at once) or
    # `_DIARIZE_SOLO_THREADS` (2) when this one candidate's own memory need is large enough that
    # it is effectively running with the pool's spare CPU otherwise sitting idle behind it (see
    # `claim()`'s own comment). `_run_one` reads this instead of a pool-wide constant.
    threads: int = 1
    # review/76: an engine artifact already in the private store for this audio + recipe. When set,
    # the stage joins the transcript and publishes without audio, a model or a memory reservation.
    adopt: EngineKeys | None = None
    # Where to write this run's own engine artifact after a CPU compute (None: no private store).
    engine_write: EngineKeys | None = None


def _defer_oversized_diarize(
    candidates: list[_DiarizeCandidate], ctx: StageContext, stats: StageStats
) -> list[_DiarizeCandidate]:
    """Drop meetings whose predicted peak memory exceeds the whole diarize ceiling.

    `MemoryReservation` clamps such a request so it can run alone, but the hosted runner cannot
    hold it: a 15h meeting was claimed first on every run and killed the runner each time, taking
    the rest of the run with it (review/31 §A.4). Deferred, not failed -- it is offered again if
    the ceiling or the memory model changes.
    """
    from citypods.diarize import estimate_diarize_rss_bytes

    reservation = ctx.diarize_memory_reservation
    if reservation is None:
        return candidates
    fitting: list[_DiarizeCandidate] = []
    for candidate in candidates:
        need = estimate_diarize_rss_bytes(candidate.recording_seconds)
        if need <= reservation.budget_bytes:
            fitting.append(candidate)
            continue
        stats.defer("exceeds-memory-ceiling", sample=candidate.uid)
        print(
            f"::warning title=Diarization skipped: meeting too large::uid={candidate.uid} "
            f"recording_h={candidate.recording_seconds / 3600:.1f} "
            f"need={format_bytes(need)} ceiling={format_bytes(reservation.budget_bytes)}",
            flush=True,
        )
    return fitting


class _DiarizeAdmission:
    """Deadline-aware, best-fit-decreasing admission for the diarize worker pool.

    One rule serves both goals in review/31 §A.4. Whenever a worker frees up it claims the
    **largest** pending candidate whose estimated runtime still fits before the start cutoff
    *and* whose predicted peak memory fits what is currently free:

    * Early in a run the remaining budget is large, so "largest that fits" *is* the longest
      meeting in the backlog. Long meetings get first claim on a worker while there is maximum
      runway -- otherwise they starve, because a queue of short meetings will happily fill every
      slot until nothing long can ever fit again.
    * As the budget shrinks, fewer long candidates satisfy the fits-check, so admission narrows
      to progressively shorter meetings on its own -- the soft landing, with no phase threshold
      to tune.
    * The memory check exists because claiming is otherwise blind to it: a worker that claimed a
      candidate too big for the memory currently free would simply block inside `reserve()`,
      holding that worker slot hostage while a *smaller* candidate further back in the queue --
      one that would fit the free headroom right now -- sits unclaimed, because no other worker
      is free to reach it. Observed in production (2026-09-06, denton-tx): three of four workers
      parked in `reserve()` for 20+ minutes on candidates needing 5.9-7.3GiB against ~3.8GiB
      free, while a single long meeting ran alone -- whether anything shorter was starved behind
      them depended entirely on queue order, not on whether it would have fit. `claim()` now
      scans for the longest candidate that fits *both* budgets before falling back to the
      longest that only fits the time budget (today's behavior, and still correct: if nothing
      pending fits the memory that's free right now, blocking is the only option, and one worker
      block-waiting for it is no worse than before).

    Estimates are re-read from the runtime log on every claim, so measured samples from items
    that already finished this run immediately sharpen later admission decisions.

    **Adaptive threads for a memory-dominant candidate (2026-09-07).** Observed in production
    (denton-tx): a candidate needing most of the memory budget by itself (the 15.09h outlier at
    ~9.9GiB against an ~8.7-13.7GiB ceiling, depending on the configured spike margin) leaves the
    *other* configured workers with nothing they can concurrently fit -- they sit blocked in
    `reserve()`, their CPU capacity going entirely unused, while the one running candidate uses
    only its single thread. `claim()` now gives such a candidate `_DIARIZE_SOLO_THREADS` (2)
    instead of 1 -- the same single-job latency optimum §A.4 already measured -- since the CPU
    those other workers would have used is otherwise wasted, not competed for. This is
    deliberately NOT the per-worker adaptive scheme #1496 shipped and #1507 had to revert: that
    design let *every* worker independently decide "am I running alone" and could race two
    workers into both bumping at once, oversubscribing the runner's own agent past what it could
    service (review/31 §A.4). This one is decided once, centrally, under `claim()`'s own lock,
    as a pure function of one candidate's own memory need against the fixed budget -- no worker
    ever reacts to another's live state -- and `_committed_threads` (tracked under the same lock,
    released in lockstep with the memory reservation) is a hard, real-time ceiling: a bump is
    granted only when it is *proven*, at the moment of granting, to keep the pool's total
    committed thread count at or under the runner's real vCPU count, never assumed safe from a
    static worst case.
    """

    def __init__(
        self,
        candidates: list[_DiarizeCandidate],
        *,
        ctx: StageContext,
        runtime_log: DiarizeRuntimeLog,
        recipe: str,
        default_threads: int = 1,
        max_total_threads: int | None = None,
    ):
        # Longest first: claim() can then take the first candidate that fits.
        self._pending = sorted(candidates, key=lambda item: item.recording_seconds, reverse=True)
        self._ctx = ctx
        self._runtime_log = runtime_log
        self._recipe = recipe
        self._deferred: list[tuple[_DiarizeCandidate, str]] = []
        self._lock = threading.Lock()
        self._default_threads = max(1, default_threads)
        # The real vCPU count, not the configured `workers` (which may be set higher) -- CPU
        # oversubscription is a hardware constraint, not a config one, and that mismatch is
        # exactly what #1496/#1507 got wrong.
        self._max_total_threads = max(1, max_total_threads or os.cpu_count() or 4)
        self._committed_threads = 0

    @property
    def deferred(self) -> list[tuple[_DiarizeCandidate, str]]:
        with self._lock:
            return list(self._deferred)

    def claim(self) -> _DiarizeCandidate | None:
        from citypods.diarize import estimate_diarize_rss_bytes

        with self._lock:
            if not self._pending:
                return None
            if self._ctx.stop is not None and self._ctx.stop():
                return self._drain_locked("wall-clock-budget")
            reservation = self._ctx.diarize_memory_reservation
            longest = (0.0, 0.0)
            fallback_index: int | None = None
            for index, candidate in enumerate(self._pending):
                fits, estimate, remaining = _diarize_fits_remaining_budget(
                    self._ctx, self._runtime_log, candidate.recording_seconds, self._recipe
                )
                if not fits:
                    if index == 0:
                        longest = (estimate or 0.0, remaining or 0.0)
                    continue
                if reservation is None:
                    # No memory gate configured (`memory_budget_mb: 0`) -- time budget alone
                    # decides, exactly as before this candidate ever considered memory, and
                    # there is no budget to measure "dominant" against.
                    claimed = self._pending.pop(index)
                    claimed.threads = self._default_threads
                    return claimed
                if fallback_index is None:
                    # Longest time-fitting candidate seen so far: the forward-progress fallback
                    # if nothing pending fits the memory that's free right now.
                    fallback_index = index
                need = estimate_diarize_rss_bytes(candidate.recording_seconds)
                if reservation.try_reserve(need, label=candidate.uid):
                    claimed = self._pending.pop(index)
                    claimed.memory_reserved = True
                    claimed.threads = self._choose_threads_locked(reservation, need)
                    return claimed
            if fallback_index is not None:
                # Every time-fitting candidate was too big for the memory free right now.
                # Hand out the longest one anyway (unreserved) so its worker blocks in
                # `reserve()` -- there is genuinely no smaller work available to run instead,
                # and blocking is what lets it start the moment another job frees enough.
                claimed = self._pending.pop(fallback_index)
                need = estimate_diarize_rss_bytes(claimed.recording_seconds)
                claimed.threads = self._choose_threads_locked(reservation, need)
                return claimed
            # Nothing fits the *time* budget at all, and the remaining budget only shrinks from
            # here, so nothing ever will: defer the whole tail now rather than re-checking it
            # per freed worker.
            print(
                f"[enrich] diarize admission closed: {len(self._pending)} candidate(s) do not fit "
                f"(largest estimate_s={longest[0]:.1f} remaining_s={longest[1]:.1f})",
                flush=True,
            )
            return self._drain_locked("runtime-budget")

    def _choose_threads_locked(self, reservation: MemoryReservation, need: int) -> int:
        """Called only from inside `claim()`'s own lock -- see that method and this class's
        docstring for the full reasoning. `need > 65%` of the total budget is the signal that
        this candidate is memory-dominant enough that little or no *other* concurrent work can
        fit alongside it, so the CPU those other workers would have used is otherwise idle
        behind it; `_committed_threads` is the hard, live check that granting the bump still
        keeps the pool's total at or under the real vCPU count, checked at the moment of
        granting, never assumed from a static worst case.

        Every candidate that reaches this method -- bumped or not -- adds its own `.threads` to
        `_committed_threads` before returning: the ceiling check below is only meaningful if the
        running total it compares against already reflects *every* concurrently-claimed
        candidate's contribution, not just previously-bumped ones. An unconditional increment
        here (rather than only inside the "bumped" branch) is what makes that true.
        """
        budget = reservation.budget_bytes
        threads = self._default_threads
        if budget > 0 and need > 0.65 * budget:
            bumped = _DIARIZE_SOLO_THREADS
            if self._committed_threads + bumped <= self._max_total_threads:
                threads = bumped
        self._committed_threads += threads
        return threads

    def release_threads(self, n: int) -> None:
        """Give back a candidate's thread commitment once it finishes or errors -- called from
        `_run_one`'s `finally`, in lockstep with the memory reservation's own `release()`."""
        with self._lock:
            self._committed_threads = max(0, self._committed_threads - n)

    def close(self, reason: str) -> None:
        """Stop admitting new work (a backstop timeout); defer whatever is left."""
        with self._lock:
            self._drain_locked(reason)

    def drain(self, reason: str) -> list[_DiarizeCandidate]:
        """Defer every pending candidate and return them (setup failed before any work ran)."""
        with self._lock:
            pending = list(self._pending)
            self._drain_locked(reason)
            return pending

    def _drain_locked(self, reason: str) -> None:
        self._deferred.extend((candidate, reason) for candidate in self._pending)
        self._pending.clear()
        return None


def _diarize_worker_count(ctx: StageContext) -> int:
    """Concurrent diarize workers: one per available vCPU by default, config-overridable."""
    configured = int((ctx.speaker_config or {}).get("workers") or 0)
    if configured > 0:
        return min(configured, _DIARIZE_MAX_WORKERS)
    return max(1, min(os.cpu_count() or 1, _DIARIZE_MAX_WORKERS))


def _diarize_job_timeout_seconds(ctx: StageContext) -> float | None:
    """Seconds a single in-flight item may still run, bounded by the backstop deadline."""
    if ctx.diarize_backstop_deadline is None:
        return None
    return max(60.0, ctx.diarize_backstop_deadline - time.monotonic())


class _InlineExecutor:
    """Executor that runs work on the calling thread.

    Test-only: keeping the call in-process is what lets a monkeypatched `run_diarize_job` be
    observed. Deliberately *not* used in production even for a single worker -- it resolves its
    `Future` before returning, so `future.result(timeout=...)` cannot time out and the backstop
    would be silently unreachable (see `_diarize_executor`).
    """

    def submit(self, fn, /, *args, **kwargs):
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001 - mirrors Executor.submit's contract
            future.set_exception(exc)
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        return None


def _diarize_executor(workers: int):
    """Process pool for diarize workers.

    `spawn`, never `fork`: the enrich run always has a heartbeat thread alive, and forking a
    multi-threaded process is the documented deadlock hazard CPython warns about.

    A single worker gets a real one-process pool rather than running inline. `_InlineExecutor`
    completes its `Future` *before* returning, so `future.result(timeout=...)` can never raise
    `TimeoutError` -- on a single-vCPU runner (or `speakers.workers: 1`) one hung inference would
    hold the job until Actions sends SIGTERM, which is precisely the failure the backstop exists
    to bound. Tests that need the call in-process monkeypatch this function directly.

    `max_tasks_per_child=1`: without it, `ProcessPoolExecutor` reuses a worker process across
    every candidate it's ever handed, for the pool's whole lifetime. `run_diarize_job`'s
    peak-RSS log line (review/31 §A.4 addendum) needs to mean "this candidate's own peak," not
    "the highest peak any candidate this worker has ever processed reached" -- `ru_maxrss`/
    `VmHWM` are both monotonic for the life of a process, so without a fresh process per
    candidate a small job scheduled after a huge one would silently inherit and report the
    huge one's number. The extra `spawn` (re-import citypods + sherpa_onnx + numpy) this costs
    per candidate is on the order of seconds against diarize runtimes measured in minutes to
    hours -- immaterial.
    """
    return ProcessPoolExecutor(
        max_workers=max(1, workers),
        mp_context=multiprocessing.get_context("spawn"),
        max_tasks_per_child=1,
    )


def _diarize_fits_remaining_budget(
    ctx: StageContext, runtime_log: DiarizeRuntimeLog, recording_seconds: float, recipe: str
) -> tuple[bool, float | None, float | None]:
    """Return whether the R7 runtime profile says another meeting fits before the cutoff.

    The estimate is measured once a recipe has samples and seeded from
    `DIARIZE_DEFAULT_RUNTIME_RATIO` before that, so an unmeasured recipe (a fresh engine swap,
    a fresh runtime-state file) is still bounded instead of admitting one unbounded item.
    """
    estimate = runtime_log.estimate_seconds(recording_seconds, recipe=recipe)
    if ctx.diarize_start_deadline is None:
        return True, estimate, None
    remaining = ctx.diarize_start_deadline - time.monotonic()
    if remaining <= 0:
        return False, estimate, remaining
    return estimate + ctx.diarize_start_reserve_seconds <= remaining, estimate, remaining


def _asr_remaining_start_seconds(ctx: StageContext) -> float | None:
    if ctx.asr_start_deadline is None:
        return None
    return ctx.asr_start_deadline - time.monotonic()


def _asr_fits_remaining_budget(
    ctx: StageContext, duration_hours: float, runtime_log: AsrRuntimeLog | None = None
) -> tuple[bool, float | None, float | None]:
    """Whether a new ASR item should start before the ASR start cutoff.

    Returns ``(fits, estimate, remaining)``. ``estimate`` is based on the rolling average of
    successful ASR runtime / recording duration samples; ``remaining`` is time until the start
    cutoff. Active inference may continue until the separate backstop.
    """
    remaining = _asr_remaining_start_seconds(ctx)
    if remaining is not None and remaining <= 0:
        return False, 0.0, remaining
    if runtime_log is None:
        runtime_log = AsrRuntimeLog(None, default_ratio=_asr_default_ratio(ctx))
    estimate = runtime_log.estimate_seconds(max(0.0, duration_hours) * 3600.0)
    if remaining is not None and estimate > remaining:
        return False, estimate, remaining
    return True, estimate, remaining


def _acquire_asr_semaphore(ctx: StageContext, sem: threading.Semaphore, ep_ref: str) -> bool:
    while True:
        if ctx.asr_abort_event is not None and ctx.asr_abort_event.is_set():
            print(
                f"[enrich] transcript asr skipped {ep_ref} reason=prior-timeout",
                flush=True,
            )
            return False
        if ctx.stop is not None and ctx.stop():
            return False
        if not sem.acquire(timeout=2):
            continue
        if ctx.asr_abort_event is not None and ctx.asr_abort_event.is_set():
            sem.release()
            print(
                f"[enrich] transcript asr skipped {ep_ref} reason=prior-timeout",
                flush=True,
            )
            return False
        if ctx.stop is not None and ctx.stop():
            sem.release()
            return False
        return True


def _episode_duration_hours(ep: Episode) -> tuple[float, str]:
    return episode_duration_hours(ep)


def _asr_local_duration_eligible(ctx: StageContext, duration_hours: float) -> bool:
    """Whether a known recording duration is safe for the in-process ASR backend.

    This is independent from the rolling runtime estimator: it protects local peak memory, while
    ``_asr_fits_remaining_budget`` protects the Actions wall-clock window. Unknown durations retain
    the existing behavior and are checked again after the hosted-audio probe.
    """
    limit = ctx.asr_local_max_duration_hours
    return limit <= 0 or duration_hours <= 0 or duration_hours <= limit


def _log_asr_external_required(
    ep_ref: str, *, duration_hours: float, duration_source: str, local_max_hours: float
) -> None:
    from citypods.events import emit_event

    emit_event(
        "asr_skipped",
        outcome="skipped",
        ep_ref=ep_ref,
        reason="external-required",
        duration_h=round(duration_hours, 2),
        duration_source=duration_source,
        local_max_duration_h=round(local_max_hours, 2),
    )
    print(
        f"[enrich] transcript asr skipped {ep_ref} reason=external-required "
        f"duration_h={duration_hours:.2f} duration_source={duration_source} "
        f"local_max_duration_h={local_max_hours:.2f}",
        flush=True,
    )


class AudioStage:
    """Re-host audio, content-addressed by spec. Wraps the existing materialize pipeline."""

    name = "audio"
    version = AUDIO_PIPELINE_VERSION

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        if ctx.dry_run or ctx.storage is None:
            return StageStats(self.name)
        from citypods.telemetry import trace_stage_span

        with trace_stage_span("stage.audio", attributes={"source_key": city.slug}):
            for ep in episodes:
                token = ensure_timeline_audio_repair_token(ep, REPAIR_AUDIO_REMATERIALIZE)
                if token:
                    ep.audio_rebuild = token
            hosted_set = _timeline_ready(
                _playable(
                    _materialize_set(
                        episodes,
                        city.full_artifact_episodes,
                        feed_visible_per_body=city.max_episodes,
                        policy=ctx.backlog_policy,
                        city_slug=city.slug,
                    )
                )
            )
            ms: MaterializeStats = materialize_audio(
                city,
                hosted_set,
                storage=ctx.storage,
                ffmpeg=ctx.ffmpeg,
                max_kbps=ctx.max_kbps,
                loudness_profile=ctx.loudness_profile,
                processing_profile=ctx.audio_processing_profile,
                resolve_media_url=lambda ep: provider.resolve_media_url(ep, city.source),
                stop=ctx.stop,
                source_cache=ctx.source_cache,
                max_workers=ctx.max_encodes_per_source,
                resource_admission=ctx.resource_admission,
                native_work_gate=ctx.native_work_gate,
                memory_reservation=ctx.memory_reservation,
                transport_telemetry=ctx.transport_telemetry,
                hosted_keys_cache=ctx.hosted_keys_cache,
                audio_artifact_cache=ctx.audio_artifact_cache,
            )
            stats = StageStats(
                self.name,
                ms.hosted,
                ms.reused,
                ms.skipped_budget + ms.skipped_backoff,
                ms.errors,
                bytes_written=ms.bytes_written,
                encoded=ms.encoded,
                credited=ms.credited,
                rate_limited=ms.rate_limited,
                defer_reasons=dict(ms.defer_reasons),
                defer_samples=list(ms.defer_samples),
            )
            if ctx.embedded_chapter_overlays_enabled:
                _embed_chapters(city, hosted_set, ctx, stats)
            return stats


def _embed_chapters(
    city: City, episodes: list[Episode], ctx: StageContext, stats: StageStats
) -> None:
    """review/62 §13.5: the chaptered MP3 step, after the M4A it is made from is current.

    Slide art (step (d)) comes from ``slide_art``: square art made from each stored slide.
    """
    from citypods.embedded_chapters import materialize_embedded_audio, slide_art_refs
    from citypods.media import _probe_served_duration_secs
    from citypods.records import audio_spec_hash

    binary = getattr(ctx.ffmpeg, "binary", "ffmpeg")
    profiled = bool(ctx.loudness_profile or ctx.audio_processing_profile)

    def m4a_current(ep: Episode) -> bool:
        # The plan uses the current served chapters, so the M4A must be the current recipe's: a
        # deferred re-encode leaves an older M4A (another timeline) in place (as AudioStage's own
        # reuse check, including its legacy-artifact rule).
        spec = audio_spec_hash(
            ep,
            max_kbps=ctx.max_kbps,
            loudness_profile=ctx.loudness_profile,
            processing_profile=ctx.audio_processing_profile,
        )
        return ep.audio_spec_hash == spec or (ep.audio_spec_hash == "legacy" and not profiled)

    from citypods.slide_art import load_art

    def present(key: str) -> bool:
        if ctx.hosted_keys_cache is not None:
            return ctx.hosted_keys_cache.present(city, ctx.storage, key)
        return bool(ctx.storage.exists(key))

    es = materialize_embedded_audio(
        episodes,
        storage=ctx.storage,
        ffmpeg_binary=binary,
        kbps=ctx.embedded_chapters_mp3_kbps,
        probe=lambda path: _probe_served_duration_secs(path, binary),
        stop=ctx.stop,
        reserve=ctx.reserve_embedded_chapters_upload,
        release=ctx.release_embedded_chapters_upload,
        m4a_current=m4a_current,
        present=present,
        art_for=slide_art_refs,
        art_data=lambda slide, workdir: load_art(ctx.storage, slide.ref, workdir),
        encoder="flame" if ctx.embedded_chapters_flame_enabled else "lame",
    )
    stats.bytes_written += es.bytes_written
    stats.errors.extend(es.errors)
    for status, count in es.gate.items():
        stats.quality(f"embedded-gate:{status}", count)
    for outcome in ("transcoded", "retagged", "current"):
        if getattr(es, outcome):
            stats.quality(f"embedded-mp3:{outcome}", getattr(es, outcome))
    for reason, count in es.deferred.items():
        stats.defer(f"embedded-{reason}", count)


class TimelinePlanner(Protocol):
    """Plugin interface for audio-manipulation planners.

    Planners compose: each receives the currently accumulated ``Timeline`` (or ``None``
    for identity) and may return a new/modified ``Timeline``.  Returning ``None`` leaves
    the current timeline unchanged.  The :class:`TimelineStage` calls planners in
    registration order; the final accumulated result is persisted onto the episode.

    **Planned implementations (separate feature PRs):**
      - Silence trimmer (#111) — cuts silent spans, returns a multi-segment source Timeline.
      - Concat planner (#122) — builds a multi-source Timeline from Swagit segments.
      - Intro/outro inserter (#25) — prepends/appends insert segments.
    """

    name: str
    # Bump to force re-planning. ``TimelineStage`` folds every registered planner's
    # ``(name, version)`` into the signature it stamps on ``Timeline.version``, so a later run
    # can distinguish an up-to-date EDL (skip — planning may be an expensive ffmpeg pass) from
    # one made by an older planner set (re-plan → new digest → re-encode only what changed).
    version: str

    def plan(
        self,
        provider,
        city: City,
        ep: Episode,
        ctx: StageContext,
        current: Timeline | None,
    ) -> Timeline | None:
        """Return a new or modified Timeline, or ``None`` to leave the current one unchanged.

        A planner whose work is expensive (e.g. silence detection runs an ffmpeg pass) and
        that *examined* the episode but found no edit should return an **identity** Timeline
        rather than ``None`` — that way the stage stamps it with the current signature and the
        detection is not re-run next time. Return ``None`` only to genuinely pass through
        (e.g. an inapplicable planner); if every planner returns ``None`` the episode stays
        identity and is re-examined on the next run.
        """
        ...


class TimelineStage:
    """Enrichment stage that builds the episode's Edit Decision List from registered planners.

    Runs **before** :class:`AudioStage` in both ``default_stages`` and ``enrich_stages``
    so the persisted EDL is in place when ``audio_spec_hash`` is computed.  With no
    planners registered (the current state until silence/concat/intro feature PRs land)
    the stage is a no-op: ``ep.timeline`` stays ``None``, which the encoder treats as
    identity (no manipulation, same bytes as always).

    Each planner is called in registration order with the accumulated timeline; it may
    return a new/modified Timeline or ``None`` to pass through.  The first planner to
    produce a non-None result establishes the base; later planners can augment it (e.g.
    an intro planner can prepend an insert segment to a silence-trimmed Timeline).

    **Plan once, persist, don't recompute** (design §4/§7). The stage stamps the produced
    EDL's ``version`` with a signature of the registered planner set+versions and, on later
    runs, *skips* episodes whose stored EDL already carries that signature — so an expensive
    planner (silence detection is an ffmpeg pass) runs once, not every build. A bumped planner
    version changes the signature → those episodes re-plan → new digest → they (and only they)
    re-encode. Planning is gated on ``ctx.stop()`` like an encode: deferred, not failed.
    """

    name = "timeline"
    version = "1"

    def __init__(self, planners: list[TimelinePlanner] | None = None):
        self.planners: list[TimelinePlanner] = planners or []

    def _signature(self) -> str:
        """Stable signature of the registered planner set, stamped onto ``Timeline.version``.
        Lets a later run skip episodes already planned by this exact set+versions and re-plan
        ones produced by an older set. ``"identity"`` when no planners are registered."""
        if not self.planners:
            return "identity"
        return "+".join(sorted(f"{p.name}:{getattr(p, 'version', '1')}" for p in self.planners))

    def _requires_decoded_source_basis(self) -> bool:
        return any(p.name == "silence" for p in self.planners)

    @staticmethod
    def _has_healthy_source_basis(basis: str | None, *, allow_concat_legacy: bool) -> bool:
        if basis is None:
            return allow_concat_legacy
        if basis == "decoded" or basis.startswith("decoded:"):
            return True
        return allow_concat_legacy and basis == "stream-sample"

    @staticmethod
    def _has_healthy_decoded_source_basis(ep: Episode) -> bool:
        if ep.timeline is None or timeline_digest(ep.timeline, ep.sources) == "":
            return True

        timeline_source_ids = {
            seg.source_id
            for seg in ep.timeline.segments
            if seg.kind == "source" and seg.source_id is not None
        }
        if not timeline_source_ids:
            return True

        sources_by_id = {src.id: src for src in ep.sources}
        if not sources_by_id:
            # Legacy persisted silence timelines may not have saved SourceMedia alongside the
            # EDL. Do not fan those out during the canary; explicit non-decoded source evidence
            # is stale, but absent source evidence waits for the planned version bump.
            return True
        # Multi-source timelines are owned by SwagitConcatPlanner; SilencePlanner skips them.
        # ``stream-sample`` is the concat planner's current basis, and older concat records may
        # have persisted source entries before duration_basis was populated.
        allow_concat_legacy = len(ep.sources) > 1
        return all(
            (src := sources_by_id.get(source_id)) is not None
            and TimelineStage._has_healthy_source_basis(
                src.duration_basis, allow_concat_legacy=allow_concat_legacy
            )
            for source_id in timeline_source_ids
        )

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        stats = StageStats(self.name)
        sig = self._signature()
        require_decoded_source_basis = self._requires_decoded_source_basis()
        all_eps = list(
            _materialize_set(
                episodes,
                city.full_artifact_episodes,
                feed_visible_per_body=city.max_episodes,
                policy=ctx.backlog_policy,
                city_slug=city.slug,
            )
        )

        if not self.planners:
            # No planners → identity path for all episodes; nothing to run in parallel.
            stats.reused = len(all_eps)
            return stats

        lock = threading.Lock()

        def _plan_one(ep: Episode) -> None:
            ep.timeline_defer_reason = ""
            # Already planned by this exact planner set+versions → don't recompute. A stale
            # signature (older set) falls through and re-plans.
            force_replan = ep.materialize_error == SOURCE_CHANGED_ERROR or (
                needs_timeline_audio_repair(ep, REPAIR_TIMELINE_REPLAN)
            )
            stale_source_basis = (
                require_decoded_source_basis and not self._has_healthy_decoded_source_basis(ep)
            )
            # A due availability recheck needs the planner's fresh fetch even when the EDL is
            # current; otherwise the reuse below would swallow the recheck that made it dirty.
            recheck_availability = availability_recheck_due(ep, datetime.now(UTC))
            if (
                ep.timeline is not None
                and ep.timeline.version == sig
                and not force_replan
                and not stale_source_basis
                and not recheck_availability
                and not _needs_part_replan(ep)
            ):
                with lock:
                    stats.reused += 1
                return

            now = datetime.now(UTC)

            # Confirmed-dead media (empty/missing/invalid) polls on a flat cadence, and this gate
            # takes precedence over a repair flag. The integrity/repair block is audit-owned — the
            # audio lane preserves it from remote on push (records.protected_blocks_for_lane), so a
            # lane-side clear of the flag would not persist; if a repair flag could bypass this gate
            # it would re-download + re-decode a quarantined episode on *every* run. The flat clock
            # is anchored on the audio-lane-owned media_availability.last_check, so it is persistent
            # and self-managing: when the recheck comes due the episode re-plans, refreshing
            # last_check for another interval, and a genuinely recovered source is picked up then.
            # ``suspected_empty`` is not confirmed-dead, so it keeps the exponential ramp below.
            availability = ep.media_availability
            if (
                availability is not None
                and availability.is_confirmed_dead()
                and not confirmed_dead_recheck_due(ep, now)
            ):
                with lock:
                    stats.defer("dead-cooldown", sample=f"{ep.uid or ep.guid}:dead-cooldown")
                return

            # A confirmed-partial (genuinely short/incomplete) source publishes with a disclaimer
            # (GH#851) rather than being withheld, but there is still nothing to gain from
            # re-downloading + re-decoding it every run once its short length has reproduced —
            # the same flat-cadence reasoning as confirmed-dead media above, reusing the same
            # state-agnostic recheck gate.
            if (
                availability is not None
                and availability.is_confirmed_partial()
                and not confirmed_dead_recheck_due(ep, now)
            ):
                with lock:
                    stats.defer("partial-cooldown", sample=f"{ep.uid or ep.guid}:partial-cooldown")
                return

            # A repair flag is a one-shot "recheck now" for transient failures / broken (non-dead)
            # EDLs: it bypasses the exponential #120 backoff so a flagged episode re-plans
            # immediately. Such flags are cleared by the post-repair audit once the episode is
            # healthy (the audit owns the integrity block); a confirmed-dead episode is governed by
            # the flat gate above, not here.
            if (
                not force_replan
                and (_is_timeline_failure(ep.materialize_error) or _needs_part_replan(ep))
                and _in_backoff(ep, now)
                # A due verdict recheck keeps its own clock, not the failure's backoff: a suspected
                # verdict is confirmed a day later, and new missing media is asked for daily.
                and not (
                    availability is not None
                    and (availability.is_suspected_partial() or availability.is_confirmed_dead())
                    and recheck_availability
                )
            ):
                with lock:
                    reason = f"{ep.materialize_error}-backoff"
                    detail = ""
                    if (
                        ep.materialize_error_probed_seconds is not None
                        or ep.materialize_error_declared_seconds is not None
                    ):
                        detail = (
                            f":probed={ep.materialize_error_probed_seconds}"
                            f":declared={ep.materialize_error_declared_seconds}"
                        )
                    stats.defer(reason, sample=f"{ep.uid or ep.guid}:{reason}{detail}")
                return

            # Planning may be an expensive, restartable ffmpeg pass, so gate it on the shared
            # stop signal exactly like an encode — deferred to a later run, not an error.
            if ctx.stop is not None and ctx.stop():
                with lock:
                    stats.defer("stop-signal")
                return

            current: Timeline | None = ep.timeline
            # Identity of the chapter list before planning: a planner that writes *new* served-
            # only chapters has authored them from the plan this pass produces (see the stamp).
            chapters_before = ep.chapters
            changed = False
            was_dead = availability is not None and availability.is_confirmed_dead()
            failed_before = ep.materialize_last_attempt
            progress_entry = PROGRESS.start(
                source=city.slug, uid=str(ep.uid or ep.guid), phase="timeline-plan"
            )
            try:
                try:
                    for planner in self.planners:
                        result = planner.plan(provider, city, ep, ctx, current)
                        if ep.timeline_defer_reason:
                            with lock:
                                stats.defer(
                                    ep.timeline_defer_reason,
                                    sample=f"{ep.uid or ep.guid}:{ep.timeline_defer_reason}",
                                )
                            return
                        if result is not None:
                            current = result
                            changed = True
                except RateLimitedMediaFetchError as exc:
                    # A planner's source-cache prefetch hit a provider 403/429. Record the
                    # per-episode backoff here so the failure is visible in the stage stats instead
                    # of vanishing into the global queue's blanket per-item catch.
                    with lock:
                        stats.rate_limited += 1
                        stats.errors.append(f"{ep.uid or ep.guid}: {exc}")
                    record_materialize_failure(
                        ep, getattr(exc, "code", None) or "rate_limited", detail=str(exc)
                    )
                    return
                except Exception as exc:  # noqa: BLE001
                    # CR2-CP-41: any other planner exception used to propagate out of _plan_one;
                    # pool.map re-raises on the first worker exception, aborting timeline-plan
                    # processing for the rest of this source's episode batch. Record and continue,
                    # same as the RateLimitedMediaFetchError case above.
                    with lock:
                        stats.errors.append(f"{ep.uid or ep.guid}: {exc}")
                    record_materialize_failure(
                        ep, "timeline-plan-error", detail=f"{type(exc).__name__}: {exc}"
                    )
                    return

                if (
                    was_dead
                    and not ep.media_availability.is_confirmed_dead()
                    and ep.materialize_last_attempt == failed_before  # no new failure this pass
                ):
                    # The recording came back: its old failures must not hold the audio step.
                    clear_materialize_failure(ep)
                elif (
                    was_dead
                    and ep.materialize_error
                    and ep.materialize_last_attempt == failed_before
                ):
                    # Still dead under today's handling, so this failure must not bring the
                    # recheck back on the next run.
                    ep.materialize_error_revision = AUDIO_HANDLING_REVISION
                # Only a new plan answers a changed source (planners return an identity plan when
                # there is nothing to cut). A planner that failed quietly, or recorded another
                # failure, leaves the old plan and the failure for a later run.
                if changed and ep.materialize_error == SOURCE_CHANGED_ERROR:
                    clear_materialize_failure(ep)  # so the audio stage encodes it this run

                if changed and current is not None:
                    # Stamp the planner-set signature so a future run can detect staleness.
                    ep.timeline = replace(current, version=sig)
                    if (
                        ep.chapters
                        and ep.chapters_basis == "served"
                        and ep.chapters is not chapters_before
                    ):
                        # Generated served-time chapters (concat's per-segment markers) were
                        # authored from this very plan, so stamp them with it: a later re-plan is
                        # then detectable as staleness instead of looking like a chapter set
                        # that matches the current audio (#2783). The stamp carries the EDL digest
                        # as well as the planner signature, because a re-plan by the *same*
                        # planner set keeps `Timeline.version` identical. Sets that keep
                        # source-time chapters are left alone: RemapStage owns their basis.
                        ep.chapters_basis = served_chapters_basis_for_current_plan(ep)
                    with lock:
                        stats.ran += 1
                else:
                    # No planner fired → identity path; ep.timeline stays None (== identity).
                    with lock:
                        stats.reused += 1
            finally:
                PROGRESS.finish(progress_entry)

        if ctx.max_encodes_per_source > 1:
            with ThreadPoolExecutor(max_workers=ctx.max_encodes_per_source) as pool:
                list(pool.map(_plan_one, all_eps))
        else:
            for ep in all_eps:
                _plan_one(ep)

        return stats


def is_timed_transcript(content: bytes) -> bool:
    """Heuristic: does this content look like a timed transcript (VTT or SRT)?

    Returns ``True`` for WebVTT files (``WEBVTT`` header) and SRT files (cues with
    ``HH:MM:SS,mmm --> HH:MM:SS,mmm`` timestamps).  Returns ``False`` for plain text,
    PDF, and other untimed formats.  Used to set ``transcript.synced`` on ingestion
    (INFRA-8) — untimed transcripts render as notes-only, never mis-aligned.
    """
    head = content[:1024].decode("utf-8", errors="replace").strip()
    if head.startswith("WEBVTT"):
        return True
    if re.search(r"\d{2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}", head):
        return True
    return False


class RemapStage:
    """Converts source-time chapters (and, later, transcript cues) to served-time
    using the episode's EDL.

    Runs after :class:`TimelineStage` (which produces the EDL) and **before**
    :class:`AudioStage` so the embedded M4A chapter markers are in served-time (the
    time a listener's app scrubs to).  No-op for identity timelines (source == served)
    or when chapters are already remapped.

    The ``chapters_basis`` field on the episode tracks which time-base chapters are in:
      - ``"source:s0"`` (default): provider-supplied, source-clock timestamps.
      - ``"served:<edl-version>@<edl-digest>"``: remapped to the served clock, tagged with the
        plan they were remapped against — the EDL version *and* its digest, because a re-plan by
        the same planner set leaves the version unchanged (so a later run can detect a stale
        remap even then).

    Cut-span chapter starts are snapped by :func:`~citypods.timeline.remap` to the next kept
    served boundary, preserving provider markers that announce the next item after a removed
    silence/recess span. A marker with no later kept audio is still dropped.
    A chapter whose ``end`` was cut keeps ``end=None``; the encoder's ``_ffmetadata`` derives
    its end from the next chapter's start (the INFRA-1 ``remap(clamp_to=…)`` primitive is for
    single-boundary consumers like the transcript/permalink renderers, not multi-chapter
    embedding — clamping to the served *duration* would wrongly overlap later chapters).
    """

    name = "remap"
    version = "1"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        stats = StageStats(self.name)
        for ep in _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
        ):
            if not _needs_chapter_remap(ep):
                stats.reused += 1
                continue
            source_id = ep.sources[0].id if ep.sources else "s0"
            raw_chapters = _chapters_in_source_time(ep)
            if not raw_chapters:
                stats.reused += 1
                continue
            # A cut chapter end stays None on purpose: the encoder derives it from the next
            # chapter's start, which is correct for a chapter truncated by a removed span
            # (clamping to the served duration would overlap later chapters).
            ep.source_chapters = [dict(ch) for ch in raw_chapters]
            ep.chapters = remap(
                ep.timeline,
                raw_chapters,
                source_id=source_id,
                snap_cut_starts=True,
            )
            # Stamp the plan these served-time chapters were remapped against so a later run can
            # tell it is stale (see _needs_chapter_remap). The digest is load-bearing: a re-plan
            # by the same planner set keeps `Timeline.version` unchanged, so the version alone
            # would call an older projection current.
            ep.chapters_basis = served_chapters_basis_for_current_plan(ep)
            stats.ran += 1
        return stats


def _chapters_in_source_time(ep: Episode) -> list[dict]:
    if ep.source_chapters:
        return [dict(ch) for ch in ep.source_chapters]
    if ep.chapters_basis.startswith("served"):
        return []
    return [dict(ch) for ch in ep.chapters]


def _needs_chapter_remap(ep: Episode) -> bool:
    """True when ep.chapters need to be remapped from source-time to served-time."""
    if ep.chapters_basis.startswith("served"):
        # Served-time chapters are only safely reprojectable when the source-time originals were
        # retained (``ep.source_chapters``). Synthetic served-only chapter sets (e.g. concat)
        # intentionally leave that list empty and remain write-once.
        if not ep.source_chapters:
            return False
        return served_chapters_plan_is_stale(ep)
    if not _chapters_in_source_time(ep):
        return False  # nothing to remap
    if ep.timeline is None:
        return False  # identity: source == served, no remap needed
    if timeline_digest(ep.timeline, ep.sources) == "":
        return False  # identity timeline: source == served
    return True


class ChaptersStage:
    """Fetch agenda-item chapter markers (and a transcript link) for providers that expose
    them. Audio-affecting, so it runs *before* ``audio``: chapters are part of
    ``audio_spec_hash``, so adding them changes the spec and the next audio pass re-encodes the
    file with embedded markers — spread over runs like the rest of the backfill.

    Each chapter fetch is one cheap network call, bounded per run by ``ctx.chapters_per_source``
    (a count — see StageContext) and the shared ``ctx.stop`` predicate (wall-clock/superseded);
    the rest defer to later runs. No-op for providers without a ``fetch_chapters`` method.
    """

    name = "chapters"
    version = "1"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        stats = StageStats(self.name)
        fetch = getattr(provider, "fetch_chapters", None)
        if ctx.dry_run or fetch is None:
            return stats
        remaining = ctx.chapters_per_source
        for ep in _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
        ):
            if ep.source_chapters:
                stats.reused += 1
                continue
            if ep.chapters and not ep.chapters_basis.startswith("served"):
                ep.source_chapters = [dict(ch) for ch in ep.chapters]
                stats.reused += 1
                continue
            if ep.chapters and len(ep.sources) > 1:
                # Synthetic served-only chapter sets (currently Swagit concat) have no provider
                # source-time equivalent we can safely remap across multiple sources.
                stats.reused += 1
                continue
            if remaining <= 0:
                stats.defer("per-run-cap")
                continue
            if ctx.stop is not None and ctx.stop():
                stats.defer("wall-clock-budget")
                continue
            remaining -= 1
            try:
                chapters, transcript = fetch(ep, city.source)
            except Exception as exc:  # one bad page must not fail the whole source
                stats.errors.append(f"{ep.uid}: {exc}")
                continue
            # Transcript availability is independent of chapter availability. A provider page
            # with no agenda markers may still expose a transcript endpoint and must not lose it.
            if transcript and "transcript" not in (ep.links or {}):
                ep.links = {**(ep.links or {}), "transcript": transcript}
            if chapters:
                ep.source_chapters = [dict(ch) for ch in chapters]
                ep.chapters = [dict(ch) for ch in chapters]
                ep.chapters_basis = "source:s0"
                stats.ran += 1
            else:
                stats.reused += 1  # no agenda items on this page; nothing to embed
        return stats


class LinksStage:
    """Attach resource links (canonical video, agenda, minutes, ...) to each episode.

    Feed-only (runs after ``audio``): links never affect the audio bytes, only the rendered
    show notes, so a change re-renders via ``feed_content_hash`` but never re-encodes. The
    link data is already in hand from the provider fetch, so this stage costs no network and
    needs no budget — it normalizes what providers set on ``ep.links``, fills a
    ``canonical_video`` default, and is the seam where future link enrichers (e.g. resolving
    agenda PDFs, which *would* cost a request) plug in with their own budget.
    """

    name = "links"
    version = "1"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        stats = StageStats(self.name)
        episode_links = getattr(provider, "episode_links", None)
        for ep in _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
        ):
            links = dict(ep.links or {})
            if episode_links is not None:
                try:
                    links.update(episode_links(ep, city.source))
                except Exception as exc:  # one bad episode must not fail the whole source
                    stats.errors.append(f"{ep.uid}: {exc}")
            # A canonical video reference is always available: the provider's watch-page URL,
            # or the direct media URL when that's all there is.
            links.setdefault("canonical_video", ep.video_url)
            # Feed-level link rendered on every episode: the city's canonical meetings/agenda
            # portal (or its general website), so listeners can reach the ground-truth source.
            meetings_url = city.meetings_url or city.city_website
            if meetings_url:
                links.setdefault("meetings", meetings_url)
            links = {k: v for k, v in links.items() if v}
            if links != (ep.links or {}):
                ep.links = links
                stats.ran += 1
            else:
                stats.reused += 1
        return stats


class AgendaTextStage:
    """Fetch agenda/packet documents, retain bounded text, and discover backup/minutes links."""

    name = "agenda_text"
    # Bumped 1 -> 2: content-based chapter attribution (chapter_index/chapter_title) and the
    # bounded second-hop enumeration-page follow are new manifest fields/behavior. Without this
    # bump, stage_is_dirty()'s generic version check would never re-derive an already-completed
    # episode's backup manifest, leaving it permanently on the old, unattributed shape.
    # Bumped 2 -> 3 (GH#1092): re-assess existing agenda artifacts through the quality gate and
    # backfill their quality envelope gradually during normal enrichment; no bulk migration run
    # is required, and only suspicious PDFs invoke OCR.
    version = "3"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        import json as _json
        from datetime import UTC, datetime

        from citypods.agenda_text import (
            AGENDA_TEXT_MAX_CHARS,
            AGENDA_TEXT_QUALITY_VERSION,
            DocumentLink,
            assess_agenda_document,
            attribute_links_by_content,
            chapter_text_matches,
            extract_document,
            is_rejected_by_older_extractor,
            is_terminal_agenda_rejection,
            minutes_links,
            with_extractor_retry_consumed,
        )
        from citypods.chapters import episode_served_chapters
        from citypods.http import fetch_document_bytes, make_session
        from citypods.records import (
            agenda_backup_backoff_until,
            agenda_text_backoff_until,
            source_key,
        )

        stats = StageStats(self.name)
        if ctx.dry_run or ctx.storage is None:
            return stats
        session = make_session()
        src_key = source_key(city)

        def fetch(url: str) -> tuple[bytes, str]:
            return fetch_document_bytes(
                session,
                _validated_document_url(city, url),
                timeout=30,
                allowed_hosts=_document_allowed_hosts(city),
                wrapped_hosts=_wrapped_document_hosts(city),
            )

        for ep in _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
        ):
            links_map = ep.links or {}
            agenda_url = (
                links_map.get("agenda_portal")
                or links_map.get("agenda")
                or links_map.get("agenda_packet")
            )
            if not agenda_url:
                stats.reused += 1
                continue
            now = datetime.now(UTC)
            backoff_until = agenda_text_backoff_until(ep)
            if (
                backoff_until
                and backoff_until > now
                and not is_rejected_by_older_extractor(ep.agenda_text_quality)
            ):
                stats.defer("agenda-text-backoff")
                continue
            quality = ep.agenda_text_quality or {}
            agenda_artifact_key = links_map.get("agenda_text_artifact_key")
            was_old_cap_truncated = quality.get("max_chars") != AGENDA_TEXT_MAX_CHARS and (
                bool(quality.get("truncated"))
                or quality.get("native_chars") == 50_000
                or quality.get("ocr_chars") == 50_000
            )
            if (
                ep.agenda_text_url == agenda_url
                and ep.agenda_backup_url
                and agenda_artifact_key
                and ep.agenda_text_attempts == 0
                and quality.get("status") == "accepted"
                and quality.get("pipeline_version") == AGENDA_TEXT_QUALITY_VERSION
                and not quality.get("last_assessment")
                # Re-extract episodes previously capped at the old 50,000-char limit once.
                and not was_old_cap_truncated
            ):
                stats.reused += 1
                continue
            if ctx.stop is not None and ctx.stop():
                stats.defer("wall-clock-budget", sample=ep.uid or ep.guid)
                continue
            try:
                import hashlib

                # Read the stored verdict *before* the fetch: an unchanged, settled document can
                # then skip the expensive native-text/OCR pass below.
                prior_quality = ep.agenda_text_quality or {}
                prior_assessment = prior_quality.get("last_assessment")
                if not isinstance(prior_assessment, dict):
                    prior_assessment = prior_quality
                terminal_prior = is_terminal_agenda_rejection(prior_assessment)
                terminal_unchanged = False
                candidate_urls = []
                for candidate in (
                    links_map.get("agenda_portal"),
                    links_map.get("agenda"),
                    links_map.get("agenda_packet"),
                ):
                    if candidate and candidate not in candidate_urls:
                        candidate_urls.append(candidate)
                assessment = None
                content = b""
                discovered: list[DocumentLink] = []
                selected_url = agenda_url
                for candidate_url in candidate_urls:
                    try:
                        candidate_content, candidate_type = fetch(candidate_url)
                        if terminal_prior and (
                            hashlib.sha256(candidate_content).hexdigest()
                            == prior_assessment.get("document_hash")
                            and candidate_url == prior_assessment.get("source_url")
                        ):
                            # Byte-identical to a document this quality pipeline already rejected
                            # as finally as it can: another native-text/OCR pass can only reproduce
                            # the same verdict. Leave the stored assessment (and any retained
                            # known-good artifact) untouched rather than paying for OCR again.
                            terminal_unchanged = True
                            break
                        candidate_assessment, candidate_links = assess_agenda_document(
                            candidate_content,
                            content_type=candidate_type,
                            source_url=candidate_url,
                        )
                    except Exception:
                        continue
                    content = candidate_content
                    selected_url = candidate_url
                    assessment, discovered = candidate_assessment, candidate_links
                    if assessment.status == "accepted":
                        break
                    # A portal shell may expose the actual PDF as a same-origin link.  Follow only
                    # validated links and keep the bounded candidate list deterministic.
                    for link in candidate_links:
                        if (
                            link.url not in candidate_urls
                            and _is_valid_document_url(city, link.url)
                            and ("pdf" in link.url.lower() or link.kind == "backup")
                        ):
                            candidate_urls.append(link.url)
                    if len(candidate_urls) >= 8:
                        break
                if terminal_unchanged:
                    settled = str(prior_assessment.get("reason") or "ambiguous-native-and-ocr")
                    stats.quality(f"terminal-{settled}")
                    stats.defer(f"agenda-quality-{settled}", sample=ep.uid or ep.guid)
                    continue
                if assessment is None:
                    raise RuntimeError("agenda-candidate-fetch-failed")
                text = assessment.text[:AGENDA_TEXT_MAX_CHARS]
                links = [
                    link
                    for link in minutes_links(discovered)
                    if _is_valid_document_url(city, link.url)
                ]
                now = datetime.now(UTC)
                quality = assessment.as_dict()
                quality["max_chars"] = AGENDA_TEXT_MAX_CHARS
                document_hash = hashlib.sha256(content).hexdigest()
                same_document = (
                    prior_assessment.get("document_hash") == document_hash
                    and prior_assessment.get("source_url") == selected_url
                )
                same_accepted_document = (
                    prior_quality.get("document_hash") == document_hash
                    and prior_quality.get("source_url") == selected_url
                    and prior_quality.get("status") == "accepted"
                )
                quality["document_hash"] = document_hash
                quality["first_seen"] = (
                    prior_assessment.get("first_seen", now.isoformat())
                    if same_document
                    else now.isoformat()
                )
                quality["last_seen"] = now.isoformat()
                quality["assessment_attempts"] = (
                    int(prior_assessment.get("assessment_attempts", 0) or 0) + 1
                    if same_document
                    else 1
                )
                if is_terminal_agenda_rejection(quality):
                    # Settled verdict: flag it durably so the next run skips the OCR pass and the
                    # audit stops asking a human to re-inspect identical bytes (#2779).
                    quality["terminal"] = True
                ep.agenda_text_last_attempt = datetime.now(UTC).isoformat()
                if assessment.status != "accepted":
                    ep.agenda_text_attempts += 1
                    stats.quality(assessment.reason)
                    stats.defer(
                        f"agenda-quality-{assessment.reason}",
                        sample=ep.uid or ep.guid,
                    )
                    had_accepted_artifact = prior_quality.get("status") == "accepted"
                    if had_accepted_artifact and not same_accepted_document:
                        # Keep the last known-good artifact eligible while retaining the new
                        # rejection for audit/diagnostics. A transient portal shell must not make
                        # an already-published agenda disappear from the feed.
                        retained_quality = dict(prior_quality)
                        retained_quality["last_assessment"] = quality
                        ep.agenda_text_quality = retained_quality
                    else:
                        ep.agenda_text_url = selected_url
                        ep.agenda_text_quality = quality
                        ep.links = dict(ep.links or {})
                        ep.links.pop("agenda_text_artifact", None)
                        ep.links.pop("agenda_text_artifact_key", None)
                        ep.links.pop("agenda_backup_artifact", None)
                        ep.links.pop("agenda_backup_artifact_key", None)
                        ep.agenda_backup_url = None
                        ep.reference_chapter_overlays = {}
                    continue
                ep.agenda_text_url = selected_url
                ep.agenda_text_quality = quality
                ep.agenda_text_attempts = 0
                if ctx.state_dir is not None and ep.body:
                    try:
                        from citypods.membership import ingest_document_text

                        ingest_document_text(
                            ctx.state_dir,
                            city.city_entity or city.slug,
                            ep.body,
                            ep.published.date(),
                            text,
                            source_kind="agenda",
                            source_url=selected_url,
                        )
                    except Exception:  # noqa: BLE001 — canonical membership is additive
                        pass
                stats.quality(
                    "accepted-notice"
                    if assessment.eligibility == "notice"
                    else f"accepted-{assessment.method}"
                )
                agenda_artifact_url = _store_document(
                    ctx, src_key, ep.uid or ep.guid, "agenda", text.encode()
                )
                # DIAGNOSTIC: see the matching `[agenda_storage] recall` line above for how this
                # resolved. This is the exact branch chapter_agenda depends on -- when
                # `agenda_artifact_url` is falsy here, the episode is marked `accepted` (above)
                # but permanently lacks `links["agenda_text_artifact_key"]`, which is invisible
                # to this stage's own reuse fast-path on every later run. Remove once root-caused.
                print(
                    f"[agenda_text] artifact store result uid={ep.uid or ep.guid} "
                    f"source={src_key} content_bytes={len(text.encode())} "
                    f"url={agenda_artifact_url!r} will_attach_link={bool(agenda_artifact_url)}",
                    flush=True,
                )
                if agenda_artifact_url:
                    agenda_key = _document_key(src_key, ep.uid or ep.guid, "agenda", text.encode())
                    if agenda_key != (ep.links or {}).get("agenda_text_artifact_key"):
                        ep.reference_chapter_overlays = {}
                    if (
                        ctx.reference_chapter_overlays_enabled
                        and assessment.eligibility == "agenda"
                    ):
                        from citypods.reference_chapters import build_reference_overlays

                        ep.reference_chapter_overlays = build_reference_overlays(ep, text)
                    ep.links = dict(ep.links or {})
                    ep.links["agenda_text_artifact"] = agenda_artifact_url
                    ep.links["agenda_text_artifact_key"] = agenda_key
                # Preserve a provider-supplied canonical link.  Otherwise retain the first
                # agenda-discovered minutes URL as a derived candidate for the previous meeting.
                if links:
                    ep.links = dict(ep.links or {})
                    ep.links["agenda_minutes_candidates"] = [link.url for link in links]
                    target = _previous_same_body(ep, episodes)
                    if target is not None and not (target.links or {}).get("minutes"):
                        target.links = dict(target.links or {})
                        target.links["minutes"] = links[0].url
                        target.links["minutes_source"] = "agenda_link"
                        target.links["minutes_source_episode_uid"] = ep.uid or ep.guid
                # Consolidated link manifest is intentionally bounded and source-attributed.
                # Follow a bounded, one-hop graph for item pages and packet links. The HTTP
                # session applies the SSRF gate to every hop; failures leave the source URL in
                # the manifest rather than erasing useful link-only backup material.
                candidates = list(discovered)
                packet_url = links_map.get("agenda_packet")
                if packet_url and packet_url != agenda_url:
                    try:
                        packet_content, packet_type = fetch(packet_url)
                        _, packet_links = extract_document(
                            packet_content, content_type=packet_type, source_url=packet_url
                        )
                        candidates.extend(packet_links)
                    except Exception:
                        candidates.append(
                            DocumentLink(packet_url, "Agenda Packet", agenda_url, kind="backup")
                        )
                candidates = list(
                    {
                        link.url: link
                        for link in candidates
                        if link is not None and _is_valid_document_url(city, link.url)
                    }.values()
                )[:50]
                # Attribute each candidate to a served chapter/agenda item by content (an item
                # identifier or the chapter title itself found in the link's own label/URL --
                # confirmed on real Legistar and Granicus agendas, platform-agnostic; see
                # citypods/agenda_text.py's attribute_links_by_content). A link that doesn't
                # content-match stays unattributed (chapter_index None) rather than guessed.
                #
                # `with_source_index=True` and the resulting remap below matter because
                # agenda_item_context()/chapter_tag_inputs() (citypods/tags.py) key this
                # manifest's chapter_index by SOURCE chapter position, not served-list position --
                # the same desync chapter_id() already guards against when remap() drops or snaps
                # a chapter
                # (see tests/test_tags.py::test_agenda_text_survives_a_snapped_chapter).
                # Storing a raw served-list position here would silently misattribute a surviving
                # chapter's backup text to whatever chapter now sits at that position after a drop.
                served_chapters = [
                    ch
                    for ch in episode_served_chapters(ep, with_source_index=True)
                    if isinstance(ch, dict) and ch.get("title")
                ]
                attributed_raw = attribute_links_by_content(candidates, served_chapters)
                attributed = [
                    (
                        served_chapters[index].get("source_index", index)
                        if index is not None
                        else None,
                        title,
                        link,
                    )
                    for index, title, link in attributed_raw
                ]
                manifest = [
                    {
                        "url": link.url,
                        "label": link.label,
                        "source_url": link.source_url,
                        "kind": link.kind,
                        "item_label": link.item_label,
                        "chapter_index": chapter_index,
                        "chapter_title": chapter_title,
                    }
                    for chapter_index, chapter_title, link in attributed
                ]
                if agenda_backup_backoff_until(ep) and agenda_backup_backoff_until(ep) > now:
                    stats.reused += 1
                    continue
                # Second-hop fetches are additional, unplanned work discovered while already
                # inside this episode's backup pass -- bound the TOTAL across the whole episode
                # (not just per originally-discovered link, which with up to 50 candidates x 10
                # sub-links each could otherwise reach ~500 sequential fetches for one episode)
                # and gate every fetch -- primary candidates and second-hop alike -- on
                # ctx.stop() so a long episode defers to a later run instead of overrunning the
                # wall-clock budget.
                second_hop_remaining = 20
                for chapter_index, chapter_title, link in attributed:
                    if link.url == agenda_url:
                        continue
                    if ctx.stop is not None and ctx.stop():
                        break
                    manifest_item = next(item for item in manifest if item["url"] == link.url)
                    try:
                        item_content, item_type = fetch(link.url)
                        item_text, item_links = extract_document(
                            item_content, content_type=item_type, source_url=link.url
                        )
                        item_truncated = len(item_text) > 20_000
                        item_text = item_text[:20_000]
                        manifest_item.update(
                            {
                                "text": item_text or None,
                                "truncated": item_truncated,
                                "source": "agenda-link",
                            }
                        )
                        # Second hop: some agenda platforms (e.g. Legistar's MeetingDetail ->
                        # LegislationDetail chain) link to a per-item page that itself only
                        # *enumerates* further backup-document links rather than being a document
                        # itself. Trigger only when this fetched page's own text confirms it
                        # belongs to the same chapter (a content match, not a page-shape guess)
                        # and it discovered further links -- a platform-agnostic signal, not
                        # tuned to any one provider's page structure.
                        if (
                            chapter_title
                            and item_links
                            and second_hop_remaining > 0
                            and chapter_text_matches(item_text, chapter_title)
                        ):
                            for sub_link in item_links[:10]:
                                if second_hop_remaining <= 0:
                                    break
                                if not _is_valid_document_url(city, sub_link.url) or any(
                                    m["url"] == sub_link.url for m in manifest
                                ):
                                    continue
                                if ctx.stop is not None and ctx.stop():
                                    break
                                second_hop_remaining -= 1
                                sub_entry = {
                                    "url": sub_link.url,
                                    "label": sub_link.label,
                                    "source_url": link.url,
                                    "kind": sub_link.kind,
                                    "item_label": sub_link.item_label,
                                    "chapter_index": chapter_index,
                                    "chapter_title": chapter_title,
                                }
                                try:
                                    sub_content, sub_type = fetch(sub_link.url)
                                    sub_text, _ = extract_document(
                                        sub_content, content_type=sub_type, source_url=sub_link.url
                                    )
                                    sub_truncated = len(sub_text) > 20_000
                                    sub_entry.update(
                                        {
                                            "text": sub_text[:20_000] or None,
                                            "truncated": sub_truncated,
                                            "source": "agenda-link-second-hop",
                                        }
                                    )
                                except Exception:
                                    sub_entry.update(
                                        {"text": None, "truncated": False, "source": "link-only"}
                                    )
                                manifest.append(sub_entry)
                    except Exception:
                        manifest_item.update(
                            {"text": None, "truncated": False, "source": "link-only"}
                        )
                backup_payload = _json.dumps(
                    {
                        "version": AGENDA_BACKUP_PIPELINE_VERSION,
                        "links": manifest,
                        "text": text,
                    },
                    sort_keys=True,
                ).encode()
                ep.agenda_backup_url = _store_document(
                    ctx,
                    src_key,
                    ep.uid or ep.guid,
                    "backup",
                    backup_payload,
                    "application/json",
                )
                # DIAGNOSTIC: see the matching `[agenda_storage] recall` line above.
                print(
                    f"[agenda_text] backup store result uid={ep.uid or ep.guid} "
                    f"source={src_key} payload_bytes={len(backup_payload)} "
                    f"url={ep.agenda_backup_url!r} will_attach_link={bool(ep.agenda_backup_url)}",
                    flush=True,
                )
                if ep.agenda_backup_url:
                    ep.links = dict(ep.links or {})
                    ep.links["agenda_backup_artifact"] = ep.agenda_backup_url
                    ep.links["agenda_backup_artifact_key"] = _document_key(
                        src_key, ep.uid or ep.guid, "backup", backup_payload
                    )
                ep.agenda_backup_attempts = 0
                ep.agenda_backup_last_attempt = now.isoformat()
                stats.ran += 1
            except Exception as exc:  # one malformed document must not stop the source
                if ep.agenda_text_quality:
                    ep.agenda_text_quality = with_extractor_retry_consumed(ep.agenda_text_quality)
                ep.agenda_text_attempts += 1
                ep.agenda_text_last_attempt = now.isoformat()
                ep.agenda_backup_attempts += 1
                ep.agenda_backup_last_attempt = now.isoformat()
                stats.quality("fetch-failure")
                stats.errors.append(f"{ep.uid or ep.guid}: {exc}")
        return stats


class MinutesTextStage:
    """Fetch effective minutes documents and publish deterministic vote/roster sidecars."""

    name = "minutes_text"
    # "3": scanned minutes (a PDF with no text layer) are OCR'd now, so markers certifying an empty
    # extraction are dirty and re-fetch once.
    # "2": completion markers stamped before sibling-host Granicus viewers were unwrapped certify a
    # stored viewer shell; a new version makes them dirty so process() re-fetches those episodes.
    version = "3"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        import json as _json
        from datetime import UTC, datetime

        from citypods.agenda_text import (
            _member_rows,
            _pdf_page_count,
            extract_minutes_document,
            parse_roster,
            parse_votes,
        )
        from citypods.http import fetch_document_bytes, make_session
        from citypods.records import minutes_text_backoff_until, source_key

        stats = StageStats(self.name)
        if ctx.dry_run or ctx.storage is None:
            return stats
        session = make_session()
        src_key = source_key(city)
        materialized = _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
        )
        # Explicit older parser versions outside the materialize window are archive repairs:
        # re-parse them only from stored text, never through the provider fetch/OCR path (#2782).
        # Episodes still in `materialized` stay in the normal loop, which re-reads stored text
        # and re-fetches or OCRs when that text is unusable or for a changed URL.
        materialized_ids = {id(ep) for ep in materialized}
        stale_reparse = [
            ep
            for ep in episodes
            if id(ep) not in materialized_ids and _minutes_roster_needs_reparse(ep)
        ]

        def persist(
            ep: Episode,
            minutes_url: str,
            text: str,
            page_count: int | None,
            text_method: str,
            now: datetime,
        ) -> None:
            roster = parse_roster(text)
            # Downstream, "no minutes published yet" and "minutes published but the roster did
            # not parse" are indistinguishable -- both are an empty `minutes_roster` -- yet only
            # the second is a defect, and only the second stalls member naming indefinitely.
            # Count them apart so the size of that gap is measurable before anyone proposes a
            # heavier extractor to close it.
            stats.quality("minutes-roster-parsed" if roster else "minutes-roster-empty")
            raw_votes = parse_votes(text, roster=roster)
            grouped: dict[str | None, list[dict]] = {}
            for vote in raw_votes:
                grouped.setdefault(vote.get("agenda_item"), []).append(
                    {
                        "member": vote.get("member"),
                        "vote": vote.get("value", "unknown"),
                        "evidence": vote.get("evidence"),
                    }
                )
            votes = [
                {
                    "agenda_item": item,
                    "chapter_index": None,
                    "votes": members,
                    "outcome": None,
                    "source_url": minutes_url,
                    "method": "deterministic",
                }
                for item, members in grouped.items()
            ]
            uid = ep.uid or ep.guid
            votes_payload = _json.dumps(
                {
                    "version": MINUTES_VOTES_PIPELINE_VERSION,
                    "source_url": minutes_url,
                    "method": "deterministic",
                    "votes": votes,
                },
                sort_keys=True,
            ).encode()
            roster_payload = _json.dumps(
                {
                    "version": MINUTES_ROSTER_PIPELINE_VERSION,
                    "source_url": minutes_url,
                    "method": "deterministic",
                    "members": roster,
                },
                sort_keys=True,
            ).encode()
            minutes_payload = _json.dumps(
                {
                    "version": MINUTES_TEXT_PIPELINE_VERSION,
                    "source_url": minutes_url,
                    "page_count": page_count,
                    "method": text_method,
                    "text": text,
                },
                sort_keys=True,
            ).encode()
            votes_url = _store_document(
                ctx,
                src_key,
                uid,
                "minutes-votes",
                votes_payload,
                "application/json",
            )
            roster_url = _store_document(
                ctx,
                src_key,
                uid,
                "minutes-roster",
                roster_payload,
                "application/json",
            )
            artifact_url = _store_document(
                ctx,
                src_key,
                uid,
                "minutes-text",
                minutes_payload,
                "application/json",
            )
            if not (votes_url and roster_url and artifact_url):
                raise RuntimeError("minutes sidecar storage returned no URL")
            updated_links = dict(ep.links or {})
            updated_links["minutes_text_artifact"] = artifact_url
            updated_links["minutes_text_artifact_key"] = _document_key(
                src_key, uid, "minutes-text", minutes_payload
            )
            ep.minutes_text_url = minutes_url
            ep.minutes_text_attempts = 0
            ep.minutes_text_last_attempt = now.isoformat()
            ep.minutes_votes = votes
            ep.minutes_roster = roster
            if ctx.state_dir is not None and roster and ep.body:
                try:
                    from citypods.membership import ingest_document_roster

                    ingest_document_roster(
                        ctx.state_dir,
                        city.city_entity or city.slug,
                        ep.body,
                        ep.published.date(),
                        roster,
                        source_kind="minutes",
                        source_url=minutes_url,
                    )
                except Exception:  # noqa: BLE001 — canonical membership is additive
                    pass
            # Set here, beside the data it describes, not at parse time: the storage writes
            # above can raise, and a status of "parsed" sitting next to an unchanged (usually
            # empty) roster would tell the audit the roster is fine while the real defect --
            # a repeated storage failure -- stayed invisible. Persisted so the daily audit
            # can turn repeated failures into one issue, the record-only pattern
            # `check_agenda_quality` uses. `SpeakerIdentityStage` may upgrade it to
            # "disjoint".
            ep.minutes_roster_status = (
                f"{'parsed' if roster else 'empty'}@{MINUTES_ROSTER_PARSER_VERSION}"
            )
            ep.minutes_votes_url = votes_url
            ep.minutes_roster_url = roster_url
            ep.links = updated_links
            stats.ran += 1

        for ep in materialized:
            minutes_url = (ep.links or {}).get("minutes")
            if not minutes_url:
                stats.reused += 1
                continue
            cached_text: str | None = None
            page_count: int | None = None
            stored_method = "native"
            if (
                ep.minutes_text_url == minutes_url
                and ep.minutes_votes_url
                and ep.minutes_roster_url
            ):
                # Reuse was keyed on "the sidecars exist", so a roster parsed by an older, worse
                # extractor stayed cached forever -- including the empty and mis-sectioned ones
                # this version fixes. Versioning the *parse* lets a bump reach those episodes.
                if str(ep.minutes_roster_status or "").endswith(
                    f"@{MINUTES_ROSTER_PARSER_VERSION}"
                ):
                    stats.reused += 1
                    continue
                # Only the parser moved, not the document: re-read the text this stage already
                # extracted and stored. That is what makes a bump cheap -- no provider fetch and,
                # for a scanned PDF, no second OCR pass over the whole archive. Falling through
                # to `None` re-fetches, which is correct when the sidecar is unreadable.
                try:
                    stored = _stored_minutes(ctx, ep, expected_url=minutes_url)
                except Exception as exc:
                    stats.errors.append(f"{ep.uid or ep.guid}: {exc}")
                    continue
                if stored is not None:
                    cached_text, page_count, stored_method = stored
            now = datetime.now(UTC)
            if ep.minutes_text_dead_url and ep.minutes_text_dead_url == minutes_url:
                # Terminal: this exact URL has answered 404/410 repeatedly. Counted as a quality
                # state (not a deferral) so it neither retries forever nor inflates the backlog.
                stats.quality("minutes-link-dead")
                continue
            if minutes_text_backoff_until(ep) and minutes_text_backoff_until(ep) > now:
                stats.defer("minutes-text-backoff")
                continue
            if ctx.stop is not None and ctx.stop():
                stats.defer("wall-clock-budget", sample=ep.uid or ep.guid)
                continue
            try:
                if cached_text is None:
                    content, content_type = fetch_document_bytes(
                        session,
                        _validated_document_url(city, minutes_url),
                        timeout=30,
                        allowed_hosts=_document_allowed_hosts(city),
                        wrapped_hosts=_wrapped_document_hosts(city),
                    )
                    text, _, text_method = extract_minutes_document(
                        content,
                        content_type=content_type,
                        source_url=minutes_url,
                        # OCR is the expensive, restartable part: a fetch that crossed the stop
                        # cutoff must not start up to minutes of scanning (deferred, not failed).
                        ocr_allowed=lambda: ctx.stop is None or not ctx.stop(),
                    )
                    if text_method in {"retry", "deferred"} and not _member_rows(text):
                        # OCR could not run and the native text names nobody; caching that as an
                        # empty roster would hide a scan a healthy later run can read. (Native
                        # text that does hold a roster is kept: it is the document, just short.)
                        if text_method == "retry":
                            # Count the failed attempt so the stage's own backoff spaces it out;
                            # otherwise scans that always time out would take the OCR budget at
                            # the head of every run and starve readable scans behind them. A
                            # budget stop is not a failure and is not counted.
                            ep.minutes_text_attempts += 1
                            ep.minutes_text_last_attempt = datetime.now(UTC).isoformat()
                        stats.defer(
                            "minutes-ocr-retry" if text_method == "retry" else "wall-clock-budget",
                            sample=ep.uid or ep.guid,
                        )
                        continue
                    if text_method == "ocr":
                        stats.quality("minutes-text-ocr")
                    page_count = _pdf_page_count(content) or None
                else:
                    text = cached_text
                    text_method = stored_method
                persist(ep, minutes_url, text, page_count, text_method, now)
            except Exception as exc:
                ep.minutes_text_attempts += 1
                ep.minutes_text_last_attempt = now.isoformat()
                if not _permanent_http_miss(exc):
                    ep.minutes_text_miss = {}  # a non-404 failure breaks the consecutive run
                else:
                    prior = ep.minutes_text_miss or {}
                    count = int(prior.get("count") or 0) if prior.get("url") == minutes_url else 0
                    ep.minutes_text_miss = {"url": minutes_url, "count": count + 1}
                if ep.minutes_text_miss.get("count", 0) >= MINUTES_DEAD_LINK_ATTEMPTS:
                    ep.minutes_text_dead_url = minutes_url
                    stats.quality("minutes-link-dead")
                else:
                    stats.errors.append(f"{ep.uid or ep.guid}: {exc}")

        # GH#2782: archived episodes are outside `_materialize_set`, so their old parsed@<version>
        # roster was never revisited. Re-parse them from the stored minutes text only -- no
        # provider fetch and no OCR -- after the materialized set and within the same stop budget.
        for ep in stale_reparse:
            if ctx.stop is not None and ctx.stop():
                stats.defer("wall-clock-budget", sample=ep.uid or ep.guid)
                continue
            minutes_url = (ep.links or {}).get("minutes")
            if not isinstance(minutes_url, str) or not minutes_url:
                continue
            try:
                stored = _stored_minutes(ctx, ep, expected_url=minutes_url)
            except Exception as exc:
                stats.errors.append(f"{ep.uid or ep.guid}: {exc}")
                continue
            if stored is None:
                # No usable stored extraction for the current URL and archived records are not
                # re-fetched here. Clear the stale lists so speakers cannot use them as a
                # correction constraint, and mark the roster unverified at the current version so
                # the audit stops treating it as a current defect and the stage stops revisiting.
                ep.minutes_roster = []
                ep.minutes_votes = []
                ep.minutes_roster_status = f"unverified@{MINUTES_ROSTER_PARSER_VERSION}"
                stats.quality("minutes-archive-text-unavailable")
                continue
            text, page_count, stored_method = stored
            if ctx.stop is not None and ctx.stop():
                stats.defer("wall-clock-budget", sample=ep.uid or ep.guid)
                continue
            try:
                persist(ep, minutes_url, text, page_count, stored_method, datetime.now(UTC))
            except Exception as exc:
                stats.errors.append(f"{ep.uid or ep.guid}: {exc}")
        return stats


# Consecutive 404/410 answers for one URL before a minutes URL is declared dead. With the
# 1-day-doubling backoff this is about a week of evidence, which absorbs a CMS that flaps.
MINUTES_DEAD_LINK_ATTEMPTS = 3


def _permanent_http_miss(exc: Exception) -> bool:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in (404, 410)


def _previous_same_body(ep: Episode, episodes: list[Episode]) -> Episode | None:
    if not ep.body:
        return None
    candidates = [
        other
        for other in episodes
        if other is not ep and other.body == ep.body and other.published < ep.published
    ]
    if not candidates:
        return None
    latest = max(item.published for item in candidates)
    latest_day_matches = [item for item in candidates if item.published.date() == latest.date()]
    return latest_day_matches[0] if len(latest_day_matches) == 1 else None


def _document_allowed_hosts(city: City) -> tuple[str, ...] | None:
    """The host allowlist a city's document fetches, viewer-wrapped hops included, must pass."""
    from urllib.parse import urlsplit

    from citypods.security import allowed_hosts_for_city, iter_source_urls

    primary = allowed_hosts_for_city(city.provider, city.city_website)
    if primary is None:
        return None
    hosts = list(primary)
    aux_provider = getattr(city, "aux_provider", None)
    if aux_provider:
        aux_hosts = allowed_hosts_for_city(aux_provider, city.city_website)
        if aux_hosts is not None:
            for pattern in aux_hosts:
                if pattern not in hosts:
                    hosts.append(pattern)
        else:
            # Providers without a static allowlist (e.g. onemeeting, civicengage) only constrain
            # their configured source URLs, so admit those exact configured hostnames.
            aux_source = getattr(city, "aux_source", None)
            if isinstance(aux_source, dict):
                for url in iter_source_urls(aux_source):
                    host = (urlsplit(url).hostname or "").lower()
                    if host and host not in hosts:
                        hosts.append(host)
    return tuple(hosts)


def _wrapped_document_hosts(city: City) -> tuple[str, ...]:
    """The city's own website hosts, for a portal viewer that wraps a city-hosted PDF (#2779)."""
    from citypods.security import city_website_hosts

    return city_website_hosts(city.city_website)


def _validated_document_url(city: City, url: str) -> str:
    """Validate provider-derived document URLs before fetching or persisting them."""
    from citypods.security import validate_source_url

    validate_source_url(url, allowed_hosts=_document_allowed_hosts(city), resolve=True)
    return url


def _is_valid_document_url(city: City, url: str) -> bool:
    try:
        _validated_document_url(city, url)
    except ValueError:
        return False
    return True


def _store_document(
    ctx: StageContext,
    source: str,
    uid: str,
    kind: str,
    content: bytes,
    content_type: str = "text/plain",
) -> str | None:
    # DIAGNOSTIC (agenda-extraction storage-recall investigation): every caller of this helper
    # (agenda/backup/minutes-text/votes/roster) only reaches it on a freshly-processed ("ran")
    # episode, so call volume is bounded by that stage's own `ran` count -- never the much larger
    # `reused`/`queued` backlog -- and safe to log unconditionally. Remove once the mismatch
    # between AgendaTextStage's "accepted" quality state and a missing
    # ``links["agenda_text_artifact_key"]`` (chapter_agenda's "missing-agenda-artifact" defer,
    # 100% of the pool as of this investigation) is root-caused.
    if ctx.storage is None:
        print(
            f"[agenda_storage] recall source={source} uid={uid} kind={kind} path=no-storage",
            flush=True,
        )
        return None
    import tempfile
    from pathlib import Path

    key = _document_key(source, uid, kind, content)
    if ctx.storage.exists(key):
        url = ctx.storage.public_url(key)
        print(
            f"[agenda_storage] recall source={source} uid={uid} kind={kind} key={key} "
            f"path=exists bytes={len(content)} url={url!r}",
            flush=True,
        )
        return url
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / kind
        path.write_bytes(content)
        try:
            url = ctx.storage.put_file(key, path, content_type)
        except Exception as exc:
            print(
                f"[agenda_storage] recall source={source} uid={uid} kind={kind} key={key} "
                f"path=put_file-error bytes={len(content)} error={exc!r}",
                flush=True,
            )
            raise
        print(
            f"[agenda_storage] recall source={source} uid={uid} kind={kind} key={key} "
            f"path=put_file bytes={len(content)} url={url!r}",
            flush=True,
        )
        return url


def _document_key(source: str, uid: str, kind: str, content: bytes) -> str:
    import hashlib

    digest = hashlib.sha1(content).hexdigest()[:16]
    return f"documents/{source}/{uid}/{kind}-{digest}"


TRANSCRIPT_PIPELINE_VERSION = "1"
AGENDA_TEXT_PIPELINE_VERSION = "3"
# Bumped 2 -> 3 alongside AgendaTextStage.version (GH#1092). Existing records are gradually
# re-assessed during normal enrichment; old artifacts remain available until a replacement is
# accepted, and suspicious PDFs alone invoke OCR.
AGENDA_BACKUP_PIPELINE_VERSION = "2"
# "2": the payload records the PDF's page count and was produced by the page-aware extractor. A "1"
# payload may be a scan's stray text layer whose density cannot be judged, so it is re-fetched once.
MINUTES_TEXT_PIPELINE_VERSION = "2"


def _stored_minutes(
    ctx: StageContext, ep: Episode, *, expected_url: str | None = None
) -> tuple[str, int | None, str] | None:
    """The minutes text this stage already extracted, its page count and how it was obtained
    ("native" or "ocr"), or None if unusable.

    Re-parsing a stored extraction is what keeps a `MINUTES_ROSTER_PARSER_VERSION` bump cheap:
    the expensive half of this stage is the provider fetch and, for a scanned PDF, OCR -- both of
    which produced this artifact in the first place and neither of which needs repeating when
    only the roster parser changed. None sends the caller back to the provider. With
    ``expected_url``, an artifact for another minutes URL is refused so its text cannot be
    republished under the current one.
    """
    from citypods.agenda_text import (
        classify_agenda_text,
        minutes_text_is_sparse,
        states_members_or_votes,
    )

    key = (ep.links or {}).get("minutes_text_artifact_key")
    if not key or ctx.storage is None:
        return None
    raw = _read_storage_bytes(ctx.storage, str(key))
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode())
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != MINUTES_TEXT_PIPELINE_VERSION:
        return None  # an older extractor's output: its density cannot be judged, so re-fetch
    if expected_url is not None and payload.get("source_url") != expected_url:
        return None
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    page_count = payload.get("page_count")
    page_count = page_count if isinstance(page_count, int) and page_count > 0 else None
    stored_method = payload.get("method")
    method = (
        stored_method if isinstance(stored_method, str) and stored_method == "ocr" else "native"
    )
    # A sparse extraction ("City Council Minutes\nPage 1", one text page over a 40-page scan) is
    # a scan's stray text layer, not the document; reusing it would skip the OCR that can read it.
    # Text that OCR produced was accepted on its confidence, so a short confident scan is reused
    # rather than OCR'd again on every parser upgrade.
    # Native text that states the roll call or votes was accepted on purpose (the extractor skips
    # OCR for it), so it is reused too even when sparse.
    accepted = method == "ocr" or states_members_or_votes(text)
    if not accepted and minutes_text_is_sparse(text, page_count, cached=page_count is None):
        return None
    # A viewer shell ("Loading...") stored as if it were the document would otherwise be re-parsed
    # forever.
    if classify_agenda_text(text) in {"viewer-placeholder", "unpublished-placeholder"}:
        return None
    return text, page_count, method


def _stored_minutes_text(ctx: StageContext, ep: Episode) -> str | None:
    """The stored minutes text alone (see :func:`_stored_minutes`)."""
    stored = _stored_minutes(ctx, ep)
    return stored[0] if stored else None


MINUTES_VOTES_PIPELINE_VERSION = "1"
# Bump when roster extraction changes what it would produce from the same document -- attendance
# patterns, section qualifiers, name validation, title stripping. Cached minutes are otherwise
# reused on the strength of their sidecars existing, so an episode parsed by an older extractor
# would keep its empty or mis-sectioned roster indefinitely, and the audit's "re-run the minutes
# lane" advice would do nothing. A bump re-parses the stored `minutes-text` artifact
# (`_stored_minutes_text`), so it costs one object read per episode rather than a provider fetch
# and an OCR pass; it falls back to a full re-fetch only when that artifact cannot be read, or
# holds a viewer shell instead of the document. "3": re-fetch the shells stored before sibling-host
# Granicus viewer redirects were unwrapped (Pflugerville minutes were all stored as "Loading...").
# "4": prose attendance sentences, line-numbered and "IN PERSON/VIRTUALLY" headings, and names on
# the line below a heading are read now, and generic office fragments ("Council") are dropped.
# "5": scanned titles split at a stray space ("Council Me mber", "Pro Te m") are recognised and
# staff acronyms ("ACM", "CIP") are no longer read as members.
# "6": one titled member per line under a "members present, to-wit:" or bare "Present" heading,
# "Board Members: ..." headings without a status word, "Mayor Pro Tempore"/"Pro-Tem" titles, and
# layout junk ("I)", "|") dropped from names (#2782).
# "7": re-fetch the shells stored before Google viewer redirects to the customer's own
# `<customer>.legistar1.com` file host were unwrapped (Fort Worth minutes, #2779).
# "8": sentence-separated titled members ("PRESENT: Chair A. Vice-Chair B. Commissioners: ..."), a
# list wrapped between a first and last name, a bare "Commissioners:" list beside an "Absent" line,
# organisations/offices ("Community Services Department", "Committee Chairman") dropped from names,
# and speaker-card sentences ("... recognized by Mayor Price but was not present") no longer read
# as absent members (#2782). Re-parsed from the stored text artifact, so no provider fetch.
MINUTES_ROSTER_PARSER_VERSION = "8"
MINUTES_ROSTER_PIPELINE_VERSION = "1"


def _minutes_roster_needs_reparse(ep: Episode) -> bool:
    """True when a stored roster carries an explicit older parser version and minutes URL."""
    raw = str(ep.minutes_roster_status or "")
    if "@" not in raw or not (ep.links or {}).get("minutes"):
        return False
    return raw.rsplit("@", 1)[1] != MINUTES_ROSTER_PARSER_VERSION


KNOWN_TEXT_ALIGN_PIPELINE_VERSION = PROVIDER_ALIGN_PIPELINE_VERSION
PROVIDER_NATIVE_PIPELINE_VERSION = "1"
# Bumped "1"->"2": citypods/diarize.py's DEFAULT_WINDOW_SHIFT_RATIO changed sherpa-onnx's
# pyannote segmentation windowing (0.1 -> 0.3), which changes the actual computation, not just
# bookkeeping -- artifacts diarized under the old default must be re-diarized, not reused.
#
# Bumped "2"->"3", 2026-09-07: `_attach_embeddings` gained the same onnxruntime error-level-
# diagnostic detection `process()` already had -- confirmed live in production (this exact gap,
# on real Denton meetings, before this fix) as five separate episodes each silently accepting a
# corrupted embedding for at least one turn and reporting a normal `speakers_synced=True`
# completion. `process()`'s own check never covers this call, and the segmentation/clustering
# each of those five episodes produced is unaffected (proven, not assumed: `process()`'s
# existing check would have raised and marked them `speakers_error` had the error occurred
# there instead) -- only the corrupted turn(s)' embeddings are at risk, feeding the separate R7
# identity layer. There is no way to know which *other*, already-`speakers_synced=True`
# episodes silently hit this same gap in earlier runs -- the failure mode is silent by
# definition -- so a version bump (not a targeted reprocess of just the five uids caught live
# here) is what actually guarantees every historically-affected episode gets a chance to
# either succeed cleanly or now correctly fail loud, at the cost of also re-diarizing episodes
# that were already fine.
#
# Bumped "3"->"4", 2026-12-30 (review/76 §3): the clustering threshold was tuned against the
# human-labeled gold set (1.05 -> 0.9), and the bump re-diarizes each episode once on an engine
# that also keeps the private sidecar (window voiceprints and clustering tree).
DIARIZE_PIPELINE_VERSION = "4"

# Bumped 1 -> 2: chapter-agenda's model swapped from Mistral Medium to NVIDIA Nemotron 3 Ultra
# (plus Gemini Flash Lite backups), and finalize_agenda_job now runs the GH#1078 recovery-shadow
# layer instead of strict-only validation -- a post-processing behavior change independent of
# which model produced the response. AgendaChapterCandidatesStage.process() now compares both
# AGENDA_PRODUCTION_MODEL and this version against each completed episode's stored artifact
# before reusing it (see the stage's own `is_current_artifact` check), so this bump is what
# actually re-queues the back catalog -- gradually, bounded by the lane's own
# max_dispatches_per_run/daily budget, not instantly. See chapter_titles.py's block comment.
#
# Bumped 2 -> 3: every dispatched agenda job was missing an explicit max_tokens, silently falling
# back to LiteLLMBackend's generic 1024-token default -- far below the 32768 the production model
# was benchmarked at (see chapter_titles.py's AGENDA_OUTPUT_TOKEN_BUDGET). Most responses were
# truncated mid-JSON; a "completed" artifact from before this fix may also just be silently
# undercounting agenda items (the model closing valid-but-incomplete JSON before the token cap),
# not only the ones that errored outright. This bump is what forces `is_current_artifact` to
# treat every pre-fix artifact as stale so the whole catalog gets a fair re-extraction under the
# real budget -- gradually, bounded by the lane's own max_dispatches_per_run/daily budget.
# Combined with AgendaChapterCandidatesStage's finalize-failure state reset (which clears an
# episode wedged in "pending" on a dead recipe instead of leaving it there forever), this is also
# what unsticks the backlog that accumulated from the max_tokens bug.
CHAPTER_AGENDA_PIPELINE_VERSION = "3"
# NOTE: unlike CHAPTER_AGENDA_PIPELINE_VERSION, this constant is NOT wired into the locator job's
# own recipe_hash (build_locator_job's recipe_parts never includes it) -- the real lever for
# forcing a fresh locator recipe is chapter_jobs.py's LOCATOR_PROMPT_VERSION, which IS in the job
# recipe; see its own bump comment for the backfill story. ChapterBoundaryLocatorStage.process()
# now has its own is_current_locator_artifact check (mirroring chapter-agenda's is_current_artifact
# against LOCATOR_MODEL/LOCATOR_PROMPT_VERSION, not this constant), so a LOCATOR_PROMPT_VERSION
# bump does correctly force re-extraction of historical "completed" locator results, the same way
# a CHAPTER_AGENDA_PIPELINE_VERSION bump does for chapter-agenda's own catalog.
CHAPTER_LOCATOR_PIPELINE_VERSION = "1"

# MIME types used for the <podcast:transcript> tag and the stored object's content-type.
# Public (imported by citypods.feeds) so the feed tag and the stored object never disagree.
TRANSCRIPT_MIME = {
    "vtt": "text/vtt",
    "srt": "application/x-subrip",
    "json": "application/json",
    "txt": "text/plain",
}


def _transcript_spec_hash(content: bytes) -> str:
    """Hash of the inputs that determine a transcript's bytes: the fetched *content* + version.

    Keyed on the content, not the provider URL — mirroring how ``audio_spec_hash`` deliberately
    excludes the tokenized/expiring source URL. A rotated download token (Swagit/CivicClerk can
    hand back a signed URL) thus produces the *same* key for identical bytes, so a cold-cache or
    post-GC re-fetch reuses the object instead of orphaning a near-duplicate."""
    import hashlib

    digest = hashlib.sha1(content).hexdigest()
    spec = {"v": TRANSCRIPT_PIPELINE_VERSION, "content": digest}
    blob = json.dumps(spec, separators=(",", ":"), sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


def _provider_transcript_spec_hash(content: bytes) -> str:
    """Raw provider document byte identity, deliberately independent of transcript recipes."""
    import hashlib

    return hashlib.sha1(content).hexdigest()[:12]


def _transcript_object_key(src_key: str, uid: str, spec: str, fmt: str) -> str:
    return f"transcripts/{src_key}/{uid}-{spec}.{fmt}"


def _provider_transcript_object_key(src_key: str, uid: str, spec: str, fmt: str) -> str:
    return f"transcripts/{src_key}/{uid}-provider-{spec}.{fmt}"


def _provider_align_spec_hash(ep: Episode, artifact: dict) -> str:
    tl_digest = timeline_digest(ep.timeline, ep.sources) if ep.timeline is not None else ""
    spec = {
        "v": PROVIDER_ALIGN_PIPELINE_VERSION,
        "provider": artifact.get("spec_hash"),
        "text": artifact.get("text_hash"),
        "model": artifact.get("model"),
        "timeline": tl_digest,
        "repair": timeline_audio_repair_token(ep, REPAIR_TRANSCRIPT_REGENERATE),
    }
    blob = json.dumps(spec, separators=(",", ":"), sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


def _provider_align_object_key(src_key: str, uid: str, spec: str) -> str:
    return f"transcripts/{src_key}/{uid}-provider-align-{spec}.vtt"


def _provider_align_words_object_key(src_key: str, uid: str, spec: str) -> str:
    return f"transcripts/{src_key}/{uid}-provider-align-{spec}.words.json"


def _provider_native_words_object_key(src_key: str, uid: str, spec: str) -> str:
    return f"transcripts/{src_key}/{uid}-provider-native-{spec}.words.json"


_VTT_WORD_TIMESTAMP_RE = re.compile(r"<(?P<time>(?:(?:\d{2}:)?\d{2}:\d{2})[\.,]\d{3})>")
_SWAGIT_INLINE_TIMESTAMP_RE = re.compile(
    r"^\s*\[\s*(?P<time>\d{1,2}:\d{2}(?::\d{2}(?:[\.,]\d{1,3})?)?)\s*\]\s*$"
)
_SWAGIT_COARSE_MAX_GAP_SECONDS = 15 * 60


def _has_word_timing_vtt(content: bytes) -> bool:
    """Return whether a WebVTT source contains inline word timestamps.

    Cue timestamps alone are not sufficient for the downstream word-boundary features.  WebVTT
    word timing is represented by inline ``<HH:MM:SS.mmm>`` tags inside cue text; SRT never
    qualifies for the provider-native path.
    """
    if not content.lstrip().startswith(b"WEBVTT"):
        return False
    return any(_VTT_WORD_TIMESTAMP_RE.finditer(content.decode("utf-8-sig", errors="replace")))


def _provider_alignment_artifact_is_reusable(artifact: dict) -> bool:
    """Return whether a computed provider alignment has the current WhisperX recipe."""
    return artifact.get("align_pipeline_version") == PROVIDER_ALIGN_PIPELINE_VERSION


def _provider_alignment_source_format(registry: object) -> str | None:
    """Return the source format selected by the provider registry, if one is available."""
    if not isinstance(registry, dict):
        return None
    for artifact in (registry.get("candidate"), registry.get("known_good")):
        if isinstance(artifact, dict) and artifact.get("key"):
            source_format = str(artifact.get("format") or "").lower()
            return source_format or None
    return None


def _provider_vtt_words_json(content: bytes, *, basis: str = "served") -> bytes | None:
    """Convert inline word-timed VTT into the shared word-sidecar shape.

    Provider VTTs vary in whether every word has an explicit marker.  When markers exist, words
    between adjacent markers are distributed over that interval; this is only used for the
    provider-native preserve path, never for the computed provider-alignment path.
    """
    if not _has_word_timing_vtt(content):
        return None
    cues = _parse_timed_transcript(content, "vtt")
    out_segments: list[dict] = []
    for cue in cues:
        raw = str(cue.get("text") or "")
        markers = list(_VTT_WORD_TIMESTAMP_RE.finditer(raw))
        if not markers:
            continue
        words: list[dict] = []
        chunks: list[tuple[float, float, str]] = []
        # Providers commonly timestamp the *second* word onward.  Keep the leading words and
        # distribute them between the cue start and the first explicit marker.
        first_start = _parse_transcript_time(markers[0].group("time"))
        chunks.append((float(cue["start"]), first_start, raw[: markers[0].start()]))
        for index, marker in enumerate(markers):
            start = _parse_transcript_time(marker.group("time"))
            end = (
                _parse_transcript_time(markers[index + 1].group("time"))
                if index + 1 < len(markers)
                else float(cue["end"])
            )
            text = raw[
                marker.end() : markers[index + 1].start() if index + 1 < len(markers) else None
            ]
            chunks.append((start, end, text))
        for start, end, text in chunks:
            tokens = text.replace("\n", " ").split()
            if not tokens:
                continue
            end = max(start, end)
            step = (end - start) / len(tokens)
            for token_index, token in enumerate(tokens):
                word_start = start + step * token_index
                word_end = (
                    end if token_index + 1 == len(tokens) else start + step * (token_index + 1)
                )
                words.append({"w": token, "s": round(word_start, 3), "e": round(word_end, 3)})
        if words:
            plain = _VTT_WORD_TIMESTAMP_RE.sub("", raw).replace("\n", " ").strip()
            out_segments.append(
                {
                    "start": round(float(cue["start"]), 3),
                    "end": round(float(cue["end"]), 3),
                    "text": plain,
                    "words": words,
                }
            )
    if not out_segments:
        return None
    return json.dumps(
        {"schema": "2", "basis": basis, "segments": out_segments},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _provider_source_text(content: bytes, fmt: str) -> str:
    """Extract provider wording for the full aligner."""
    if fmt in {"vtt", "srt"}:
        joined = "\n".join(
            str(cue.get("text") or "") for cue in _parse_timed_transcript(content, fmt)
        )
        joined = _VTT_WORD_TIMESTAMP_RE.sub("", joined)
        return _preprocess_align_text(joined)
    return _preprocess_align_text(content.decode("utf-8", errors="replace"))


def _provider_source_duration_hint(ep: Episode) -> float | None:
    """Return a source-clock duration suitable for closing a coarse transcript window."""
    duration = episode_source_duration_seconds(ep)
    if duration is not None:
        return duration
    if ep.timeline is not None:
        source_ends = [
            float(segment.source_end)
            for segment in ep.timeline.segments
            if segment.kind == "source" and segment.source_end is not None
        ]
        if source_ends:
            return max(source_ends)
        return None
    return episode_served_duration_seconds(ep)


def _parse_swagit_coarse_cues(ep: Episode, content: bytes) -> list[dict]:
    """Parse Swagit's standalone bracket timestamps into source-time cue windows.

    Swagit TXT transcripts put a timestamp on its own line, usually about every five minutes,
    rather than using VTT/SRT ``start --> end`` cues.  These are useful as broad alignment
    windows, but only when there are at least two monotonic anchors and a known source duration to
    close the final window.  Agenda/section lines are structural annotations, not spoken text, so
    standalone bracketed lines are removed from each block.
    """
    text = content.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    anchors: list[tuple[float, list[str]]] = []
    for raw in text.split("\n"):
        line = raw.strip()
        match = _SWAGIT_INLINE_TIMESTAMP_RE.fullmatch(line)
        if match:
            try:
                timestamp = _parse_transcript_time(match.group("time"))
            except (TypeError, ValueError):
                return []
            anchors.append((timestamp, []))
            continue
        if not anchors:
            # This excludes the provider disclaimer and any leading agenda heading before the
            # first timed block. The first marker is the first reliable audio anchor.
            continue
        if line.startswith("[") and line.endswith("]"):
            continue
        anchors[-1][1].append(raw.rstrip())

    if len(anchors) < 2:
        return []
    duration = _provider_source_duration_hint(ep)
    if duration is None or duration <= 0:
        return []

    cues: list[dict] = []
    for index, (start, lines) in enumerate(anchors):
        end = anchors[index + 1][0] if index + 1 < len(anchors) else duration
        if start < 0 or end <= start or end > duration + 1.0:
            return []
        if end - start > _SWAGIT_COARSE_MAX_GAP_SECONDS:
            return []
        block = _preprocess_align_text("\n".join(lines))
        if block:
            cues.append({"start": float(start), "end": float(end), "text": block})

    # A single usable block is no better than full alignment: it provides no meaningful search
    # partition, so deliberately use the existing safe fallback.
    return cues if len(cues) >= 2 else []


def _provider_transcript_history(history: object, *, limit: int = 5) -> list[dict]:
    if not isinstance(history, list):
        return []
    return [item for item in history if isinstance(item, dict)][:limit]


# Swagit transcript discovery is a cheap HTTP operation, but the catalog is large and many old
# meetings have no transcript endpoint. Persisted probe state keeps those known misses out of every
# subsequent run while still allowing a provider to add transcripts later.
SWAGIT_TRANSCRIPT_ABSENT_BACKOFF_BASE = timedelta(days=7)
SWAGIT_TRANSCRIPT_ABSENT_BACKOFF_MAX = timedelta(days=90)
SWAGIT_TRANSCRIPT_ERROR_BACKOFF_BASE = timedelta(days=1)
SWAGIT_TRANSCRIPT_ERROR_BACKOFF_MAX = timedelta(days=7)
SWAGIT_TRANSCRIPT_AVAILABLE_RECHECK = timedelta(days=30)


def _provider_transcript_probe(ep: Episode) -> dict:
    """Return the persisted Swagit/provider transcript probe envelope, if valid."""
    registry = ep.provider_transcript or {}
    probe = registry.get("probe") if isinstance(registry, dict) else None
    return dict(probe) if isinstance(probe, dict) else {}


def _provider_transcript_probe_due(ep: Episode, *, url: str | None, now: datetime) -> bool:
    """Return whether a provider transcript URL should be fetched again."""
    probe = _provider_transcript_probe(ep)
    if not probe:
        # Pre-probe records already carry checked_at on their candidate/known-good artifact. Treat
        # that as a successful check so the rollout does not immediately re-download every old
        # provider transcript merely because the probe envelope was introduced later.
        registry = ep.provider_transcript or {}
        for artifact in (
            registry.get("candidate"),
            registry.get("known_good"),
        ):
            if not isinstance(artifact, dict) or (url and artifact.get("url") != url):
                continue
            checked_at = _parse_iso_utc(artifact.get("checked_at"))
            if checked_at is not None:
                return now >= checked_at + SWAGIT_TRANSCRIPT_AVAILABLE_RECHECK
        return True
    if url and probe.get("url") != url:
        return True
    next_retry = _parse_iso_utc(probe.get("next_retry_at"))
    return next_retry is None or now >= next_retry


def _record_provider_transcript_probe(
    ep: Episode,
    *,
    url: str,
    status: str,
    now: datetime,
    status_code: int | None = None,
) -> None:
    """Persist provider transcript probe status and its next retry time."""
    registry = dict(ep.provider_transcript or {})
    prior = registry.get("probe") if isinstance(registry.get("probe"), dict) else {}
    same_url = prior.get("url") == url
    attempts = int(prior.get("attempts") or 0) if same_url else 0
    if status == "available":
        attempts = 0
        delay = SWAGIT_TRANSCRIPT_AVAILABLE_RECHECK
    elif status == "absent":
        attempts += 1
        delay = _capped_exponential_backoff(
            SWAGIT_TRANSCRIPT_ABSENT_BACKOFF_BASE,
            SWAGIT_TRANSCRIPT_ABSENT_BACKOFF_MAX,
            attempts,
        )
    else:
        attempts += 1
        delay = _capped_exponential_backoff(
            SWAGIT_TRANSCRIPT_ERROR_BACKOFF_BASE,
            SWAGIT_TRANSCRIPT_ERROR_BACKOFF_MAX,
            attempts,
        )
    registry["probe"] = {
        "url": url,
        "status": status,
        "status_code": status_code,
        "attempts": attempts,
        "checked_at": now.isoformat(),
        "next_retry_at": (now + delay).isoformat(),
    }
    ep.provider_transcript = registry


def _claim_provider_transcript_probe(ctx: StageContext, source: str) -> bool:
    """Atomically consume one per-source provider probe from this build's shared budget."""
    with ctx.provider_transcript_probe_lock:
        remaining = ctx.provider_transcript_probe_remaining.setdefault(
            source, max(0, ctx.provider_transcript_probes_per_source)
        )
        if remaining <= 0:
            return False
        ctx.provider_transcript_probe_remaining[source] = remaining - 1
        return True


def _provider_transcript_artifact(
    *,
    source_url: str,
    key: str,
    hosted_url: str,
    spec: str,
    fmt: str,
    synced: bool,
    word_timed: bool = False,
    now: str,
    status: str,
) -> dict:
    return {
        "url": source_url,
        "key": key,
        "hosted_url": hosted_url,
        "spec_hash": spec,
        "format": fmt,
        "basis": "source:s0",
        "synced": synced,
        "word_timed": word_timed,
        "confidence": None,
        "checked_at": now,
        "fetched_at": now,
        "status": status,
    }


def _provider_transcript_promote_candidate(ep: Episode, artifact: dict) -> None:
    """Attach a newly-fetched provider document as the current candidate.

    PT-PR2 deliberately does not promote candidates to ``known_good``; PT-PR5's
    alignment/scoring path owns that decision. Keep replaced candidates in bounded history so
    operators can roll back once the scoring stages exist.
    """
    registry = dict(ep.provider_transcript or {})
    current_candidate = registry.get("candidate")
    history = _provider_transcript_history(registry.get("history"))
    if (
        isinstance(current_candidate, dict)
        and current_candidate.get("key")
        and current_candidate.get("spec_hash") != artifact.get("spec_hash")
    ):
        history.insert(0, current_candidate)
    registry["candidate"] = artifact
    registry["history"] = history[:5]
    ep.provider_transcript = registry


def _provider_transcript_note_checked(
    ep: Episode, spec_hash: str, source_url: str, *, now: str
) -> bool:
    """Update checked_at for an unchanged provider transcript registry entry.

    Returns True when an existing current entry covered ``spec_hash``.
    """
    registry = dict(ep.provider_transcript or {})
    for slot in ("candidate", "known_good"):
        artifact = registry.get(slot)
        if isinstance(artifact, dict) and artifact.get("spec_hash") == spec_hash:
            artifact = dict(artifact)
            artifact["url"] = source_url
            artifact["checked_at"] = now
            artifact["status"] = "unchanged"
            registry[slot] = artifact
            if slot == "known_good":
                candidate = registry.get("candidate")
                if (
                    isinstance(candidate, dict)
                    and candidate.get("key")
                    and candidate.get("spec_hash") != spec_hash
                ):
                    history = _provider_transcript_history(registry.get("history"))
                    history.insert(0, candidate)
                    registry["history"] = history[:5]
                    registry.pop("candidate", None)
            ep.provider_transcript = registry
            return True
    return False


def _parse_transcript_time(raw: str) -> float:
    raw = raw.strip().replace(",", ".")
    parts = raw.split(":")
    if len(parts) == 2:
        hours = 0
        minutes, seconds = parts
    elif len(parts) == 3:
        hours, minutes, seconds = parts
    else:
        raise ValueError(f"invalid transcript timestamp {raw!r}")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _format_vtt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    return f"{hours:02d}:{minutes:02d}:{secs:06.3f}"


def _parse_timed_transcript(content: bytes, fmt: str) -> list[dict]:
    text = content.decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    cues: list[dict] = []
    pending: dict | None = None
    cue_text: list[str] = []

    def flush() -> None:
        nonlocal pending, cue_text
        if pending is not None and cue_text:
            cues.append({**pending, "text": "\n".join(cue_text).strip()})
        pending = None
        cue_text = []

    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            flush()
            continue
        if line == "WEBVTT" or line.startswith(("NOTE", "STYLE", "REGION")):
            continue
        if fmt == "srt" and line.isdigit() and pending is None:
            continue
        if "-->" in line:
            flush()
            start_raw, end_raw = line.split("-->", 1)
            end_raw = end_raw.strip().split()[0]
            pending = {
                "start": _parse_transcript_time(start_raw.strip().split()[-1]),
                "end": _parse_transcript_time(end_raw),
            }
            continue
        if pending is not None:
            cue_text.append(raw.rstrip())
    flush()
    return cues


def _served_duration_hint(ep: Episode) -> float | None:
    if ep.timeline is not None and ep.timeline.segments:
        return ep.timeline.segments[-1].served_end
    served = episode_served_duration_seconds(ep)
    if served is not None:
        return served
    return episode_source_duration_seconds(ep)


def _edited_timeline_served_duration(ep: Episode) -> float | None:
    if ep.timeline is None or timeline_digest(ep.timeline, ep.sources) == "":
        return None
    return edl_duration(ep.timeline)


def _remap_provider_cues(ep: Episode, cues: list[dict]) -> tuple[list[dict], float | None]:
    if not cues:
        return [], None
    total_duration = sum(max(0.0, c.get("end", 0.0) - c.get("start", 0.0)) for c in cues)
    if ep.timeline is None or timeline_digest(ep.timeline, ep.sources) == "":
        return [dict(c) for c in cues], 1.0
    source_id = ep.sources[0].id if ep.sources else "s0"
    remapped = remap(
        ep.timeline,
        cues,
        source_id=source_id,
        clamp_to=_served_duration_hint(ep),
    )
    remapped = [c for c in remapped if c.get("end") is not None and c["end"] > c["start"]]
    if total_duration > 0:
        kept_duration = sum(max(0.0, c["end"] - c["start"]) for c in remapped)
        confidence = max(0.0, min(1.0, kept_duration / total_duration))
    else:
        confidence = max(0.0, min(1.0, len(remapped) / len(cues)))
    return remapped, confidence


def _provider_alignment_inputs(
    ep: Episode, content: bytes, fmt: str
) -> tuple[str, list[dict] | None]:
    """Return provider alignment text and served-time cue windows when available.

    Provider VTT/SRT timestamps are based on the source recording.  The hosted audio may instead
    be an edited/served timeline, so remap the cue windows before giving them to stable-ts.  Keep
    the cleaned cue text alongside each window so ``align_words()`` receives the exact wording
    represented by those windows. Swagit's TXT format gets the same treatment when its standalone
    ``[HH:MM:SS]`` anchors form valid coarse windows. A malformed/empty cue set deliberately
    returns plain text and ``None`` so the caller uses the slower, unconstrained ``align()`` path.
    """
    if fmt == "txt":
        coarse = _parse_swagit_coarse_cues(ep, content)
        if coarse:
            remapped, _confidence = _remap_provider_cues(ep, coarse)
            timed_segments = [
                {
                    "start": float(cue["start"]),
                    "end": float(cue["end"]),
                    "text": str(cue.get("text") or "").strip(),
                }
                for cue in remapped
                if cue.get("text") and cue.get("start") is not None and cue.get("end") is not None
            ]
            timed_segments = [cue for cue in timed_segments if cue["end"] > cue["start"]]
            if len(timed_segments) >= 2:
                return "\n".join(cue["text"] for cue in timed_segments), timed_segments
        return _provider_source_text(content, fmt), None

    if fmt not in {"vtt", "srt"}:
        return _provider_source_text(content, fmt), None

    prepared: list[dict] = []
    for cue in _parse_timed_transcript(content, fmt):
        text = _VTT_WORD_TIMESTAMP_RE.sub("", str(cue.get("text") or "")).strip()
        text = _preprocess_align_text(text)
        start = cue.get("start")
        end = cue.get("end")
        if not text or start is None or end is None or float(end) <= float(start):
            continue
        prepared.append({"start": float(start), "end": float(end), "text": text})

    if not prepared:
        return _provider_source_text(content, fmt), None

    remapped, _confidence = _remap_provider_cues(ep, prepared)
    timed_segments = [
        {
            "start": float(cue["start"]),
            "end": float(cue["end"]),
            "text": str(cue.get("text") or "").strip(),
        }
        for cue in remapped
        if cue.get("text") and cue.get("start") is not None and cue.get("end") is not None
    ]
    timed_segments = [cue for cue in timed_segments if cue["end"] > cue["start"]]
    if not timed_segments:
        return _provider_source_text(content, fmt), None
    return "\n".join(cue["text"] for cue in timed_segments), timed_segments


def _provider_alignment_sections(ep: Episode, content: bytes, fmt: str) -> list[dict]:
    """Prepare provider wording and served-time windows for WhisperX alignment."""
    source_id = ep.sources[0].id if ep.sources else None
    if fmt in {"vtt", "srt"}:
        text = "\n".join(
            _VTT_WORD_TIMESTAMP_RE.sub("", str(cue.get("text") or ""))
            for cue in _parse_timed_transcript(content, fmt)
        )
    else:
        text = content.decode("utf-8-sig", errors="replace")
    return provider_sections(
        text,
        duration=episode_served_duration_seconds(ep),
        source_duration=episode_source_duration_seconds(ep),
        timeline=ep.timeline,
        source_id=source_id,
    )


def _alignment_input_hash(text: str, timed_segments: list[dict] | None = None) -> str:
    """Hash wording plus constrained windows so timing changes invalidate alignment artifacts."""
    if not timed_segments:
        # Preserve the existing recipe for untimed/plain-text alignment, so introducing the
        # constrained path does not invalidate every historical full-alignment artifact.
        return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    payload: object = {"text": text, "timed_segments": timed_segments}
    blob = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]


def _provider_cues_to_vtt(cues: list[dict]) -> bytes:
    lines = ["WEBVTT", ""]
    for cue in cues:
        lines.append(f"{_format_vtt_time(cue['start'])} --> {_format_vtt_time(cue['end'])}")
        lines.extend(str(cue.get("text") or "").splitlines() or [""])
        lines.append("")
    return ("\n".join(lines)).encode("utf-8")


def _confidence_rank(value: object) -> float:
    if value is None:
        return -1.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return -1.0


def _provider_align_candidate_wins(candidate: dict, known_good: dict | None) -> bool:
    if not known_good:
        return True
    return _confidence_rank(candidate.get("confidence")) >= _confidence_rank(
        known_good.get("confidence")
    )


def _provider_transcript_set_known_good(ep: Episode, artifact: dict) -> None:
    registry = dict(ep.provider_transcript or {})
    history = _provider_transcript_history(registry.get("history"))
    current_known = registry.get("known_good")
    if (
        isinstance(current_known, dict)
        and current_known.get("key")
        and current_known.get("spec_hash") != artifact.get("spec_hash")
    ):
        history.insert(0, current_known)
    registry["known_good"] = artifact
    registry.pop("candidate", None)
    registry["history"] = history[:5]
    ep.provider_transcript = registry


def _provider_transcript_reject_candidate(ep: Episode, artifact: dict) -> None:
    registry = dict(ep.provider_transcript or {})
    history = _provider_transcript_history(registry.get("history"))
    rejected = {**artifact, "status": "rejected"}
    history.insert(0, rejected)
    registry["history"] = history[:5]
    registry.pop("candidate", None)
    ep.provider_transcript = registry


def _read_storage_bytes(storage, key: str) -> bytes | None:
    if not key or not storage.exists(key) or not hasattr(storage, "get_file"):
        return None
    import tempfile as _tmp

    with _tmp.TemporaryDirectory() as t:
        local_path = Path(t) / "provider-transcript"
        if not storage.get_file(key, local_path):
            return None
        return local_path.read_bytes()


def _judge_storage_uses_b2_cdn(storage) -> bool:
    from citypods.storage.public_read import supports_public_cdn

    return supports_public_cdn(storage)


def _read_judge_transcript_bytes(storage, key, session, metrics, *, prefer_cdn=True):
    """Read public transcript content and verify provider keys before accepting CDN bytes."""
    from citypods.storage.public_read import read_immutable_public_bytes

    provider_hash = re.search(r"-provider-([0-9a-f]{12})\.[^.]+$", key.rsplit("/", 1)[-1])

    def validate(data):
        return not provider_hash or hashlib.sha1(data).hexdigest().startswith(
            provider_hash.group(1)
        )

    read = getattr(storage, "read_immutable_public_bytes", None)
    if read is None:
        return read_immutable_public_bytes(
            storage, key, session, metrics, prefer_cdn=prefer_cdn, validate=validate
        )
    return read(key, session, metrics, prefer_cdn=prefer_cdn, validate=validate)


@lru_cache(maxsize=4)
def _stored_roster_rows(path: Path, _mtime_ns: int) -> tuple:
    """Minutes rosters of one source's records file, cached until the file changes."""
    from citypods.records import load_records

    return tuple(roster_rows(load_records(path.parent.parent.parent, path.parent.name).values()))


def _published_iso(ep: Episode) -> str:
    published = getattr(ep, "published", None)
    return published.isoformat() if published else ""


def asr_vocabulary(
    ep: Episode, storage, rows: Iterable[tuple[str, str, tuple[str, ...]]]
) -> AsrVocabulary:
    """Hotword inputs for one fresh ASR run. Missing agenda or minutes just means fewer names."""
    key = (getattr(ep, "links", None) or {}).get("agenda_text_artifact_key")
    agenda = b""
    if key:
        try:
            agenda = _read_storage_bytes(storage, key) or b""
        except Exception as exc:  # noqa: BLE001 - vocabulary is a hint, never a reason to fail ASR
            print(f"[enrich] asr vocabulary agenda unavailable key={key}: {exc}", flush=True)
    return AsrVocabulary(
        roster=prior_roster(rows, getattr(ep, "body", None), _published_iso(ep)),
        agenda_text=agenda.decode("utf-8", "replace"),
    )


def source_roster_rows(state_dir: Path | None, src_key: str, episodes: Iterable[Episode]) -> tuple:
    """Roster rows from the persisted source archive, else from the episodes in hand."""
    if state_dir is not None:
        from citypods.records import records_path

        path = records_path(Path(state_dir), src_key)
        try:
            if path.exists():
                return _stored_roster_rows(path, path.stat().st_mtime_ns)
        except (OSError, ValueError) as exc:  # a names hint must never strand an ASR slot
            print(f"[enrich] asr vocabulary roster unavailable source={src_key}: {exc}", flush=True)
    return tuple(
        roster_rows(
            {
                "body": getattr(e, "body", None),
                "published": _published_iso(e),
                "minutes_roster": {"members": getattr(e, "minutes_roster", None)},
            }
            for e in episodes
        )
    )


def _asr_object_key(src_key: str, uid: str, recipe: str) -> str:
    """ASR keys use an ``asr-`` infix to distinguish them from provider content-hash keys."""
    return f"transcripts/{src_key}/{uid}-asr-{recipe}.vtt"


def _asr_words_object_key(src_key: str, uid: str, recipe: str) -> str:
    """Word-level JSON sidecar key (H12), paired with the ASR VTT key for the same recipe."""
    return f"transcripts/{src_key}/{uid}-asr-{recipe}.words.json"


def _asr_recipe_hash(
    city: City,
    ep: Episode,
    align_hash: str | None,
    *,
    align_model: str | None = None,
    interpolate_method: str | None = None,
) -> str:
    """ASR recipe hash keyed on transcript media/timeline inputs, not audio-byte recipes."""
    return asr_mod.asr_spec_hash(
        transcript_media_hash(ep),
        city.asr_model,
        align_hash,
        KNOWN_TEXT_ALIGN_PIPELINE_VERSION if align_hash is not None else ASR_PIPELINE_VERSION,
        language=city.asr_language or None,
        compute_type=city.asr_compute_type,
        beam_size=city.asr_beam_size,
        initial_prompt=asr_initial_prompt(city.podcast_author, ep.body, ep.title),
        align_model=align_model,
        interpolate_method=interpolate_method,
    )


def _copy_storage_object(storage, src_key: str, dest_key: str, content_type: str) -> str:
    """Copy one storage object by download+upload; return copied/already-present/missing."""
    if storage.exists(dest_key):
        return "already-present"
    if not storage.exists(src_key) or not hasattr(storage, "get_file"):
        return "missing"
    import tempfile as _tmp

    with _tmp.TemporaryDirectory() as t:
        local_path = Path(t) / dest_key.rsplit("/", 1)[-1]
        if not storage.get_file(src_key, local_path):
            return "missing"
        storage.put_file(dest_key, local_path, content_type)
    return "copied"


def _adopt_asr_keys(ep: Episode, storage, asr_key: str, words_key: str, recipe: str) -> None:
    ep.transcript_key = asr_key
    ep.transcript_hosted_url = storage.public_url(asr_key)
    ep.transcript_words_key = words_key
    ep.transcript_words_url = storage.public_url(words_key)
    ep.transcript_spec_hash = recipe
    ep.transcript_pipeline_version = ASR_PIPELINE_VERSION
    ep.transcript_format = "vtt"
    ep.transcript_basis = "served"
    ep.transcript_synced = True
    ep.transcript_text_source = "asr"
    ep.transcript_timing_source = "computed"
    ep.transcript_selection = "asr"
    _reset_asr_timeout_backoff(ep)


def _preprocess_align_text(text: str) -> str:
    """Extract spoken dialogue from a meeting-minutes source transcript.

    Provider transcripts (CivicClerk, etc.) are *minutes documents*, not pure
    speech transcripts.  They include agenda headers, speaker attribution labels
    (``COUNCIL MEMBER SMITH:``), coarse timestamps, motion/vote boilerplate, and
    legal text that was never spoken aloud.  Passing that verbatim to a known-text aligner
    causes ~50 % alignment failures because half the words don't appear in the audio.

    Strategy:
    - Lines that are pure timestamps (``[00:15:23]`` / ``00:15:23``) → drop
    - Speaker-label prefix on a line (``ALL CAPS NAME:``) → strip the label, keep the rest
    - Lines that are entirely ALL-CAPS with no lower-case → likely headers, drop
    - Very short lines (≤ 2 words after stripping) → drop (vote tallies, "Aye", "No", etc.)
    - Strip inline timestamps embedded mid-sentence

    Returns the cleaned spoken-only text as a single space-joined string.  Returns
    the original text unchanged if the cleaned result is < 20 % of the original
    word count (safety valve: the transcript may not be minutes-style).
    """
    import re

    lines_out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        # Drop pure-timestamp lines: [HH:MM:SS], HH:MM:SS, HH:MM, etc.
        if re.fullmatch(r"\[?\d{1,2}:\d{2}(:\d{2})?\]?", s):
            continue
        # Drop ALL-CAPS-only lines (agenda headers, section dividers)
        if s == s.upper() and re.search(r"[A-Z]", s):
            continue
        # Strip inline timestamps
        s = re.sub(r"\[?\d{1,2}:\d{2}(:\d{2})?\]?", "", s).strip()
        # Strip leading speaker-attribution label: "FIRSTNAME LASTNAME:" or "DR. NAME:"
        s = re.sub(r"^[A-Z][A-Z\s\.\-]+:\s*", "", s).strip()
        # Skip very short residuals (single words, vote tallies)
        if len(s.split()) <= 2:
            continue
        lines_out.append(s)

    cleaned = "\n".join(lines_out)
    orig_words = len(text.split())
    clean_words = len(cleaned.split())
    # Safety valve: if we stripped > 80 % of the words the heuristics were too aggressive —
    # return the original so alignment at least gets something to work with.
    if orig_words > 0 and clean_words < orig_words * 0.20:
        return text
    return cleaned


def _detect_format(content: bytes) -> str:
    head = content[:512].decode("utf-8", errors="replace").strip()
    if head.startswith("WEBVTT"):
        return "vtt"
    if re.search(r"\d{2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}", head):
        return "srt"
    return "txt"


@contextmanager
def _download_audio(url: str):
    """Download the hosted audio to a temp file, yield the Path, then clean up.

    Uses a plain ``requests`` session (not ``make_session``) because hosted M4A files routinely
    exceed the 64 MiB ``MAX_RESPONSE_BYTES`` cap that ``make_session`` enforces on Content-Length.
    ``_download_audio_file`` retains the SSRF guard by validating the initial URL and every manual
    redirect hop before issuing the streaming request.
    """
    import tempfile as _tmp2

    with _tmp2.TemporaryDirectory() as t:
        dest = Path(t) / "audio.m4a"
        _download_audio_file(url, dest)
        yield dest


# Public alias for cross-module callers (bench.py's asr-bench command, CR2-CP-39) — the
# underscore name stays the internal one this module's own callers use.
download_hosted_audio = _download_audio


# Mid-stream connection drops (observed as ChunkedEncodingError wrapping IncompleteRead) during
# the multi-hundred-MB hosted-audio fetch — a transient blip on the CDN/storage side, not a bad
# URL. ``make_session()``'s urllib3 Retry only covers the initial connect/response, not a read
# that fails partway through ``iter_content()``, so retry the whole download here instead.
_AUDIO_DOWNLOAD_MAX_ATTEMPTS = 4
_AUDIO_DOWNLOAD_BACKOFF_SECONDS = 2.0

# Hosted audio is our own transcoded output (mono AAC, capped at 96 kbps — see media.py's
# ``max_kbps=96`` default), not raw provider media, so a legitimate file is small: even an extreme
# ~24h meeting tops out well under 1 GiB at that bitrate. Bound the stream so a malformed/hung
# response can't fill disk across the retry attempts above (each attempt reopens ``dest`` in "wb",
# so a capped attempt never leaves more than one over-cap file on disk).
_MAX_HOSTED_AUDIO_BYTES = 1_073_741_824  # 1 GiB


class HostedAudioTooLargeError(RuntimeError):
    """Hosted-audio stream exceeded the configured cap; this is not retried."""


class HostedAudioDownloadTimeout(RuntimeError):
    """Hosted-audio download exceeded its wall-clock budget; this is not retried."""


def _download_audio_file(
    url: str,
    dest: Path,
    *,
    max_attempts: int = _AUDIO_DOWNLOAD_MAX_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
    deadline_seconds: float | None = None,
) -> None:
    """Download hosted audio to ``dest``.

    ``deadline_seconds`` bounds the whole call (all attempts). requests' ``timeout`` only limits
    the gap between bytes, so a server that trickles data could otherwise hold a caller forever.
    """
    import requests as _req

    from citypods.http import USER_AGENT, clamped_retry_after_seconds

    redirect_statuses = {301, 302, 303, 307, 308}
    last: Exception | None = None
    deadline = None if deadline_seconds is None else time.monotonic() + deadline_seconds

    def _check_deadline() -> None:
        if deadline is not None and time.monotonic() > deadline:
            raise HostedAudioDownloadTimeout(
                f"hosted audio download exceeded {deadline_seconds:.0f}s: {url}"
            )

    for attempt in range(max_attempts):
        _check_deadline()
        try:
            with _req.Session() as sess:
                sess.headers["User-Agent"] = USER_AGENT
                current_url = url
                redirects_followed = 0
                retry_download = False
                while True:
                    validate_source_url(current_url, resolve=True)
                    r = sess.get(
                        current_url,
                        timeout=300,
                        stream=True,
                        allow_redirects=False,
                    )
                    if getattr(r, "status_code", None) in redirect_statuses:
                        location = getattr(r, "headers", {}).get("Location")
                        if not location:
                            close = getattr(r, "close", None)
                            if close is not None:
                                close()
                            raise _req.exceptions.HTTPError(
                                "redirect response missing Location header", response=r
                            )
                        if redirects_followed >= MAX_REDIRECTS:
                            close = getattr(r, "close", None)
                            if close is not None:
                                close()
                            raise _req.exceptions.TooManyRedirects(
                                f"hosted audio exceeded {MAX_REDIRECTS} redirects", response=r
                            )
                        next_url = urljoin(current_url, str(location))
                        # The next loop iteration validates this Location-derived URL immediately
                        # before issuing the request, keeping redirect validation adjacent to the
                        # network boundary without resolving the same host twice.
                        close = getattr(r, "close", None)
                        if close is not None:
                            close()
                        current_url = next_url
                        redirects_followed += 1
                        continue
                    try:
                        r.raise_for_status()
                    except _req.exceptions.HTTPError as exc:
                        # Large hosted audio cannot use make_session() because its response-size
                        # cap is intentionally sized for feed/document traffic. Preserve the same
                        # bounded Retry-After policy for the CDN's transient 429 and 5xx responses.
                        status = getattr(r, "status_code", None)
                        if status != 429 and not (isinstance(status, int) and status >= 500):
                            raise
                        last = exc
                        if attempt + 1 >= max_attempts:
                            retry_download = True
                            break
                        retry_after = clamped_retry_after_seconds(getattr(r, "headers", {}))
                        delay = (
                            retry_after
                            if retry_after is not None
                            else _AUDIO_DOWNLOAD_BACKOFF_SECONDS * (2**attempt)
                        )
                        close = getattr(r, "close", None)
                        if close is not None:
                            close()
                        sleep(delay)
                        retry_download = True
                        break
                    received = 0
                    try:
                        with open(dest, "wb") as f:
                            for chunk in r.iter_content(chunk_size=65536):
                                _check_deadline()
                                received += len(chunk)
                                if received > _MAX_HOSTED_AUDIO_BYTES:
                                    raise HostedAudioTooLargeError(
                                        f"hosted audio exceeded {_MAX_HOSTED_AUDIO_BYTES} bytes: "
                                        f"{url}"
                                    )
                                f.write(chunk)
                    finally:
                        close = getattr(r, "close", None)
                        if close is not None:
                            close()
                    break
                if retry_download:
                    continue
            return
        except (
            _req.exceptions.ChunkedEncodingError,
            _req.exceptions.ConnectionError,
            _req.exceptions.Timeout,
        ) as exc:
            last = exc
            if attempt + 1 >= max_attempts:
                break
            sleep(_AUDIO_DOWNLOAD_BACKOFF_SECONDS * (2**attempt))
    assert last is not None
    raise last


def _refresh_served_duration_from_audio(ep: Episode, audio_path: Path, ffmpeg_binary: str) -> str:
    """Set ``audio_duration_served`` to the probed duration of the hosted audio ASR just ran on.

    review/20: the served clock is the *real hosted file*, kept distinct from the EDL/cue clock. We
    therefore probe the actual object for **every** timeline — identity and edited alike — rather
    than trusting the EDL sum for edited episodes (the prior behavior, which masked a render that
    came out shorter than its EDL). The EDL is only a fallback when the probe is unavailable, so the
    field still gets populated. Uses the exact stream-sample clock, not the container's advisory
    ``format.duration`` (issue #849), so this field can't drift from the timeline-audio audit's own
    ``stream_sample_duration`` reading by container-rounding noise."""
    probed = _probe_served_duration_secs(audio_path, ffmpeg_binary)
    if probed is not None and probed > 0:
        prior = episode_served_duration_seconds(ep)
        if prior is None or abs(prior - probed) > 1.0:
            set_served_duration_seconds(ep, probed)
            return "hosted"
        return "served"

    return "served" if episode_served_duration_seconds(ep) else "unknown"


class TranscriptStage:
    """Stores and references provider transcripts as content-addressed objects.

    Implements the **reuse-first** provider transcript slot from design doc §5:
      1. If transcript already stored (``ep.transcript_key`` set + object present) → reuse.
      2. If a provider transcript URL is in ``ep.links["transcript"]`` and the episode
         has not yet been stored (``ep.transcript_key`` is None) → fetch, detect timing,
         store content-addressed, set ``transcript_synced`` and ``transcript_basis``.
         If the result is timed (VTT/SRT) the episode is complete; skip ASR.
         If untimed (txt), fall through to step 3 so ASR can upgrade it.
      3. ASR slot (issue #110): produce a timed VTT in *served time* from the hosted
         audio.  Two sub-paths:
           A. WhisperX known-text alignment — when a stored untimed source transcript
              is available.  Preserves official wording; faster than full transcription.
           B. Fresh transcription (faster-whisper) — when no source text exists.
              Uses the prior roster and agenda names as ``hotwords``.

    Step 1 only fast-paths when ``transcript_synced is True``.  Episodes with an untimed
    stored transcript (``transcript_key`` set, ``synced=False``) fall through to step 3
    so alignment can upgrade them to a fully timed VTT.

    The ``<podcast:transcript>`` tag is only emitted by :mod:`citypods.feeds` when
    ``ep.transcript_synced is True`` — untimed transcripts (plain text, PDFs) are
    never mis-aligned to the audio.

    ASR transcripts are keyed on inputs (recipe hash) not output content: changing the
    model or audio version triggers re-transcription without downloading the stored file.

    Note on remapping: for identity timelines, provider transcript timestamps are
    already in served time (source == served), so ``transcript_basis = "served"``.
    VTT/SRT cue windows and Swagit TXT coarse windows are remapped through non-identity
    timelines before stable-ts sees them. Untimed provider text remains ``synced = False``
    until computed alignment produces a served-time artifact. ASR-generated transcripts
    always use ``basis = "served"`` because ASR runs on the hosted (served) audio.
    """

    name = "transcript"
    version = TRANSCRIPT_PIPELINE_VERSION

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        import math
        import os
        import tempfile as _tmp

        from citypods.records import source_key as _src_key

        stats = StageStats(self.name)
        if ctx.dry_run or ctx.storage is None:
            return stats

        src_key = _src_key(city)
        hosted_keys = (
            {k for k, _ in ctx.storage.list_objects(f"transcripts/{src_key}/")}
            if hasattr(ctx.storage, "list_objects")
            else None
        )

        def _present(k: str) -> bool:
            return k in hosted_keys if hosted_keys is not None else ctx.storage.exists(k)

        word_sidecar_validity: dict[str, bool] = {}

        def _word_sidecar_present(k: str | None) -> bool:
            """Require a stored sidecar to contain at least one valid timed word."""
            if not k:
                return False
            present = _present(k)
            if not present and hosted_keys is not None:
                # The initial listing intentionally stays cheap, but a migration or inference
                # earlier in this same pass may have just created the destination key.
                present = ctx.storage.exists(k)
            if not present:
                return False
            if k not in word_sidecar_validity:
                word_sidecar_validity[k] = has_valid_timed_words(
                    _read_storage_bytes(ctx.storage, k) or b""
                )
            return word_sidecar_validity[k]

        def _store_asr_artifacts(ep: Episode, artifacts, recipe: str) -> None:
            """Write one inference result to this source's existing source-scoped object keys."""
            if not has_valid_timed_words(artifacts.words):
                raise ValueError("ASR produced no valid timed words")
            uid = ep.uid or ep.guid
            asr_key = _asr_object_key(src_key, uid, recipe)
            words_key = _asr_words_object_key(src_key, uid, recipe)
            with _tmp.TemporaryDirectory() as t:
                vtt_dest = Path(t) / "transcript.vtt"
                vtt_dest.write_bytes(artifacts.vtt)
                url = ctx.storage.put_file(asr_key, vtt_dest, TRANSCRIPT_MIME["vtt"])
                words_dest = Path(t) / "transcript.words.json"
                words_dest.write_bytes(artifacts.words)
                words_url = ctx.storage.put_file(words_key, words_dest, "application/json")

            ep.transcript_key = asr_key
            ep.transcript_hosted_url = url
            ep.transcript_words_key = words_key
            ep.transcript_words_url = words_url
            ep.transcript_spec_hash = recipe
            ep.transcript_pipeline_version = ASR_PIPELINE_VERSION
            ep.transcript_format = "vtt"
            ep.transcript_basis = "served"
            ep.transcript_synced = True
            ep.transcript_text_source = "asr"
            ep.transcript_timing_source = "computed"
            ep.transcript_selection = "asr"
            _reset_asr_timeout_backoff(ep)

        def _store_provider_align_artifacts(
            ep: Episode,
            artifacts,
            provider_artifact: dict,
            text_hash: str,
        ) -> None:
            """Store computed timing while retaining provider wording provenance."""
            if not has_valid_timed_words(artifacts.words):
                raise ValueError("alignment produced no valid timed words")
            uid = ep.uid or ep.guid
            align_artifact = {
                **provider_artifact,
                "text_hash": text_hash,
                "model": city.asr_alignment_model,
            }
            align_spec = _provider_align_spec_hash(ep, align_artifact)
            key = _provider_align_object_key(src_key, uid, align_spec)
            words_key = _provider_align_words_object_key(src_key, uid, align_spec)
            with _tmp.TemporaryDirectory() as t:
                vtt_dest = Path(t) / "provider-align.vtt"
                vtt_dest.write_bytes(artifacts.vtt)
                url = ctx.storage.put_file(key, vtt_dest, TRANSCRIPT_MIME["vtt"])
                words_dest = Path(t) / "provider-align.words.json"
                words_dest.write_bytes(artifacts.words)
                words_url = ctx.storage.put_file(words_key, words_dest, "application/json")

            known = dict(provider_artifact)
            known.update(
                {
                    "aligned_key": key,
                    "aligned_url": url,
                    "aligned_words_key": words_key,
                    "aligned_words_url": words_url,
                    "align_spec_hash": align_spec,
                    "align_pipeline_version": PROVIDER_ALIGN_PIPELINE_VERSION,
                    "alignment_method": "whisperx",
                    "align_coverage": artifacts.coverage,
                    "status": "known_good",
                }
            )
            _provider_transcript_set_known_good(ep, known)

            ep.transcript_key = key
            ep.transcript_hosted_url = url
            ep.transcript_words_key = words_key
            ep.transcript_words_url = words_url
            ep.transcript_spec_hash = align_spec
            ep.transcript_pipeline_version = f"provider-align:{PROVIDER_ALIGN_PIPELINE_VERSION}"
            ep.transcript_format = "vtt"
            ep.transcript_basis = "served"
            ep.transcript_synced = True
            ep.transcript_text_source = "provider"
            ep.transcript_timing_source = "computed"
            ep.transcript_selection = "provider-aligned"
            _reset_asr_timeout_backoff(ep)

        def _mark_provider_align_ineligible(ep: Episode, recipe: str, reason: str) -> None:
            """Route a failed known-text candidate to the ordinary full-ASR queue."""
            registry = dict(ep.provider_transcript or {})
            slot = "candidate" if isinstance(registry.get("candidate"), dict) else "known_good"
            artifact = dict(registry.get(slot) or {})
            artifact.update(
                {
                    "align_ineligible_pipeline_version": (
                        f"provider-align:{PROVIDER_ALIGN_PIPELINE_VERSION}"
                    ),
                    "align_ineligible_reason": reason,
                    "align_spec_hash": recipe,
                }
            )
            registry[slot] = artifact
            ep.provider_transcript = registry

        def _maybe_align_provider_transcript(
            ep: Episode,
            *,
            ep_ref: str,
            allow_active: bool,
        ) -> bool:
            """Preserve a provider VTT only when it already has word-level timing.

            Cue-level VTT/SRT timing is useful source material for the aligner, but it is not a
            sufficient served transcript because search, clips, and diarization consume word
            boundaries.  Non-word-timed provider documents deliberately return ``False`` here and
            enter the common stable-ts alignment path below.
            """
            if not (ep.audio_key and ep.hosted_audio_url):
                return False
            registry = ep.provider_transcript or {}
            if not isinstance(registry, dict):
                return False
            candidate = registry.get("candidate")
            known_good = registry.get("known_good")
            selected = None
            for artifact in (candidate, known_good):
                if (
                    isinstance(artifact, dict)
                    and artifact.get("key")
                    and artifact.get("format") in {"vtt", "srt"}
                ):
                    selected = dict(artifact)
                    break
            if selected is None:
                return False

            content = _read_storage_bytes(ctx.storage, selected["key"])
            if content is None:
                return False
            word_timed = bool(selected.get("word_timed")) or (
                selected.get("format") == "vtt" and _has_word_timing_vtt(content)
            )
            # A word-timed provider VTT is safe to preserve only on the identity timeline.  On an
            # edited timeline its word offsets are source-clock values, so the provider wording
            # goes through stable-ts against the actual served audio instead.
            if not word_timed or (
                ep.timeline is not None and timeline_digest(ep.timeline, ep.sources)
            ):
                return False
            native_words = _provider_vtt_words_json(content, basis="served")
            if native_words is None or not has_valid_timed_words(native_words):
                # The marker detector is intentionally permissive; require a usable sidecar too
                # before claiming that a provider-native transcript satisfies word-boundary users.
                return False

            selected = {
                **selected,
                "word_timed": True,
                "native_spec_hash": selected.get("spec_hash"),
                "aligned_at": datetime.now(UTC).isoformat(),
            }

            if isinstance(candidate, dict) and selected.get("spec_hash") == candidate.get(
                "spec_hash"
            ):
                if _provider_align_candidate_wins(selected, known_good):
                    selected["status"] = "known_good"
                    _provider_transcript_set_known_good(ep, selected)
                else:
                    _provider_transcript_reject_candidate(ep, selected)
                    if not isinstance(known_good, dict):
                        return False
                    return _maybe_align_provider_transcript(
                        ep, ep_ref=ep_ref, allow_active=allow_active
                    )
            else:
                registry = dict(ep.provider_transcript or {})
                selected["status"] = "known_good"
                registry["known_good"] = selected
                ep.provider_transcript = registry

            if not allow_active:
                return False

            key = selected["key"]
            if (
                ep.transcript_key == key
                and ep.transcript_synced
                and _present(key)
                and selected.get("words_key")
                and _word_sidecar_present(selected["words_key"])
            ):
                ep.transcript_hosted_url = ctx.storage.public_url(key)
                ep.transcript_words_key = selected.get("words_key")
                ep.transcript_words_url = (
                    ctx.storage.public_url(ep.transcript_words_key)
                    if ep.transcript_words_key and _word_sidecar_present(ep.transcript_words_key)
                    else None
                )
                stats.reused += 1
                return True

            words_key = selected.get("words_key") or _provider_native_words_object_key(
                src_key, ep.uid or ep.guid, selected["spec_hash"]
            )
            words_url = None
            words = native_words
            if words is not None and not _word_sidecar_present(words_key):
                with _tmp.TemporaryDirectory() as t:
                    words_dest = Path(t) / "provider.words.json"
                    words_dest.write_bytes(words)
                    words_url = ctx.storage.put_file(words_key, words_dest, "application/json")
            elif words is not None:
                words_url = ctx.storage.public_url(words_key)

            provider_registry = dict(ep.provider_transcript or {})
            known = dict(provider_registry.get("known_good") or selected)
            known["word_timed"] = True
            known["native_key"] = key
            known["native_url"] = selected.get("hosted_url") or ctx.storage.public_url(key)
            known["words_key"] = words_key if words is not None else None
            known["words_url"] = words_url or (
                ctx.storage.public_url(words_key) if words is not None else None
            )
            provider_registry["known_good"] = known
            ep.provider_transcript = provider_registry

            ep.transcript_key = key
            ep.transcript_hosted_url = selected.get("hosted_url") or ctx.storage.public_url(key)
            ep.transcript_spec_hash = selected["spec_hash"]
            ep.transcript_format = "vtt"
            ep.transcript_basis = "served"
            ep.transcript_synced = True
            ep.transcript_words_key = words_key if words is not None else None
            ep.transcript_words_url = known["words_url"]
            ep.transcript_pipeline_version = f"provider-native:{PROVIDER_NATIVE_PIPELINE_VERSION}"
            ep.transcript_text_source = "provider"
            ep.transcript_timing_source = "provider"
            ep.transcript_selection = "provider-native"
            _reset_asr_timeout_backoff(ep)
            stats.ran += 1
            print(
                f"[enrich] transcript provider-native done {ep_ref} word_timed=true",
                flush=True,
            )
            return True

        def _maybe_adopt_provider_alignment(
            ep: Episode,
            *,
            allow_active: bool,
        ) -> bool:
            """Switch to an already-computed provider alignment after an H15 route change."""
            if not allow_active:
                return False
            registry = ep.provider_transcript or {}
            if not isinstance(registry, dict):
                return False
            artifact = next(
                (
                    item
                    for item in (registry.get("candidate"), registry.get("known_good"))
                    if isinstance(item, dict) and item.get("aligned_key")
                ),
                None,
            )
            if artifact is None:
                return False
            if not _provider_alignment_artifact_is_reusable(artifact):
                return False
            key = artifact.get("aligned_key")
            words_key = artifact.get("aligned_words_key")
            if not key or not _present(key) or not _word_sidecar_present(words_key):
                return False
            ep.transcript_key = key
            ep.transcript_hosted_url = artifact.get("aligned_url") or ctx.storage.public_url(key)
            ep.transcript_words_key = words_key
            ep.transcript_words_url = artifact.get("aligned_words_url") or ctx.storage.public_url(
                words_key
            )
            ep.transcript_spec_hash = artifact.get("align_spec_hash")
            ep.transcript_pipeline_version = f"provider-align:{PROVIDER_ALIGN_PIPELINE_VERSION}"
            ep.transcript_format = "vtt"
            ep.transcript_basis = "served"
            ep.transcript_synced = True
            ep.transcript_text_source = "provider"
            ep.transcript_timing_source = "computed"
            ep.transcript_selection = "provider-aligned"
            return True

        cpu_threads = max(1, math.ceil((os.cpu_count() or 4) / city.asr_workers))
        runtime_log = AsrRuntimeLog(ctx.asr_runtime_log_path, default_ratio=_asr_default_ratio(ctx))

        # Route inference through the H13 execution backend. Default to an in-process LocalBackend
        # bound to this module's ``asr_mod`` so the path is behavior-preserving (and stays patchable
        # in tests); production injects the configured backend via ``ctx.compute_backend``.
        backend = ctx.compute_backend or LocalBackend(asr_mod)
        # H14a: under ``compute_backend: auto`` the injected backend is a DispatchCoordinator. Off-
        # runner dispatch is attempted in the ASR slot below (a cheap submit, before the on-runner
        # semaphore); the synchronous fallback runs on the coordinator's ``local`` backend, so the
        # on-runner path is identical whether or not a dispatcher is present.
        dispatcher = backend if isinstance(backend, DispatchCoordinator) else None
        if dispatcher is not None:
            backend = dispatcher.local_backend

        # In-process/test backends reuse the pre-loaded model object. Production's process-local
        # backend receives the serializable model name and owns loading/caching inside its child,
        # keeping native inference and its memory fully killable.
        _asr_model = None
        if city.asr_enabled:
            if getattr(backend, "isolates_inference", False):
                _asr_model = city.asr_model
            elif ctx.lane == "align":
                # The align lane must not load the full Whisper transcription model. The
                # per-job WhisperX loader owns its cached CTC model instead.
                _asr_model = city.asr_alignment_model
            else:
                try:
                    _asr_model = asr_mod.load_model(
                        city.asr_model, city.asr_compute_type, cpu_threads
                    )
                except Exception as exc:  # noqa: BLE001
                    stats.errors.append(f"ASR model load failed ({city.asr_model}): {exc}")
                    print(
                        f"[enrich] transcript model-load error slug={city.slug} "
                        f"provider={city.provider}: {exc}",
                        flush=True,
                    )

        materialized_episodes = _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
            work_class="transcript-asr",
        )
        materialized_uids = {ep.uid or ep.guid for ep in materialized_episodes}

        # Provider discovery is broader than expensive artifact work. A known transcript endpoint
        # is useful evidence for every discovered episode, including deep-archive rows outside the
        # current materialization/ASR cohort. We iterate all records below and bound only inference
        # to the configured materialized set.
        for ep in episodes:
            inference_eligible = (ep.uid or ep.guid) in materialized_uids
            quality_body_name = canonical_body(ep.body or "") or ep.body or "(unknown)"
            quality_body_key_value = quality_body_key(quality_body_name)
            route = ctx.transcript_quality_routes.get((src_key, quality_body_key_value))
            label = ep.uid or ep.guid
            ep_ref = (
                f"slug={city.slug} provider={city.provider} source={src_key} "
                f"uid={label} guid={ep.guid}"
            )
            redo_stale_asr = False
            recheck_asr_key: str | None = None
            recheck_asr_words_key: str | None = None
            active_synced_reused = False
            provider_registry = ep.provider_transcript or {}
            provider_source = next(
                (
                    artifact
                    for artifact in (
                        provider_registry.get("candidate"),
                        provider_registry.get("known_good"),
                    )
                    if isinstance(artifact, dict) and artifact.get("url")
                ),
                None,
            )
            provider_url = (ep.links or {}).get("transcript")
            # A persisted provider artifact is authoritative even for older records whose
            # resource link was not retained. Re-attach its source URL without doing a network
            # probe; the artifact itself is already the durable transcript source.
            if not provider_url and isinstance(provider_source, dict):
                provider_url = provider_source.get("url")
                if provider_url:
                    ep.links = {**(ep.links or {}), "transcript": provider_url}
            provider_content: bytes | None = None
            provider_fetch_due = bool(provider_url)
            stored_provider_transcript = bool(
                ep.transcript_key
                and ep.transcript_synced
                and _present(ep.transcript_key)
                and not ep.transcript_key.rsplit("/", 1)[-1].startswith(f"{ep.uid or ep.guid}-asr-")
            )
            swagit_probe_method = getattr(provider, "probe_transcript", None)
            swagit_probe_url: str | None = None
            swagit_probe_deferred = False
            if city.provider == "swagit" and callable(swagit_probe_method):
                try:
                    swagit_probe_url = provider.transcript_url(ep)
                except Exception as exc:  # noqa: BLE001 -- malformed legacy record; keep ASR alive
                    print(f"[enrich] transcript probe unavailable {ep_ref}: {exc}", flush=True)
                probe_due = bool(
                    swagit_probe_url
                    and _provider_transcript_probe_due(
                        ep, url=swagit_probe_url, now=datetime.now(UTC)
                    )
                )
                should_probe = probe_due and (
                    (not provider_url and not stored_provider_transcript)
                    or provider_url == swagit_probe_url
                )
                if should_probe:
                    if ctx.stop is not None and ctx.stop():
                        stats.defer("stop-signal", sample=ep_ref)
                        swagit_probe_deferred = True
                    elif not _claim_provider_transcript_probe(ctx, src_key):
                        stats.defer("provider-transcript-probe-cap", sample=ep_ref)
                        swagit_probe_deferred = True
                    else:
                        try:
                            probe = swagit_probe_method(ep, city.source)
                            if 200 <= probe.status_code < 300 and probe.content.strip():
                                provider_url = probe.url
                                provider_content = probe.content
                                ep.links = {**(ep.links or {}), "transcript": provider_url}
                            elif probe.status_code in {404, 410} or (
                                200 <= probe.status_code < 300 and not probe.content.strip()
                            ):
                                _record_provider_transcript_probe(
                                    ep,
                                    url=probe.url,
                                    status="absent",
                                    status_code=probe.status_code,
                                    now=datetime.now(UTC),
                                )
                                print(
                                    f"[enrich] transcript probe absent {ep_ref} "
                                    f"status={probe.status_code}",
                                    flush=True,
                                )
                            else:
                                _record_provider_transcript_probe(
                                    ep,
                                    url=probe.url,
                                    status="error",
                                    status_code=probe.status_code,
                                    now=datetime.now(UTC),
                                )
                                print(
                                    f"[enrich] transcript probe unavailable {ep_ref} "
                                    f"status={probe.status_code}",
                                    flush=True,
                                )
                        except Exception as exc:  # noqa: BLE001 -- retryable provider probe
                            _record_provider_transcript_probe(
                                ep,
                                url=swagit_probe_url,
                                status="error",
                                now=datetime.now(UTC),
                            )
                            print(
                                f"[enrich] transcript probe error {ep_ref}: {exc}",
                                flush=True,
                            )
                if provider_url:
                    if swagit_probe_deferred:
                        provider_fetch_due = False
                    elif provider_content is not None:
                        # A successful probe already supplied the bytes; do not spend a second
                        # request (or a second probe-budget unit) fetching the same endpoint.
                        provider_fetch_due = True
                    elif provider_url == swagit_probe_url:
                        provider_fetch_due = _provider_transcript_probe_due(
                            ep, url=provider_url, now=datetime.now(UTC)
                        )
                    else:
                        # Preserve direct fetching for an explicitly advertised Swagit URL that
                        # is not the conventional transcript endpoint.
                        provider_fetch_due = True
            force_provider_selection = route is not None and route.prefers_provider_align
            force_asr_selection = route is not None and route.prefers_fresh_asr
            active_is_provider = ep.transcript_text_source == "provider" or str(
                ep.transcript_pipeline_version or ""
            ).startswith("provider-")
            # 1. Already synced: re-attach URL and done.  Runs unconditionally (even after
            #    stop()) so a yielded run still references every already-synced transcript.
            #    Version-aware (H12): an ASR transcript (key carries the ``-asr-`` infix) from an
            #    older pipeline version is re-done — gradually, because the ASR slot below is
            #    budget/stop-gated.  Provider transcripts (official text, no ``-asr-`` infix) are
            #    NEVER invalidated by an ASR-version bump.
            if ep.transcript_key and ep.transcript_synced and _present(ep.transcript_key):
                # ASR keys are ``{uid}-asr-{recipe}.vtt``; match that prefix on the filename
                # (not a bare ``-asr-`` substring, which a uid ending in ``-asr`` would trip).
                key_name = ep.transcript_key.rsplit("/", 1)[-1]
                is_asr = key_name.startswith(f"{ep.uid or ep.guid}-asr-")
                if is_asr:
                    # H15's accepted-recipe policy is a catalog-wide lever ("reducing
                    # accepted_active_recipes to only the current default is the explicit
                    # full-catalog reprocess lever"), so it must key on the catalog-wide
                    # transcript_pipeline_version, not transcript_spec_hash — the spec hash folds
                    # in transcript_media_hash(ep), which is unique per episode by construction,
                    # so no two episodes' hashes would ever collide and an operator-configured
                    # accepted list keyed on it could never protect more than one episode.
                    accepted_existing_asr = accepted_recipe_allowed(
                        ep.transcript_pipeline_version,
                        accepted_active_recipes=(
                            route.accepted_active_recipes if route is not None else ()
                        ),
                        minimum_quality_rank=(
                            route.minimum_quality_rank if route is not None else None
                        ),
                        recipe_ranks=(route.recipe_ranks if route is not None else None),
                    )
                    words_present = not ep.transcript_words_key or _word_sidecar_present(
                        ep.transcript_words_key
                    )
                    if accepted_existing_asr and words_present and not force_provider_selection:
                        ep.transcript_hosted_url = ctx.storage.public_url(ep.transcript_key)
                        if ep.transcript_words_key and _word_sidecar_present(
                            ep.transcript_words_key
                        ):
                            ep.transcript_words_url = ctx.storage.public_url(
                                ep.transcript_words_key
                            )
                        _reset_asr_timeout_backoff(ep)
                        stats.reused += 1
                        active_synced_reused = True
                        if not provider_url and not force_provider_selection:
                            continue
                    elif ep.transcript_words_key and not words_present:
                        redo_stale_asr = True
                        recheck_asr_key = ep.transcript_key
                        recheck_asr_words_key = ep.transcript_words_key
                    elif ep.transcript_pipeline_version != ASR_PIPELINE_VERSION:
                        redo_stale_asr = True  # own recipe/version changed; re-transcribe
                    elif ep.transcript_spec_hash:
                        redo_stale_asr = True
                        recheck_asr_key = ep.transcript_key
                        recheck_asr_words_key = ep.transcript_words_key
                    else:
                        ep.transcript_hosted_url = ctx.storage.public_url(ep.transcript_key)
                        if ep.transcript_words_key and _word_sidecar_present(
                            ep.transcript_words_key
                        ):
                            ep.transcript_words_url = ctx.storage.public_url(
                                ep.transcript_words_key
                            )
                        _reset_asr_timeout_backoff(ep)
                        stats.reused += 1
                        active_synced_reused = True
                        if not provider_url and not force_provider_selection:
                            continue
                else:
                    provider_align_stale = (
                        str(ep.transcript_pipeline_version or "").startswith("provider-align:")
                        and ep.transcript_pipeline_version
                        != f"provider-align:{PROVIDER_ALIGN_PIPELINE_VERSION}"
                    )
                    if provider_align_stale:
                        # A provider-align pipeline change can alter the alignment inputs (for
                        # example, by discovering coarse Swagit TXT windows). Do not re-adopt the
                        # old computed artifact; let the provider wording flow through the current
                        # alignment recipe below.
                        redo_stale_asr = True
                        active_is_provider = True
                    elif ep.transcript_words_key and not _word_sidecar_present(
                        ep.transcript_words_key
                    ):
                        # A provider VTT without a usable sidecar is not complete for the
                        # downstream word-boundary consumers; route it through alignment or ASR.
                        redo_stale_asr = True
                        active_is_provider = True
                    elif force_asr_selection:
                        redo_stale_asr = True
                        active_is_provider = True
                    else:
                        ep.transcript_hosted_url = ctx.storage.public_url(ep.transcript_key)
                        if ep.transcript_words_key and _word_sidecar_present(
                            ep.transcript_words_key
                        ):
                            ep.transcript_words_url = ctx.storage.public_url(
                                ep.transcript_words_key
                            )
                        _reset_asr_timeout_backoff(ep)
                        stats.reused += 1
                        active_synced_reused = True
                        if not provider_url and not force_provider_selection:
                            continue
            elif ep.transcript_key and ep.transcript_synced:
                key_name = ep.transcript_key.rsplit("/", 1)[-1]
                if key_name.startswith(f"{ep.uid or ep.guid}-asr-"):
                    redo_stale_asr = True
                    if ep.transcript_pipeline_version == ASR_PIPELINE_VERSION:
                        recheck_asr_key = ep.transcript_key
                        recheck_asr_words_key = ep.transcript_words_key

            if active_is_provider and force_asr_selection:
                # H15 routing is source/body policy, not an episode-level review gate. A route
                # change must be able to replace a previously served provider artifact.
                active_synced_reused = False
                redo_stale_asr = True

            # 1b. Untimed stored transcript: re-attach URL so the feed still shows it as a
            #     text note, then fall through to the ASR slot to attempt an upgrade.
            if ep.transcript_key and not ep.transcript_synced and _present(ep.transcript_key):
                ep.transcript_hosted_url = ctx.storage.public_url(ep.transcript_key)
                # fall through to step 3

            # 2. Provider source transcript slot: fetch due links and retain changed bytes as a
            #    candidate. PT-PR2 does not promote to known_good; the later provider-transcript-
            #    align/scoring path owns that decision. Swagit links are rechecked on a persisted
            #    schedule rather than on every run.
            if provider_url and provider_fetch_due:
                if city.provider == "swagit" and provider_content is None:
                    if not _claim_provider_transcript_probe(ctx, src_key):
                        stats.defer("provider-transcript-probe-cap", sample=ep_ref)
                        continue
                if ctx.stop is not None and ctx.stop():
                    if not active_synced_reused:
                        stats.defer("stop-signal")
                    continue

                try:
                    from citypods.http import make_session

                    print(
                        f"[enrich] transcript provider-fetch start {ep_ref}",
                        flush=True,
                    )
                    if provider_content is None:
                        validate_source_url(provider_url, resolve=True)
                        with make_session() as sess:
                            resp = sess.get(provider_url, timeout=30)
                        response_status = resp.status_code
                        content = resp.content
                    else:
                        response_status = 200
                        content = provider_content
                    if response_status >= 400:
                        if city.provider == "swagit":
                            _record_provider_transcript_probe(
                                ep,
                                url=provider_url,
                                status=("absent" if response_status in {404, 410} else "error"),
                                status_code=response_status,
                                now=datetime.now(UTC),
                            )
                        stats.errors.append(f"{ep.uid}: HTTP {response_status} for {provider_url}")
                        continue

                    if not content.strip():
                        if city.provider == "swagit":
                            _record_provider_transcript_probe(
                                ep,
                                url=provider_url,
                                status="absent",
                                status_code=response_status,
                                now=datetime.now(UTC),
                            )
                        stats.errors.append(
                            f"{ep.uid}: empty provider transcript for {provider_url}"
                        )
                        continue

                    fmt = _detect_format(content)
                    timed = is_timed_transcript(content)
                    spec = _provider_transcript_spec_hash(content)
                    key = _provider_transcript_object_key(src_key, ep.uid or ep.guid, spec, fmt)

                    registry = ep.provider_transcript or {}
                    candidate = registry.get("candidate") if isinstance(registry, dict) else None
                    known_good = registry.get("known_good") if isinstance(registry, dict) else None
                    matched_current = next(
                        (
                            artifact
                            for artifact in (candidate, known_good)
                            if isinstance(artifact, dict)
                            and artifact.get("spec_hash") == spec
                            and artifact.get("key")
                            and _present(artifact["key"])
                        ),
                        None,
                    )
                    url = matched_current.get("hosted_url") if matched_current else None
                    if matched_current is not None:
                        if _provider_transcript_note_checked(
                            ep,
                            spec,
                            provider_url,
                            now=datetime.now(UTC).isoformat(),
                        ):
                            stats.reused += 1
                            print(
                                f"[enrich] transcript provider-fetch unchanged {ep_ref} fmt={fmt}",
                                flush=True,
                            )
                            # A pre-existing active transcript, if any, still drives ASR decisions
                            # below. The provider-source registry is intentionally separate.
                            content = b""

                    if content:
                        with _tmp.TemporaryDirectory() as t:
                            dest = Path(t) / f"transcript.{fmt}"
                            dest.write_bytes(content)
                            mime = TRANSCRIPT_MIME.get(fmt, "text/plain")
                            url = ctx.storage.put_file(key, dest, mime)
                        if not url:
                            raise RuntimeError("provider transcript storage URL unavailable")
                        artifact = _provider_transcript_artifact(
                            source_url=provider_url,
                            key=key,
                            hosted_url=url,
                            spec=spec,
                            fmt=fmt,
                            synced=timed,
                            word_timed=fmt == "vtt" and _has_word_timing_vtt(content),
                            now=datetime.now(UTC).isoformat(),
                            status="candidate",
                        )
                        _provider_transcript_promote_candidate(ep, artifact)
                        if city.provider == "swagit":
                            _record_provider_transcript_probe(
                                ep,
                                url=provider_url,
                                status="available",
                                status_code=response_status,
                                now=datetime.now(UTC),
                            )
                        stats.ran += 1
                        print(
                            f"[enrich] transcript provider-fetch done {ep_ref} "
                            f"fmt={fmt} candidate=true",
                            flush=True,
                        )
                        # Do not promote or switch the active <podcast:transcript> here. The
                        # source/body route below owns that selection.
                    else:
                        # ``matched_current`` can turn an unchanged response into an empty local
                        # write after the response was validated. It is still an available
                        # endpoint and should get the long recheck interval.
                        if city.provider == "swagit":
                            _record_provider_transcript_probe(
                                ep,
                                url=provider_url,
                                status="available",
                                status_code=response_status,
                                now=datetime.now(UTC),
                            )
                except Exception as exc:  # noqa: BLE001
                    stats.errors.append(f"{ep.uid}: {exc}")
                    print(
                        f"[enrich] transcript provider-fetch error {ep_ref}: {exc}",
                        flush=True,
                    )
                    continue

            registry = ep.provider_transcript or {}
            active_provider = (
                registry.get("candidate") or registry.get("known_good")
                if isinstance(registry, dict)
                else None
            )
            if (
                active_provider is None
                and ep.transcript_key
                and ep.transcript_format in {"txt", "vtt", "srt"}
                and not ep.transcript_key.rsplit("/", 1)[-1].startswith(f"{ep.uid or ep.guid}-asr-")
            ):
                # Legacy records predate the provider registry. Their non-ASR transcript object is
                # still provider wording and must receive provider provenance when aligned.
                active_provider = {
                    "key": ep.transcript_key,
                    "format": ep.transcript_format,
                    "spec_hash": ep.transcript_spec_hash,
                    "hosted_url": ep.transcript_hosted_url,
                }
            if (
                not ep.transcript_key
                and isinstance(active_provider, dict)
                and active_provider.get("hosted_url")
            ):
                # Keep the provider source visible as an untimed note while the computed
                # word-timed artifact is queued; never expose it as the synced feed transcript.
                ep.transcript_hosted_url = active_provider["hosted_url"]
                ep.transcript_format = active_provider.get("format") or "txt"
                ep.transcript_synced = False

            # Apply the source/body H15 route dynamically. Existing artifacts are enough to switch
            # the served transcript; an episode does not need its own review decision.
            if _maybe_adopt_provider_alignment(
                ep,
                allow_active=force_provider_selection and not active_synced_reused,
            ):
                continue

            # Preserve a provider-native artifact only when its VTT carries word timings. All
            # other provider documents continue through the common WhisperX path below.
            if _maybe_align_provider_transcript(
                ep,
                ep_ref=ep_ref,
                allow_active=not active_synced_reused and not force_asr_selection,
            ):
                continue

            if not inference_eligible:
                # The provider source was probed and any already-computed route selection was
                # applied above; full ASR/align remains bounded by the artifact cohort.
                continue

            # Legacy active provider transcripts remain valid input for alignment. They are not
            # invalidated by PT-PR2; future PT-PR3 exposure logic will decide whether they should
            # keep driving <podcast:transcript>.
            if ep.transcript_key and not ep.transcript_synced and _present(ep.transcript_key):
                ep.transcript_hosted_url = ctx.storage.public_url(ep.transcript_key)

            # A freshly-captured provider source document is not an active synced transcript yet.
            # Continue to the ASR slot unless a prior active synced transcript already exists.
            if active_synced_reused or (ep.transcript_synced and not redo_stale_asr):
                _reset_asr_timeout_backoff(ep)
                continue

            # 3. ASR slot (issue #110): produce a timed VTT from hosted audio.
            #    Guards: model must be loaded (skip gracefully if load failed), need hosted
            #    audio with a stable spec hash (implies ChaptersStage ran).
            if _asr_model is None:
                continue
            if not (ep.audio_key and ep.audio_spec_hash and ep.hosted_audio_url):
                continue
            if ep.transcript_synced and not redo_stale_asr:
                continue  # step 2 may have just set this in the same pass
            # Audio that failed to materialize (or produced no probeable duration) is not safely
            # transcribable: feeding it to ASR wastes a scarce serial slot and the audio bytes may
            # be broken. Skip it here and let the audio lane re-encode it (materialize_audio no
            # longer reuses an errored record). #run-25: ~600 such episodes were monopolizing slots.
            if ep.materialize_error:
                stats.defer("audio-error")
                print(
                    f"[enrich] transcript asr skipped {ep_ref} reason=audio-error "
                    f"error={ep.materialize_error}",
                    flush=True,
                )
                continue
            timeout_backoff_until = transcript_timeout_backoff_until(ep)
            if timeout_backoff_until is not None and datetime.now(UTC) < timeout_backoff_until:
                stats.defer("timeout-backoff")
                print(
                    f"[enrich] transcript asr skipped {ep_ref} reason=timeout-backoff "
                    f"attempts={ep.transcript_timeout_attempts} "
                    f"retry_at={timeout_backoff_until.isoformat()}",
                    flush=True,
                )
                continue
            if ctx.asr_abort_event is not None and ctx.asr_abort_event.is_set():
                stats.defer("prior-timeout")
                print(
                    f"[enrich] transcript asr skipped {ep_ref} reason=prior-timeout",
                    flush=True,
                )
                continue

            # Determine served-time WhisperX sections from the persisted provider wording. A
            # word-timed native VTT remains native on the identity timeline; all other formats
            # receive computed timings against the hosted (served-time) audio.
            align_sections: list[dict] | None = None
            provider_alignment_requested = isinstance(active_provider, dict) and bool(
                active_provider.get("key")
            )
            if provider_alignment_requested:
                provider_content = _read_storage_bytes(ctx.storage, active_provider["key"])
                if provider_content is not None:
                    provider_fmt = str(active_provider.get("format") or "txt")
                    provider_word_timed = provider_fmt == "vtt" and (
                        active_provider.get("word_timed") or _has_word_timing_vtt(provider_content)
                    )
                    if not provider_word_timed or (
                        ep.timeline is not None and timeline_digest(ep.timeline, ep.sources)
                    ):
                        align_sections = _provider_alignment_sections(
                            ep, provider_content, provider_fmt
                        )
            elif ep.transcript_hosted_url and ep.transcript_format in {"txt", "vtt", "srt"}:
                # Legacy records may have the URL but not the provider registry yet.
                try:
                    from citypods.http import make_session

                    with make_session() as sess:
                        r = sess.get(ep.transcript_hosted_url, timeout=30)
                    if r.status_code == 200:
                        align_sections = _provider_alignment_sections(
                            ep, r.content, ep.transcript_format
                        )
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"[enrich] transcript align-sections unavailable {ep_ref}: {exc}",
                        flush=True,
                    )
            if force_asr_selection:
                align_sections = None

            if align_sections:
                if provider_align_ineligible(ep.provider_transcript):
                    stats.defer("alignment-ineligible")
                    continue

            # Lane gating (H6b): the sharded asr.yml runs a single-model lane so WhisperX and
            # faster-whisper never co-load in one runner. ``transcribe`` forces fresh
            # transcription (drop the alignment hint → never load WhisperX); ``align`` only handles
            # source transcripts (others defer to a transcribe lane). The default (None) lane keeps
            # the auto per-episode behavior for a direct ``citypods enrich``. Apply this before the
            # alignment-enabled guard: production's transcribe lane must deliberately ignore source
            # text and generate fresh ASR even while the separate align lane remains disabled.
            if (
                ctx.lane == "transcribe"
                and provider_alignment_requested
                and not provider_align_ineligible(ep.provider_transcript)
            ):
                stats.defer("provider-align-lane")
                continue
            if ctx.lane == "transcribe":
                align_sections = None
            elif ctx.lane == "align" and not align_sections:
                stats.defer("align-lane-no-source-text")
                print(
                    f"[enrich] transcript asr skipped {ep_ref} reason=align-lane-no-source-text",
                    flush=True,
                )
                continue

            # H15 routing payoff (review/12's "unblock"): a route_mode of "provider-align" means
            # this specific source/body has cleared the calibration-gated trust check (see
            # TranscriptQualityRoute / _route_from_row), so it schedules the cheap align lane
            # even while the site-wide asr_alignment_enabled default stays off elsewhere.
            align_lane_unblocked = route is not None and route.prefers_provider_align
            if (
                align_sections
                and not provider_alignment_requested
                and not (city.asr_alignment_enabled or align_lane_unblocked)
            ):
                stats.defer("alignment-disabled")
                print(
                    f"[enrich] transcript asr skipped {ep_ref} reason=alignment-disabled",
                    flush=True,
                )
                continue

            ensure_timeline_audio_repair_token(ep, REPAIR_TRANSCRIPT_REGENERATE)
            align_hash = (
                hashlib.sha1(
                    json.dumps(align_sections, separators=(",", ":"), sort_keys=True).encode()
                ).hexdigest()[:12]
                if align_sections
                else None
            )
            # Alignment falls back to fresh transcription on quality/runtime errors, so keep the
            # fresh prompt/beam inputs in the recipe even when alignment is the primary path.
            initial_prompt = asr_initial_prompt(city.podcast_author, ep.body, ep.title)
            recipe = _asr_recipe_hash(
                city,
                ep,
                align_hash,
                align_model=city.asr_alignment_model if align_sections else None,
                interpolate_method=city.asr_alignment_interpolate if align_sections else None,
            )
            asr_key = _asr_object_key(src_key, ep.uid or ep.guid, recipe)
            words_key = _asr_words_object_key(src_key, ep.uid or ep.guid, recipe)
            cache_key = (ep.uid or ep.guid, recipe)

            migrate_asr_key: str | None = None
            migrate_asr_words_key: str | None = None
            migration_missing = False
            if recheck_asr_key:
                if (
                    ep.transcript_spec_hash == recipe
                    and recheck_asr_key == asr_key
                    and _word_sidecar_present(words_key)
                ):
                    _adopt_asr_keys(ep, ctx.storage, asr_key, words_key, recipe)
                    stats.reused += 1
                    continue
                if (
                    provider_url
                    and not align_sections
                    and recheck_asr_words_key
                    and _word_sidecar_present(recheck_asr_words_key)
                ):
                    ep.transcript_hosted_url = ctx.storage.public_url(recheck_asr_key)
                    ep.transcript_words_url = ctx.storage.public_url(recheck_asr_words_key)
                    _reset_asr_timeout_backoff(ep)
                    stats.reused += 1
                    continue
                migrate_asr_key = recheck_asr_key
                migrate_asr_words_key = recheck_asr_words_key

            if migrate_asr_key:
                vtt_status = _copy_storage_object(
                    ctx.storage, migrate_asr_key, asr_key, TRANSCRIPT_MIME["vtt"]
                )
                words_status = (
                    _copy_storage_object(
                        ctx.storage, migrate_asr_words_key, words_key, "application/json"
                    )
                    if migrate_asr_words_key
                    else "missing"
                )
                if (
                    vtt_status != "missing"
                    and words_status != "missing"
                    and _word_sidecar_present(words_key)
                ):
                    _adopt_asr_keys(ep, ctx.storage, asr_key, words_key, recipe)
                    if "copied" in {vtt_status, words_status}:
                        stats.asr_migration_copied += 1
                        outcome = "copied"
                    else:
                        stats.asr_migration_already_present += 1
                        outcome = "already-present"
                    stats.reused += 1
                    print(
                        f"[enrich] transcript asr migration {outcome} {ep_ref} "
                        f"from={migrate_asr_key} to={asr_key}",
                        flush=True,
                    )
                    continue
                stats.asr_migration_missing += 1
                migration_missing = True
                print(
                    f"[enrich] transcript asr migration missing {ep_ref} "
                    f"vtt={vtt_status} words={words_status}; regenerating",
                    flush=True,
                )

            if (
                not migration_missing
                and _present(asr_key)
                and _word_sidecar_present(words_key)
                and not force_provider_selection
            ):
                ep.transcript_key = asr_key
                ep.transcript_hosted_url = ctx.storage.public_url(asr_key)
                ep.transcript_words_key = words_key
                ep.transcript_words_url = ctx.storage.public_url(words_key)
                ep.transcript_synced = True
                ep.transcript_basis = "served"
                ep.transcript_format = "vtt"
                ep.transcript_spec_hash = recipe
                ep.transcript_pipeline_version = ASR_PIPELINE_VERSION
                ep.transcript_text_source = "asr"
                ep.transcript_timing_source = "computed"
                ep.transcript_selection = "asr"
                _reset_asr_timeout_backoff(ep)
                stats.reused += 1
                continue

            cached_artifacts = ctx.asr_artifact_cache.get(cache_key)
            if cached_artifacts is not None:
                try:
                    if cached_artifacts.aligned:
                        assert isinstance(active_provider, dict)
                        _store_provider_align_artifacts(
                            ep, cached_artifacts.artifacts, active_provider, align_hash or ""
                        )
                    else:
                        _store_asr_artifacts(ep, cached_artifacts.artifacts, recipe)
                except Exception as exc:  # noqa: BLE001
                    stats.errors.append(f"{ep.uid}: ASR dedupe store: {exc}")
                    print(
                        f"[enrich] transcript asr dedupe-store error {ep_ref}: {exc}",
                        flush=True,
                    )
                    continue
                stats.reused += 1
                print(
                    f"[enrich] transcript asr reused {ep_ref} reason=deduplicated-run",
                    flush=True,
                )
                continue

            # 3b. External dispatch (H14a): under ``compute_backend: auto`` with an external GPU
            #     backend configured, hand transcription off-runner instead of running
            #     faster-whisper here. It's a cheap submit — the worker reads the audio from its
            #     public URL and writes the content-addressed artifact back, which the reuse check
            #     above reconciles on a later run — so it skips the on-runner ASR semaphore / native
            #     gate / audio download. ``try_dispatch`` returns ``None`` when it would overflow to
            #     ``local``, and the synchronous on-runner path below then runs unchanged.
            if dispatcher is not None and dispatcher.dispatch_enabled and not align_sections:
                work_class = "transcript-align" if align_sections else "transcript-asr"
                disp_uid = ep.uid or ep.guid
                if dispatcher.is_inflight(src_key, disp_uid, work_class):
                    stats.defer("dispatched-prior-run")
                    print(
                        f"[enrich] transcript asr in-flight {ep_ref} reason=dispatched-prior-run",
                        flush=True,
                    )
                    continue
                handle = dispatcher.try_dispatch(
                    WorkItem(
                        source_key=src_key,
                        episode_uid=disp_uid,
                        work_class=work_class,
                        published=ep.published,
                        city_slug=city.slug,
                        body=ep.body or "",
                    ),
                    InferenceJob(
                        task="align" if align_sections else "transcribe",
                        inputs={
                            "audio_url": ep.hosted_audio_url,
                            "audio_key": ep.audio_key,
                            "language": city.asr_language or None,
                            "model": city.asr_alignment_model if align_sections else city.asr_model,
                            "compute_type": city.asr_compute_type,
                            "beam_size": city.asr_beam_size if not align_sections else None,
                            "initial_prompt": initial_prompt,
                            "sections": align_sections,
                            "interpolate_method": city.asr_alignment_interpolate,
                        },
                        recipe_hash=recipe,
                    ),
                )
                if handle is not None:
                    stats.dispatched += 1
                    print(
                        f"[enrich] transcript asr dispatched {ep_ref} "
                        f"backend={handle.backend} ref={handle.ref}",
                        flush=True,
                    )
                    continue
                # overflow to local — fall through to the on-runner synchronous path below.

            # Preflight with the known episode duration before taking the scarce ASR slot or
            # downloading audio. A later probe of the hosted audio may refine this. Local duration
            # eligibility is a peak-memory guard; the existing runtime estimate remains the
            # independent wall-clock guard.
            preflight_dur_h, preflight_duration_source = _episode_duration_hours(ep)
            if preflight_duration_source != "unknown":
                if not _asr_local_duration_eligible(ctx, preflight_dur_h):
                    stats.defer("external-required")
                    _log_asr_external_required(
                        ep_ref,
                        duration_hours=preflight_dur_h,
                        duration_source=preflight_duration_source,
                        local_max_hours=ctx.asr_local_max_duration_hours,
                    )
                    continue
                fits_budget, estimate_s, remaining_s = _asr_fits_remaining_budget(
                    ctx, preflight_dur_h, runtime_log
                )
                if not fits_budget:
                    stats.defer("insufficient-budget")
                    estimate_label = (
                        f"{estimate_s / 60:.1f}" if estimate_s is not None else "unknown"
                    )
                    remaining_label = (
                        f"{max(0.0, remaining_s) / 60:.1f}"
                        if remaining_s is not None
                        else "unknown"
                    )
                    print(
                        f"[enrich] transcript asr skipped {ep_ref} "
                        "reason=insufficient-budget "
                        f"estimate_m={estimate_label} remaining_m={remaining_label}",
                        flush=True,
                    )
                    continue

            if ctx.stop is not None and ctx.stop():
                stats.defer("stop-signal")
                continue
            if ctx.resource_admission is not None and not ctx.resource_admission.wait(
                kind="asr", label=ep.uid or ep.guid, stop=ctx.stop
            ):
                stats.defer("resource-admission")
                continue

            # Acquire the global ASR semaphore before starting inference.
            # ASR is CPU-bound; running N concurrent inference calls divides effective CPU
            # by N, making each N× slower.  With max_workers=20 sources and one 4h meeting
            # per source, 20 simultaneous calls would each take 20× longer and blow the
            # 6-hour job ceiling.  The semaphore (default 1) serialises inference globally
            # while letting all other stages (chapters, audio) continue in parallel.
            # After waiting (potentially a long time), re-check stop() so we don't start
            # work that the budget no longer has room for.
            sem = ctx.asr_semaphore
            if sem is not None:
                print(
                    f"[enrich] transcript asr wait {ep_ref}",
                    flush=True,
                )
                if not _acquire_asr_semaphore(ctx, sem, ep_ref):
                    stats.defer("asr-slot-stop")
                    continue
                print(
                    f"[enrich] transcript asr acquired {ep_ref}",
                    flush=True,
                )

            # Reserve this exact inference identity. With multiple ASR permits, aliases can reach
            # this point concurrently; one becomes the leader and followers wait for its result.
            cache_leader, cached_artifacts = ctx.asr_artifact_cache.claim(cache_key)
            if not cache_leader:
                if sem is not None:
                    sem.release()
                    sem = None
                try:
                    if cached_artifacts.aligned:
                        assert isinstance(active_provider, dict)
                        _store_provider_align_artifacts(
                            ep, cached_artifacts.artifacts, active_provider, align_hash or ""
                        )
                    else:
                        _store_asr_artifacts(ep, cached_artifacts.artifacts, recipe)
                except Exception as exc:  # noqa: BLE001
                    stats.errors.append(f"{ep.uid}: ASR dedupe store: {exc}")
                    print(
                        f"[enrich] transcript asr dedupe-store error {ep_ref}: {exc}",
                        flush=True,
                    )
                    continue
                stats.reused += 1
                print(
                    f"[enrich] transcript asr reused {ep_ref} reason=deduplicated-run",
                    flush=True,
                )
                continue
            if ctx.asr_abort_event is not None and ctx.asr_abort_event.is_set():
                ctx.asr_artifact_cache.abort(cache_key)
                if sem is not None:
                    sem.release()
                    sem = None
                stats.defer("prior-timeout")
                continue

            native_gate_acquired = False
            if ctx.native_work_gate is not None:
                native_gate_acquired = ctx.native_work_gate.acquire(
                    kind="asr", label=ep.uid or ep.guid, stop=ctx.stop
                )
                if not native_gate_acquired:
                    ctx.asr_artifact_cache.abort(cache_key)
                    if sem is not None:
                        sem.release()
                        sem = None
                    stats.defer("native-gate-stop")
                    continue

            audio_tmp = _tmp.TemporaryDirectory()
            audio_path = Path(audio_tmp.name) / "audio.m4a"
            try:
                _download_audio_file(ep.hosted_audio_url, audio_path)
            except Exception as exc:  # noqa: BLE001
                ctx.asr_artifact_cache.abort(cache_key)
                audio_tmp.cleanup()
                if native_gate_acquired and ctx.native_work_gate is not None:
                    ctx.native_work_gate.release(kind="asr")
                    native_gate_acquired = False
                if sem is not None:
                    sem.release()
                    sem = None
                stats.errors.append(f"{ep.uid}: audio download: {exc}")
                print(
                    f"[enrich] transcript audio-download error {ep_ref}: {exc}",
                    flush=True,
                )
                continue

            probe_source = _refresh_served_duration_from_audio(
                ep,
                audio_path,
                getattr(ctx.ffmpeg, "binary", "ffmpeg"),
            )
            if probe_source == "hosted":
                served_duration = episode_served_duration_seconds(ep)
                print(
                    f"[enrich] transcript audio-probe {ep_ref} duration_s={served_duration:.1f}",
                    flush=True,
                )

            dur_h, duration_source = _episode_duration_hours(ep)
            if probe_source == "hosted":
                duration_source = "hosted"
            duration_label = f"{dur_h:.1f}" if duration_source != "unknown" else "unknown"
            mode = "align" if align_sections else "transcribe"
            if not _asr_local_duration_eligible(ctx, dur_h):
                ctx.asr_artifact_cache.abort(cache_key)
                audio_tmp.cleanup()
                if native_gate_acquired and ctx.native_work_gate is not None:
                    ctx.native_work_gate.release(kind="asr")
                    native_gate_acquired = False
                if sem is not None:
                    sem.release()
                    sem = None
                stats.defer("external-required")
                _log_asr_external_required(
                    ep_ref,
                    duration_hours=dur_h,
                    duration_source=duration_source,
                    local_max_hours=ctx.asr_local_max_duration_hours,
                )
                continue
            fits_budget, estimate_s, remaining_s = _asr_fits_remaining_budget(
                ctx, dur_h, runtime_log
            )
            if not fits_budget:
                ctx.asr_artifact_cache.abort(cache_key)
                audio_tmp.cleanup()
                if native_gate_acquired and ctx.native_work_gate is not None:
                    ctx.native_work_gate.release(kind="asr")
                    native_gate_acquired = False
                if sem is not None:
                    sem.release()
                    sem = None
                stats.defer("insufficient-budget")
                estimate_label = f"{estimate_s / 60:.1f}" if estimate_s is not None else "unknown"
                remaining_label = (
                    f"{max(0.0, remaining_s) / 60:.1f}" if remaining_s is not None else "unknown"
                )
                print(
                    f"[enrich] transcript asr skipped {ep_ref} reason=insufficient-budget "
                    f"estimate_m={estimate_label} remaining_m={remaining_label}",
                    flush=True,
                )
                continue

            timeout_s = _asr_timeout_seconds(ctx, dur_h)
            timeout_label = f"{timeout_s / 60:.1f}" if timeout_s is not None else "disabled"
            print(
                f"[enrich] transcript asr start {ep_ref} mode={mode} duration_h={duration_label} "
                f"duration_source={duration_source} timeout_m={timeout_label}",
                flush=True,
            )

            # Keep the backend call on a helper thread so the orchestrator can poll the item
            # deadline. Production's process-local backend runs native inference in a persistent
            # child that ``terminate_active`` can kill/restart; injected in-process test/legacy
            # backends retain the conservative abandoned-thread fallback. Results arriving after
            # a timeout are discarded and never reported as completed work.
            _artifacts: list = []
            _err: list[Exception] = []
            _aligned: list[bool] = []
            _needs_fresh_asr: list[bool] = []
            _alignment_ineligible_reason: list[str] = []
            _release_abandoned_asr_slot = threading.Event()
            _release_abandoned_native_gate = threading.Event()

            # Bind per-iteration values as default args so the closure captures their
            # current values, not a reference that may change in future loop iterations
            # (ruff B023).  The thread calls _infer() with no positional args.
            vocabulary = asr_vocabulary(
                ep, ctx.storage, source_roster_rows(ctx.state_dir, src_key, episodes)
            )

            def _infer(
                _at=align_sections,
                _ep_ref=ep_ref,
                _audio=audio_path,
                _audio_tmp=audio_tmp,
                _result=_artifacts,
                _errors=_err,
                _was_aligned=_aligned,
                _needs_fresh=_needs_fresh_asr,
                _ineligible_reason=_alignment_ineligible_reason,
                _sem=sem,
                _release_abandoned=_release_abandoned_asr_slot,
                _native_gate=ctx.native_work_gate,
                _release_native=_release_abandoned_native_gate,
                _backend=backend,
                _recipe=recipe,
                _initial_prompt=initial_prompt,
                _vocabulary=vocabulary,
            ) -> None:
                try:

                    def _transcribe_fresh():
                        return _backend.run_inference(
                            InferenceJob(
                                task="transcribe",
                                inputs={
                                    "audio_path": _audio,
                                    "model": _asr_model,
                                    "language": city.asr_language or None,
                                    "compute_type": city.asr_compute_type,
                                    "beam_size": city.asr_beam_size,
                                    "initial_prompt": _initial_prompt,
                                    "vocabulary": _vocabulary,
                                    "cpu_threads": cpu_threads,
                                },
                                recipe_hash=_recipe,
                            )
                        ).output

                    if _at:
                        try:
                            _result.append(
                                _backend.run_inference(
                                    InferenceJob(
                                        task="align",
                                        inputs={
                                            "audio_path": _audio,
                                            "sections": _at,
                                            "model": city.asr_alignment_model,
                                            "language": city.asr_language or None,
                                            "compute_type": city.asr_compute_type,
                                            "cpu_threads": cpu_threads,
                                            "interpolate_method": city.asr_alignment_interpolate,
                                        },
                                        recipe_hash=_recipe,
                                    )
                                ).output
                            )
                            _was_aligned.append(True)
                        except Exception as _align_exc:  # noqa: BLE001
                            _quality_error = getattr(asr_mod, "AlignmentQualityError", None)
                            if _quality_error is not None and isinstance(
                                _align_exc, _quality_error
                            ):
                                _ineligible_reason.append("raw-coverage-below-90-percent")
                                _needs_fresh.append(True)
                                print(
                                    f"[enrich] transcript alignment-ineligible {_ep_ref}; "
                                    "queued for full ASR: "
                                    f"{_align_exc}",
                                    flush=True,
                                )
                                return
                            reason = "alignment-error"
                            if ctx.lane == "align":
                                _ineligible_reason.append(reason)
                                _needs_fresh.append(True)
                                print(
                                    f"[enrich] transcript {reason} {_ep_ref}; "
                                    f"queued for full ASR: {_align_exc}",
                                    flush=True,
                                )
                                return
                            print(
                                f"[enrich] transcript {reason} {_ep_ref}, "
                                f"retrying as transcribe: {_align_exc}",
                                flush=True,
                            )
                            _result.append(_transcribe_fresh())
                            _was_aligned.append(False)
                            _ineligible_reason.append(reason)
                    else:
                        _result.append(_transcribe_fresh())
                        _was_aligned.append(False)
                except Exception as _exc:  # noqa: BLE001
                    _errors.append(_exc)
                finally:
                    if _release_abandoned.is_set() and _sem is not None:
                        _sem.release()
                    if _release_native.is_set() and _native_gate is not None:
                        _native_gate.release(kind="asr")
                    _audio_tmp.cleanup()

            # CR2-CP-40: ep.uid can be falsy for a not-yet-assigned-uid episode; use the same
            # ep.uid or ep.guid fallback already established elsewhere in this function instead
            # of slicing ep.uid directly (None[:8] raises TypeError).
            _t = threading.Thread(target=_infer, daemon=True, name=f"asr-{label[:8]}")
            _asr_started_at = time.monotonic()
            _t.start()

            _abandoned = False
            _timeout_at = time.monotonic() + timeout_s if timeout_s is not None else None
            # Register the in-flight inference so the heartbeat's progress snapshot shows a busy
            # ASR shard as busy. Native inference runs in a killable child process, so without this
            # the per-thread PROGRESS registry is empty for the whole (possibly multi-hour)
            # transcription and a healthy run is indistinguishable from a hung one — the exact
            # failure progress.py exists to prevent (run #25). Cleared on every exit via finally.
            _asr_progress = PROGRESS.start(source=city.slug, uid=str(label), phase=f"asr-{mode}")
            try:
                while _t.is_alive():
                    # Do not abandon active ASR merely because a newer scheduled ASR run is queued
                    # or the start cutoff has passed. Once native transcription starts, let it
                    # finish unless the separate backstop timeout below fires.
                    if _timeout_at is not None and time.monotonic() >= _timeout_at:
                        _abandoned = True
                        ctx.asr_artifact_cache.abort(cache_key)
                        message = f"{label}: ASR timeout after {timeout_s / 60:.1f}m"
                        stats.errors.append(message)
                        stats.defer("timeout")
                        _record_asr_timeout(ep)
                        terminate = getattr(backend, "terminate_active", None)
                        worker_terminated = bool(terminate()) if callable(terminate) else False
                        if worker_terminated:
                            _t.join(timeout=10)
                        if worker_terminated and not _t.is_alive():
                            print(
                                f"[enrich] transcript asr timeout {ep_ref} seconds={timeout_s:.0f} "
                                "worker=terminated result=discarded",
                                flush=True,
                            )
                            if sem is not None:
                                sem.release()
                                sem = None
                            if native_gate_acquired and ctx.native_work_gate is not None:
                                ctx.native_work_gate.release(kind="asr")
                                native_gate_acquired = False
                        else:
                            if ctx.asr_abort_event is not None:
                                ctx.asr_abort_event.set()
                            print(
                                f"[enrich] transcript asr timeout {ep_ref} seconds={timeout_s:.0f} "
                                "(inference continues in background, result discarded; "
                                "remaining ASR skipped this run)",
                                flush=True,
                            )
                            if sem is not None:
                                _release_abandoned_asr_slot.set()
                                sem = None
                            if native_gate_acquired and ctx.native_work_gate is not None:
                                _release_abandoned_native_gate.set()
                                native_gate_acquired = False
                            if ctx.asr_abandoned_event is not None:
                                ctx.asr_abandoned_event.set()
                        break
                    time.sleep(2)
            finally:
                PROGRESS.finish(_asr_progress)

            if _abandoned:
                # Only the combined-enrich (lane=None) path sets fast_yield_exit; the transcribe/
                # align lanes pass None, so this is a no-op there. When it is set, a backstop
                # timeout that coincides with a code/human supersession fast-exits so the queued
                # build can deploy without waiting on native ASR teardown.
                if ctx.fast_yield_exit is not None and _requests_fast_yield_exit(ctx.stop):
                    ctx.fast_yield_exit()
                continue

            if _needs_fresh_asr:
                _mark_provider_align_ineligible(
                    ep,
                    recipe,
                    _alignment_ineligible_reason[0],
                )
                ctx.asr_artifact_cache.abort(cache_key)
                if sem is not None:
                    sem.release()
                    sem = None
                if native_gate_acquired and ctx.native_work_gate is not None:
                    ctx.native_work_gate.release(kind="asr")
                    native_gate_acquired = False
                audio_tmp.cleanup()
                stats.defer(
                    "alignment-low-quality"
                    if _alignment_ineligible_reason[0] == "raw-coverage-below-90-percent"
                    else "alignment-error"
                )
                continue

            if _err:
                ctx.asr_artifact_cache.abort(cache_key)
                if sem is not None:
                    sem.release()
                    sem = None
                if native_gate_acquired and ctx.native_work_gate is not None:
                    ctx.native_work_gate.release(kind="asr")
                    native_gate_acquired = False
                audio_tmp.cleanup()
                stats.errors.append(f"{ep.uid}: ASR: {_err[0]}")
                print(
                    f"[enrich] transcript asr error {ep_ref}: {_err[0]}",
                    flush=True,
                )
                continue

            if not _artifacts:
                ctx.asr_artifact_cache.abort(cache_key)
                if sem is not None:
                    sem.release()
                    sem = None
                if native_gate_acquired and ctx.native_work_gate is not None:
                    ctx.native_work_gate.release(kind="asr")
                    native_gate_acquired = False
                audio_tmp.cleanup()
                stats.errors.append(f"{ep.uid}: ASR: inference produced no result")
                print(
                    f"[enrich] transcript asr error {ep_ref}: inference produced no result",
                    flush=True,
                )
                continue

            artifacts = _artifacts[0]
            if _alignment_ineligible_reason:
                _mark_provider_align_ineligible(ep, recipe, _alignment_ineligible_reason[0])
            # Publish before releasing the ASR slot so every follower observes completed bytes.
            ctx.asr_artifact_cache.complete(cache_key, artifacts, aligned=_aligned[0])
            if sem is not None:
                sem.release()
                sem = None
            if native_gate_acquired and ctx.native_work_gate is not None:
                ctx.native_work_gate.release(kind="asr")
                native_gate_acquired = False
            audio_tmp.cleanup()

            try:
                if _aligned[0] and align_sections:
                    assert isinstance(active_provider, dict)
                    _store_provider_align_artifacts(
                        ep,
                        artifacts,
                        active_provider,
                        align_hash or "",
                    )
                else:
                    _store_asr_artifacts(ep, artifacts, recipe)
                asr_elapsed = time.monotonic() - _asr_started_at
                runtime_log.append(
                    transcribe_seconds=asr_elapsed,
                    recording_seconds=max(0.0, dur_h) * 3600.0,
                )
                if _aligned[0]:
                    stats.aligned += 1
                    outcome = "aligned"
                else:
                    stats.transcribed += 1
                    outcome = "transcribed"
                stats.ran += 1
                if recheck_asr_key:
                    stats.asr_migration_regenerated += 1
                if ctx.transcript_quality_state_dir is not None:
                    try:
                        record_l1_sample(
                            ctx.transcript_quality_state_dir,
                            source_key=src_key,
                            body_key=quality_body_key_value,
                            body_name=quality_body_name,
                            episode_uid=label,
                            method="align" if _aligned[0] else "transcribe",
                            coverage=artifacts.coverage,
                            word_logprob_mean=artifacts.word_logprob_mean,
                            word_logprob_p10=artifacts.word_logprob_p10,
                            model_id=city.asr_model,
                            recipe_hash=recipe,
                            max_events=ctx.transcript_quality_raw_log_cap,
                        )
                    except Exception as exc:  # noqa: BLE001 - L1 telemetry is best-effort
                        print(
                            f"[enrich] transcript l1-telemetry error {ep_ref}: {exc}",
                            flush=True,
                        )
                print(
                    f"[enrich] transcript asr done {ep_ref} method={outcome} "
                    f"asr_seconds={asr_elapsed:.1f} "
                    f"recording_seconds={max(0.0, dur_h) * 3600.0:.1f} "
                    f"ratio={runtime_log.average_ratio():.3f}",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001
                stats.errors.append(f"{ep.uid}: ASR store: {exc}")
                print(
                    f"[enrich] transcript store error {ep_ref}: {exc}",
                    flush=True,
                )
            finally:
                # Belt-and-suspenders: release semaphore if not already released.
                if sem is not None:
                    sem.release()
                    sem = None
                if native_gate_acquired and ctx.native_work_gate is not None:
                    ctx.native_work_gate.release(kind="asr")
                    native_gate_acquired = False

        return stats


def _diarize_spec_hash(ep: Episode, model: str, embedding_model: str) -> str:
    spec = {
        "v": DIARIZE_PIPELINE_VERSION,
        "audio": ep.audio_key or ep.hosted_audio_url,
        "words": ep.transcript_words_key,
        "transcript": ep.transcript_spec_hash,
        "model": model,
        "embedding_model": embedding_model,
    }
    blob = json.dumps(spec, separators=(",", ":"), sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


# Engines whose artifacts the stage will adopt, preferred first. An artifact is addressed by
# audio + recipe (never the transcript), and the engine name is part of the recipe, so each
# producer's output has its own key and the stage looks for them in this order.
_DIARIZE_ENGINES = ("tpu-jax", "onnx", "sherpa-onnx")


def _diarize_engine_identity(
    ep: Episode, src_key: str, uid: str, model: str, embedding_model: str, engine: str
) -> tuple[str, EngineKeys, dict]:
    """``(spec, keys, recipe)`` of one engine's artifact for this episode: audio + recipe only."""
    from citypods.diarize import _EMBEDDING_RECIPES

    recipe = engine_recipe(
        model=model,
        embedding_model=embedding_model,
        threshold=_EMBEDDING_RECIPES[embedding_model]["clustering_threshold"],
        engine=engine,
    )
    spec = engine_spec_hash(
        ep.audio_key or ep.hosted_audio_url or "", recipe, pipeline_version=DIARIZE_PIPELINE_VERSION
    )
    return spec, engine_keys(src_key, uid, spec), recipe


def _diarize_engine_keys(
    ep: Episode, src_key: str, uid: str, model: str, embedding_model: str, engine: str
) -> EngineKeys:
    return _diarize_engine_identity(ep, src_key, uid, model, embedding_model, engine)[1]


def _diarize_runtime_recipe(model: str, embedding_model: str) -> str:
    """Identify a runtime profile without mixing content-addressed episode inputs into it."""
    return f"{DIARIZE_PIPELINE_VERSION}:{model}:{embedding_model}"


def _diarize_object_key(src_key: str, uid: str, spec: str) -> str:
    return f"transcripts/{src_key}/{uid}-diarize-{spec}.speakers.json"


class NativeDiarizeStage:
    """Run R7 native diarization on hosted audio without modifying transcript wording."""

    name = "native_diarize"
    version = DIARIZE_PIPELINE_VERSION

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        stats = StageStats(self.name)
        config = ctx.speaker_config or {}
        if not config.get("enabled") or ctx.dry_run or ctx.storage is None:
            return stats
        if ctx.speaker_store is None:
            return stats
        model = str(config.get("model") or DEFAULT_DIARIZE_MODEL)
        embedding_model = str(config.get("embedding_model") or DEFAULT_EMBEDDING_MODEL)
        runtime_recipe = _diarize_runtime_recipe(model, embedding_model)
        runtime_log = DiarizeRuntimeLog(ctx.diarize_runtime_log_path)
        canonical_city_slug = city.city_entity or city.slug

        candidates = self._collect_candidates(
            city,
            episodes,
            ctx,
            stats,
            config=config,
            model=model,
            embedding_model=embedding_model,
            canonical_city_slug=canonical_city_slug,
        )
        if candidates:
            # Resolve the store before any audio is downloaded: a missing bucket should fail the
            # run here, not after hours of diarization.
            ctx.speaker_store.backend  # noqa: B018
            self._run_admitted(
                candidates,
                ctx,
                stats,
                runtime_log=runtime_log,
                runtime_recipe=runtime_recipe,
                model=model,
                embedding_model=embedding_model,
                canonical_city_slug=canonical_city_slug,
            )
        return stats

    def _collect_candidates(
        self,
        city: City,
        episodes: list[Episode],
        ctx: StageContext,
        stats: StageStats,
        *,
        config: Mapping[str, Any],
        model: str,
        embedding_model: str,
        canonical_city_slug: str,
    ) -> list[_DiarizeCandidate]:
        """Apply every cheap per-episode filter up front, before any worker starts.

        Separating selection from execution is what lets admission reorder the work: the pool
        needs the whole eligible set in hand to pick a *best fit* for the remaining budget
        (review/31 §A.4), which a single fused loop consuming a generator cannot do.
        """
        from citypods.records import source_key
        from citypods.speakers import pilot_selected

        src_key = source_key(city)
        candidates: list[_DiarizeCandidate] = []
        for ep in _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=canonical_city_slug,
            work_class="transcript-diarize",
        ):
            uid = ep.uid or ep.guid
            if ep.speakers_source == "provider":
                # ProviderTranscriptDiarizeStage (the "diarize" stage) is retired: a citywide
                # survey (review/31 §A.5) found the caption-provider colon-prefix format it
                # depended on (`NAME: text`) never once matched real data across every provider
                # currently integrated -- captions come back either fully unmarked or with a bare
                # `>>` speaker-change chevron, never a named label. Every one of its outputs is
                # unvalidated guesswork by construction (any `Word:`-shaped line could match), so
                # an episode still carrying its stale `speakers_source="provider"` artifact must
                # not keep being treated as done -- clear it here, before the pilot_selected gate
                # below, not after: a non-pilot body's episode hits that gate's own `continue` and
                # would otherwise never reach this clearing at all, leaving a retired, unvalidated
                # artifact exposed indefinitely for every body outside the R7 pilot (native
                # diarization is never going to touch it either, so nothing else would ever clear
                # it). Clearing here is unconditional; whether the episode goes on to become a
                # real diarize candidate is still entirely up to the pilot_selected check below.
                ep.speakers_key = None
                ep.speakers_url = None
                ep.speakers_spec_hash = None
                ep.speakers_format = None
                ep.speakers_synced = False
                ep.speakers_confidence = None
                ep.speakers_pipeline_version = None
                ep.speakers_error = None
                ep.speakers_source = None
            if not pilot_selected(config, canonical_city_slug, ep.body):
                # Clear stale no-output markers from the old exact-body matcher. A later pass will
                # see newly selected bodies immediately, while valid selected artifacts reuse.
                marker = ep.stage_completion.get(self.name)
                if isinstance(marker, dict) and not marker.get("output"):
                    ep.stage_completion.pop(self.name, None)
                stats.quality("pilot-not-selected")
                continue
            if not (ep.hosted_audio_url and ep.transcript_synced and ep.transcript_words_key):
                stats.defer("missing-timed-words", sample=uid)
                continue
            # Validate now, but let the bytes go: see _DiarizeCandidate on why they are re-read
            # at admission rather than retained for every pending candidate.
            try:
                words_raw = _read_storage_bytes(ctx.storage, ep.transcript_words_key)
            except StorageReadUnavailable as exc:
                # The words object passed its HEAD check, but its data transfer exhausted the
                # storage adapter's retry budget. This is a transient prerequisite outage, not
                # a bad transcript or a reason to abort the rest of the pilot queue.
                stats.defer("timed-words-unavailable", sample=uid)
                print(
                    f"[enrich] diarize defer uid={uid} timed-words-unavailable "
                    f"key={ep.transcript_words_key!r} error={exc}",
                    flush=True,
                )
                continue
            words_valid = words_raw is not None and has_valid_timed_words(words_raw)
            del words_raw
            if not words_valid:
                stats.defer("invalid-timed-words", sample=uid)
                continue
            spec = _diarize_spec_hash(ep, model, embedding_model)
            key = _diarize_object_key(src_key, uid, spec)
            if ep.speakers_key == key and ep.speakers_synced and ctx.storage.exists(key):
                ep.speakers_url = ctx.storage.public_url(key)
                stats.reused += 1
                continue
            adopt = engine_write = None
            # review/76 §3: off while the in-run engine (sherpa-onnx) cannot write a sidecar; the
            # stage then only publishes what a pull worker stored.
            compute_here = bool(config.get("stage_compute_enabled", True))
            private = getattr(ctx, "private_storage", None)
            if private is not None:
                # review/76 §6.2: when the record already carries a matching engine block from an
                # external worker, adopt its key directly with no storage HEAD lookup.
                rec_block = ep.diarization if isinstance(ep.diarization, dict) else None
                if (
                    rec_block is not None
                    and rec_block.get("key")
                    and str(rec_block.get("pipeline_version") or "")
                    == str(DIARIZE_PIPELINE_VERSION)
                ):
                    adopt = EngineKeys(
                        artifact=str(rec_block["key"]),
                        sidecar=str(rec_block.get("sidecar") or ""),
                    )
                else:
                    store = EngineStore(private)
                    for engine in _DIARIZE_ENGINES:
                        found = _diarize_engine_keys(
                            ep, src_key, str(uid), model, embedding_model, engine
                        )
                        try:
                            if store.exists(found):
                                adopt = found
                                break
                        except Exception as exc:  # noqa: BLE001 - a store outage falls back to computing
                            print(
                                f"[enrich] diarize engine-store lookup failed uid={uid}: {exc}",
                                flush=True,
                            )
                            break
                    engine_write = _diarize_engine_keys(
                        ep, src_key, str(uid), model, embedding_model, "sherpa-onnx"
                    )
            recording_seconds = max(0.0, episode_served_duration_seconds(ep) or 0.0)
            if (
                adopt is not None
            ):  # adoption needs no audio, so an unknown duration is not a blocker
                candidates.append(
                    _DiarizeCandidate(
                        ep=ep,
                        uid=str(uid),
                        spec=spec,
                        key=key,
                        words_key=str(ep.transcript_words_key),
                        recording_seconds=recording_seconds,
                        adopt=adopt,
                    )
                )
                continue
            if not compute_here:
                stats.defer("awaiting-engine-artifact", sample=uid)
                continue
            if recording_seconds <= 0:
                # An unknown-length episode estimates at 0s, so it "fits" any remaining budget and
                # reserves only the base memory footprint -- and because best-fit-decreasing sorts
                # longest first, it lands late, exactly when the budget is tightest. That is the
                # run-51 failure mode (an unbounded item admitted because its cost was unknown)
                # with the cost hidden behind a default instead of a slow model. Defer until the
                # duration lands, the same way missing timed words are handled above.
                stats.defer("unknown-duration", sample=uid)
                continue
            candidates.append(
                _DiarizeCandidate(
                    ep=ep,
                    uid=str(uid),
                    spec=spec,
                    key=key,
                    words_key=str(ep.transcript_words_key),
                    recording_seconds=recording_seconds,
                    engine_write=engine_write,
                )
            )
        return candidates

    def _run_admitted(
        self,
        candidates: list[_DiarizeCandidate],
        ctx: StageContext,
        stats: StageStats,
        *,
        runtime_log: DiarizeRuntimeLog,
        runtime_recipe: str,
        model: str,
        embedding_model: str,
        canonical_city_slug: str,
    ) -> None:
        from citypods.diarize import prepare_models

        candidates = self._adopt_pass(
            candidates,
            ctx,
            stats,
            runtime_log=runtime_log,
            runtime_recipe=runtime_recipe,
            model=model,
            embedding_model=embedding_model,
        )
        candidates = _defer_oversized_diarize(candidates, ctx, stats)
        if not candidates:
            return
        workers = _diarize_worker_count(ctx)
        # One thread per worker slot, each claiming and then blocking on its own subprocess.
        # Threads (not a bare future-juggling loop) so every in-flight item gets its own
        # PROGRESS entry -- that registry is keyed by thread, and the heartbeat's "active work"
        # line is the only thing that makes a busy diarize pass distinguishable from a hung one.
        # Each worker is single-threaded when several run at once: measured across three GH
        # Actions CPUs, N single-threaded processes beat every other split on aggregate
        # throughput, including the same 2-thread single-job optimum run N-wide (review/31 §A.4).
        # This is the *default* -- `_DiarizeAdmission.claim()` can still grant an individual
        # memory-dominant candidate `_DIARIZE_SOLO_THREADS` instead, bounded by that class's own
        # real-time vCPU ceiling (its docstring has the full reasoning).
        default_threads = 1 if workers > 1 else _DIARIZE_SOLO_THREADS
        admission = _DiarizeAdmission(
            candidates,
            ctx=ctx,
            runtime_log=runtime_log,
            recipe=runtime_recipe,
            default_threads=default_threads,
        )
        print(
            f"[enrich] diarize pool: {len(candidates)} candidate(s), workers={workers} "
            f"default_threads_per_worker={default_threads} recipe={runtime_recipe}",
            flush=True,
        )
        # Warm the model cache once in the parent; otherwise every spawned worker misses the
        # cache and re-downloads the same ~46MB concurrently.
        try:
            prepare_models(embedding_model)
        except Exception as exc:  # noqa: BLE001 - a fetch failure defers the lane, never crashes it
            for candidate in admission.drain("model-unavailable"):
                stats.defer("model-unavailable", sample=candidate.uid)
            stats.errors.append(f"diarize models unavailable: {exc}")
            print(f"[enrich] diarize model preparation failed: {exc}", flush=True)
            return

        finalize_lock = threading.Lock()
        executor = _diarize_executor(workers)
        try:
            if workers > 1:
                pool_threads = [
                    threading.Thread(
                        target=self._worker_loop,
                        name=f"diarize-{index}",
                        args=(admission, executor, ctx, stats),
                        kwargs={
                            "finalize_lock": finalize_lock,
                            "runtime_log": runtime_log,
                            "runtime_recipe": runtime_recipe,
                            "model": model,
                            "embedding_model": embedding_model,
                            "canonical_city_slug": canonical_city_slug,
                        },
                        daemon=True,
                    )
                    for index in range(workers)
                ]
                for thread in pool_threads:
                    thread.start()
                for thread in pool_threads:
                    thread.join()
            else:
                self._worker_loop(
                    admission,
                    executor,
                    ctx,
                    stats,
                    finalize_lock=finalize_lock,
                    runtime_log=runtime_log,
                    runtime_recipe=runtime_recipe,
                    model=model,
                    embedding_model=embedding_model,
                    canonical_city_slug=canonical_city_slug,
                )
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        for candidate, reason in admission.deferred:
            stats.defer(reason, sample=candidate.uid)

    def _adopt_pass(
        self,
        candidates: list[_DiarizeCandidate],
        ctx: StageContext,
        stats: StageStats,
        *,
        runtime_log: DiarizeRuntimeLog,
        runtime_recipe: str,
        model: str,
        embedding_model: str,
    ) -> list[_DiarizeCandidate]:
        """Publish every candidate whose engine artifact is already in the private store.

        No audio, no model, no memory reservation: just the transcript join (review/76 §4). A
        candidate whose artifact cannot be loaded or validated falls back to being computed.
        """
        remaining: list[_DiarizeCandidate] = []
        lock = threading.Lock()
        for candidate in candidates:
            if candidate.adopt is None:
                remaining.append(candidate)
                continue
            try:
                self._adopt_one(
                    candidate,
                    ctx,
                    stats,
                    finalize_lock=lock,
                    runtime_log=runtime_log,
                    runtime_recipe=runtime_recipe,
                    model=model,
                    embedding_model=embedding_model,
                )
            except Exception as exc:  # noqa: BLE001 - never lose an episode to a bad artifact
                print(
                    f"[enrich] diarize adopt failed uid={candidate.uid}: {exc}",
                    flush=True,
                )
                stats.quality("diarize-adopt-failed")
                candidate.adopt = None
                if not bool((ctx.speaker_config or {}).get("stage_compute_enabled", True)):
                    stats.defer("engine-artifact-unusable", sample=candidate.uid)
                elif candidate.recording_seconds <= 0:
                    stats.defer("unknown-duration", sample=candidate.uid)
                else:
                    remaining.append(candidate)
        return remaining

    def _adopt_one(
        self,
        candidate: _DiarizeCandidate,
        ctx: StageContext,
        stats: StageStats,
        *,
        finalize_lock: threading.Lock,
        runtime_log: DiarizeRuntimeLog,
        runtime_recipe: str,
        model: str,
        embedding_model: str,
    ) -> None:
        from citypods.diarize import DiarizeArtifacts

        store = EngineStore(ctx.private_storage)
        engine_artifact = store.get(candidate.adopt)
        if engine_artifact is None:
            raise ValueError("engine artifact disappeared between lookup and read")
        words_raw = _read_storage_bytes(ctx.storage, candidate.words_key)
        if words_raw is None:
            raise ValueError(f"timed words {candidate.words_key!r} unreadable at adoption")
        words = json.loads(words_raw.decode())
        if not isinstance(words, dict):
            raise ValueError("timed transcript words must be a JSON object")
        snap = bool((ctx.speaker_config or {}).get("snap_turns_to_words", True))
        turns = attach_for_publish(engine_artifact, words, snap=snap)
        artifact = DiarizeArtifacts(
            turns=turns,
            clusters=engine_artifact.clusters,
            engine=engine_artifact.engine,
            model=engine_artifact.model or model,
        )
        speakers_url = _upload_speakers_artifact(
            candidate, artifact, ctx, model=model, embedding_model=embedding_model
        )
        # The private evidence goes first: the record must not call a meeting done without it.
        try:
            ctx.speaker_store.save_meeting(
                candidate.uid, spec_hash=candidate.spec, turns=artifact.turns
            )
        except Exception as exc:  # noqa: BLE001 - the artifact is fine; do not recompute it
            stats.defer("speaker-store-unavailable", sample=candidate.uid)
            print(
                f"[enrich] diarize defer uid={candidate.uid} speaker-store-unavailable: {exc}",
                flush=True,
            )
            return
        with finalize_lock:
            self._finalize(
                candidate,
                artifact,
                words,
                ctx,
                stats,
                speakers_url=speakers_url,
                runtime_log=runtime_log,
                runtime_recipe=runtime_recipe,
                model=model,
                embedding_model=embedding_model,
                elapsed=0.0,
                record_runtime=False,
            )
        stats.quality("diarize-adopted-engine-artifact")
        print(
            f"[enrich] diarize adopted engine artifact uid={candidate.uid} "
            f"engine={engine_artifact.engine}",
            flush=True,
        )

    def _write_engine_artifact(
        self,
        candidate: _DiarizeCandidate,
        artifact: Any,
        ctx: StageContext,
        *,
        model: str,
        embedding_model: str,
    ) -> None:
        """Best-effort: keep this CPU run's output so a re-transcription adopts, not recomputes.

        Written *before* the transcript join, so it holds engine output only (no word hashes).
        """
        if candidate.engine_write is None or getattr(ctx, "private_storage", None) is None:
            return
        try:
            from citypods.diarize import _EMBEDDING_RECIPES

            recipe = engine_recipe(
                model=model,
                embedding_model=embedding_model,
                threshold=_EMBEDDING_RECIPES[embedding_model]["clustering_threshold"],
                engine="sherpa-onnx",
            )
            obj = build_engine_artifact(
                [dict(t) for t in artifact.turns],
                recipe=recipe,
                clusters=list(getattr(artifact, "clusters", []) or []),
            )
            EngineStore(ctx.private_storage).put(candidate.engine_write, obj, None)
        except Exception as exc:  # noqa: BLE001 - a failed cache write must never fail the diarization
            print(
                f"[enrich] diarize engine-artifact write failed uid={candidate.uid}: {exc}",
                flush=True,
            )

    def _worker_loop(
        self,
        admission: _DiarizeAdmission,
        executor: Any,
        ctx: StageContext,
        stats: StageStats,
        **kwargs: Any,
    ) -> None:
        while True:
            candidate = admission.claim()
            if candidate is None:
                return
            self._run_one(candidate, admission, executor, ctx, stats, **kwargs)

    def _run_one(
        self,
        candidate: _DiarizeCandidate,
        admission: _DiarizeAdmission,
        executor: Any,
        ctx: StageContext,
        stats: StageStats,
        *,
        finalize_lock: threading.Lock,
        runtime_log: DiarizeRuntimeLog,
        runtime_recipe: str,
        model: str,
        embedding_model: str,
        canonical_city_slug: str,
    ) -> None:
        from citypods import diarize as diarize_mod

        ep, uid = candidate.ep, candidate.uid
        reservation = ctx.diarize_memory_reservation
        # Admit by *predicted* peak RSS, not trailing mem_available: several workers each grow
        # with their own meeting's length, and the runner is OOM-killed as a whole. The same
        # leading-signal reservation H8 already uses for audio encodes (review/31 §A.4).
        reserved_bytes = diarize_mod.estimate_diarize_rss_bytes(candidate.recording_seconds)
        # `claim()` already committed this reservation when it found a candidate that fit the
        # memory free at claim time (the memory-aware fast path) -- reserving again here would
        # double-count it. Only the fallback path (claim() handed out a candidate that did *not*
        # currently fit, because nothing pending did) still needs to block for it.
        if not candidate.memory_reserved and reservation is not None:
            if not reservation.reserve(reserved_bytes, label=uid, stop=ctx.stop):
                admission.release_threads(candidate.threads)
                with finalize_lock:
                    stats.defer("memory-reservation", sample=uid)
                return

        # `claim()` checked the runtime budget, but `reserve()` may then have blocked for however
        # long another worker held the memory. The reservation's stop callback only asks whether
        # the cutoff has arrived, not whether enough time remains to finish *this* meeting -- so
        # revalidate before committing to a download and an inference that no longer fits.
        fits, estimate, remaining = _diarize_fits_remaining_budget(
            ctx, runtime_log, candidate.recording_seconds, runtime_recipe
        )
        if not fits:
            if reservation is not None:
                reservation.release(reserved_bytes)
            admission.release_threads(candidate.threads)
            with finalize_lock:
                stats.defer("runtime-budget", sample=uid)
            print(
                f"[enrich] diarize defer-after-memory-wait uid={uid} "
                f"estimate_s={estimate or 0:.1f} remaining_s={remaining or 0:.1f}",
                flush=True,
            )
            return

        started_at = time.monotonic()
        try:
            words_raw = _read_storage_bytes(ctx.storage, candidate.words_key)
            if words_raw is None:
                raise ValueError(f"timed words {candidate.words_key!r} unreadable at admission")
            words = json.loads(words_raw.decode())
            if not isinstance(words, dict):
                raise ValueError("timed transcript words must be a JSON object")
            # "seeded" marks an estimate from DIARIZE_DEFAULT_RUNTIME_RATIO rather than measured
            # samples -- worth seeing in the log while a new recipe warms up.
            estimate = runtime_log.estimate_seconds(
                candidate.recording_seconds, recipe=runtime_recipe
            )
            basis = "measured" if runtime_log.has_samples_for(runtime_recipe) else "seeded"
            print(
                f"[enrich] diarize start uid={uid} body={ep.body!r} "
                f"recording_s={candidate.recording_seconds:.1f} "
                f"estimate_s={estimate:.1f} ({basis})",
                flush=True,
            )
            # PROGRESS makes a busy pass visible on the heartbeat's "active work" line; without
            # it a healthy multi-hour run is indistinguishable from a hung one until the runner
            # is killed (run 51, denton-tx, 2026-09-05).
            with (
                PROGRESS.track(source=canonical_city_slug, uid=uid, phase="diarize"),
                _download_audio(ep.hosted_audio_url) as audio_path,
            ):
                future = executor.submit(
                    diarize_mod.run_diarize_job,
                    str(audio_path),
                    model=model,
                    embedding_model=embedding_model,
                    num_threads=candidate.threads,
                    log_label=uid,
                )
                # The audio temp file must outlive the call, so the wait stays inside the
                # download context.
                artifact = future.result(timeout=_diarize_job_timeout_seconds(ctx))
            self._write_engine_artifact(
                candidate, artifact, ctx, model=model, embedding_model=embedding_model
            )
            if (ctx.speaker_config or {}).get("snap_turns_to_words", True):
                artifact.turns[:] = attach_transcript(artifact.turns, words, snap=True)
            else:
                attach_transcript_words(artifact.turns, words)
            # Outside `finalize_lock`: the object is content-addressed by `candidate.key`, so two
            # workers can never contend for the same one, and holding the lock across a network
            # write would serialize every worker's completion behind one upload -- spending
            # start-cutoff runway on waiting instead of inference.
            speakers_url = _upload_speakers_artifact(
                candidate, artifact, ctx, model=model, embedding_model=embedding_model
            )
            try:
                ctx.speaker_store.save_meeting(uid, spec_hash=candidate.spec, turns=artifact.turns)
            except Exception as exc:  # noqa: BLE001 - a store outage is retried, not a bad meeting
                with finalize_lock:
                    stats.defer("speaker-store-unavailable", sample=uid)
                print(
                    f"[enrich] diarize defer uid={uid} speaker-store-unavailable: {exc}",
                    flush=True,
                )
                return
            with finalize_lock:
                self._finalize(
                    candidate,
                    artifact,
                    words,
                    ctx,
                    stats,
                    speakers_url=speakers_url,
                    runtime_log=runtime_log,
                    runtime_recipe=runtime_recipe,
                    model=model,
                    embedding_model=embedding_model,
                    elapsed=time.monotonic() - started_at,
                )
        except StorageReadUnavailable as exc:
            # Like the collection-time validation read, an intermittent B2/R2 download must
            # remain retryable. Do not turn it into a persisted speakers_error: that would
            # describe a healthy episode as a diarization failure until another run repairs it.
            with finalize_lock:
                stats.defer("timed-words-unavailable", sample=uid)
            print(
                f"[enrich] diarize defer uid={uid} timed-words-unavailable "
                f"key={candidate.words_key!r} error={exc}",
                flush=True,
            )
        except FuturesTimeoutError:
            # The backstop fired for this item. The subprocess is abandoned rather than killed
            # (portably terminating a pool worker needs 3.14's terminate_workers); it dies with
            # the job. Admission is what keeps a run inside its budget -- this is the net for an
            # estimate miss, and it stops the pool taking any *new* work.
            admission.close("backstop")
            with finalize_lock:
                # Deferred, not failed -- the project-wide distinction. Writing `speakers_error`
                # here would persist "broken diarization" onto a healthy long meeting that simply
                # ran out of runway, where the feed-health audit and every other reader of that
                # field would see a defect until some later run happened to overwrite it.
                stats.defer("diarize-backstop", sample=uid)
            print(
                f"[enrich] diarize backstop uid={uid} body={ep.body!r} "
                f"elapsed_s={time.monotonic() - started_at:.1f}",
                flush=True,
            )
        except BrokenProcessPool as exc:
            # Every other worker is about to fail the same way, so stop rather than emit one
            # confusing error per remaining candidate. The usual cause is an entry point that
            # runs work at import time: `spawn` re-imports __main__ in each child, so anything
            # not behind `if __name__ == "__main__"` re-executes there and takes the child down.
            admission.close("pool-broken")
            with finalize_lock:
                stats.defer("pool-broken", sample=uid)
                stats.errors.append(
                    f"{uid}: diarize worker pool broke ({exc}); is the entry point guarded by "
                    'if __name__ == "__main__"?'
                )
            print(f"[enrich] diarize pool broken, admission closed: {exc}", flush=True)
        except Exception as exc:  # noqa: BLE001 - per-item native inference must be restartable.
            with finalize_lock:
                ep.speakers_error = f"native-diarize-error: {exc}"
                stats.errors.append(f"{uid}: {exc}")
            print(
                f"[enrich] diarize error uid={uid} body={ep.body!r} "
                f"elapsed_s={time.monotonic() - started_at:.1f} error={exc}",
                flush=True,
            )
        finally:
            if reservation is not None:
                reservation.release(reserved_bytes)
            admission.release_threads(candidate.threads)

    def _finalize(
        self,
        candidate: _DiarizeCandidate,
        artifact: Any,
        words: dict,
        ctx: StageContext,
        stats: StageStats,
        *,
        runtime_log: DiarizeRuntimeLog,
        runtime_recipe: str,
        model: str,
        embedding_model: str,
        speakers_url: str,
        elapsed: float,
        record_runtime: bool = True,
    ) -> None:
        """Record one completed artifact. Called under `finalize_lock`: every mutation here
        touches state shared across worker threads (episode fields, the turn-evidence map, the
        runtime log, stats). The storage upload deliberately happens *before* the lock -- see
        `_upload_speakers_artifact`."""
        ep, uid = candidate.ep, candidate.uid
        # The public diarization object deliberately never contains numerical voice vectors.
        # They remain private review evidence keyed to this exact recipe.
        ep.speakers_key = candidate.key
        ep.speakers_url = speakers_url
        ep.speakers_spec_hash = candidate.spec
        ep.speakers_format = "json"
        ep.speakers_synced = True
        ep.speakers_confidence = None
        ep.speakers_pipeline_version = DIARIZE_PIPELINE_VERSION
        ep.speakers_error = None
        ep.speakers_source = "native"
        if (
            record_runtime
        ):  # an adopted artifact took no diarization time: keep it out of the estimator
            runtime_log.append(
                diarize_seconds=elapsed,
                recording_seconds=candidate.recording_seconds,
                recipe=runtime_recipe,
            )
        stats.ran += 1
        ratio = elapsed / candidate.recording_seconds if candidate.recording_seconds > 0 else nan
        print(
            f"[enrich] diarize done uid={uid} body={ep.body!r} elapsed_s={elapsed:.1f} "
            f"recording_s={candidate.recording_seconds:.1f} ratio={ratio:.3f}",
            flush=True,
        )


def _upload_speakers_artifact(
    candidate: _DiarizeCandidate,
    artifact: Any,
    ctx: StageContext,
    *,
    model: str,
    embedding_model: str,
) -> str:
    """Write one public diarization object and return its URL.

    Deliberately callable without `finalize_lock`. The key is content-addressed by the audio,
    transcript and recipe, so concurrent workers never target the same object, and the payload is
    built from this worker's own artifact -- nothing here touches shared state.
    """
    from citypods.speakers import public_turn

    payload = {
        "schema": "2",
        "basis": "served",
        "source": "native",
        "engine": getattr(artifact, "engine", "sherpa-onnx"),
        "model": getattr(artifact, "model", model),
        "embedding_recipe": embedding_model,
        # The public object deliberately never contains numerical voice vectors.
        "clusters": getattr(artifact, "clusters", []),
        "turns": [public_turn(turn) for turn in artifact.turns],
    }
    with tempfile.TemporaryDirectory() as directory:
        dest = Path(directory) / "speakers.json"
        dest.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True))
        return ctx.storage.put_file(candidate.key, dest, "application/json")


def _naming_run_digest(
    registry: Mapping[str, Any],
    evaluation: Mapping[str, Any],
    *,
    minimum_score: float,
    min_verdicts: int,
    min_precision: float,
    min_member_verdicts: int,
    capture_context: str,
) -> str:
    """Digest every run-scoped input to a naming decision (review/31 §C.5).

    Deliberately coarse: one new voice profile can change the outcome for any episode in the
    backlog, so there is no useful per-episode slice of this. Coarse is also what makes it safe --
    the failure mode to avoid is a stale skip, not a redundant re-projection.
    """
    people = [
        {
            "id": str(ident),
            "name": person.get("display_name"),
            "status": person.get("status"),
            "section": person.get("section"),
            "aliases": sorted(str(alias) for alias in person.get("aliases") or []),
            # Reference *count* rather than the vectors: adding one changes matching, and the
            # embeddings themselves must not be hashed into state that leaves this process.
            "references": len(person.get("references") or []),
            "recipes": sorted(
                {
                    str(row.get("embedding_recipe"))
                    for row in person.get("references") or []
                    if isinstance(row, Mapping)
                }
            ),
            "body_key": person.get("body_key"),
        }
        for ident, person in sorted((registry.get("people") or {}).items())
        if isinstance(person, Mapping)
    ]
    payload = {
        "version": IDENTITY_PIPELINE_VERSION,
        "people": people,
        # Verdict count is enough: the table is rebuilt from these rows, and rows are append-only.
        "verdicts": len(evaluation.get("reviews") or []),
        # Every threshold that can change a decision. Omitting one means raising it leaves
        # already-published names in place, and lowering it fails to release newly eligible ones,
        # until some unrelated input happens to move.
        "thresholds": [minimum_score, min_verdicts, min_precision, min_member_verdicts],
        # Written into every ledger row, so an operator editing it in `speaker_config` must
        # re-project -- otherwise the rows keep the previous context until some unrelated input
        # happens to move, which is the stale skip this digest exists to prevent.
        "capture_context": capture_context,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _naming_projection_fingerprint(ep: Episode, *, run_digest: str) -> str:
    """Digest one episode's own naming inputs, plus the run-scoped digest.

    Includes the current pull-quote attributions, which are this projection's only mutation of a
    durable record. If an episode record comes back without them -- a lost or rolled-back push --
    the fingerprint differs and the work is redone, rather than being skipped forever on the
    strength of a marker that outlived its output.
    """
    payload = {
        "run": run_digest,
        "speakers": ep.speakers_key,
        "spec": ep.speakers_spec_hash,
        "words": ep.transcript_words_key,
        "body": ep.body,
        "roster": sorted(
            (str(item.get("name")), str(item.get("section") or ""), str(item.get("status") or ""))
            for item in ep.minutes_roster or ()
            if isinstance(item, Mapping)
        ),
        "attribution": sorted(
            (
                str(item.get("candidate_id")),
                str((item.get("speaker_attribution") or {}).get("display_name") or ""),
                str((item.get("speaker_attribution") or {}).get("status") or ""),
            )
            for item in ep.moment_pullquote_candidates or ()
            if isinstance(item, Mapping)
        ),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


class SpeakerIdentityStage:
    """Observe minutes continuity and project named turns onto already-grounded R6 quotes."""

    name = "speaker_identity"
    version = IDENTITY_PIPELINE_VERSION

    def _naming_decisions(
        self,
        private_turns: list,
        matches_by_turn: list[list[dict[str, Any]]],
        *,
        cue_candidates: list[dict[str, Any]],
        roster: list[dict[str, Any]],
        membership: list[dict[str, Any]],
        registry: Mapping[str, Any],
        precision_table,
        city_slug: str,
        body: str,
        scoped_body_key: str,
        minimum_score: float,
        min_verdicts: int,
        min_precision: float,
        min_member_verdicts: int,
    ) -> list:
        """Decide, per fused candidate, whether a name may be published (review/31 §C.4).

        Normalizes every available signal to the same claim -- *signal S proposes name N for
        cluster C* -- fuses them, then applies the tiered policy. Replaces the single
        `auto_publish_allowed` flag per episode, which could not express "confirm this member but
        auto-name that staffer" and whose 30-review-per-cell threshold multiplied as
        `30 x cities x bodies`.
        """
        from citypods import naming
        from citypods.speakers import _norm as norm_name
        from citypods.speakers import canonical_name, classify_speaker_tier

        def _names(rows: Iterable[Mapping[str, Any]]) -> set[str]:
            return {
                norm_name(item.get("name"))
                for item in rows or ()
                if isinstance(item, Mapping) and str(item.get("name") or "").strip()
            }

        roster_names = _names(roster)
        # Membership only speaks where this meeting's own minutes have not arrived yet. Once they
        # have, the roster is both stricter and better evidence, and letting the standing list add
        # a second untimed signal on top would only inflate the combination.
        membership_names = set() if roster_names else _names(membership)
        cue_kinds_by_name: dict[str, set[str]] = {}
        proposals: list[naming.NameProposal] = []

        # Official spellings this meeting can correct an ASR-heard name against. The roster is
        # preferred (it is this meeting's own document); standing membership covers the weeks
        # before it publishes.
        official_names = [
            str(row.get("name"))
            for row in (list(roster or ()) or list(membership or ()))
            if isinstance(row, Mapping) and str(row.get("name") or "").strip()
        ]

        for candidate in cue_candidates:
            cluster = str(candidate.get("cluster") or "")
            # Snap onto the official spelling before anything else looks at this name. Without it
            # a cue heard as "Gerrard Hudspeth" and a roster reading "Gerard Hudspeth" are two
            # candidates carrying one signal each -- so both fail the agreement rule and the
            # member is silently never named, which is also why published minutes could not
            # correct a misspelling they never met.
            name = canonical_name(str(candidate.get("display_name") or "").strip(), official_names)
            if not cluster or not name:
                continue
            kinds = cue_kinds_by_name.setdefault(norm_name(name), set())
            kinds.add(str(candidate.get("cue_kind") or ""))
            signal = (
                naming.SIGNAL_CHAIR_CUE
                if str(candidate.get("kind") or "") == "chair-reference"
                else naming.SIGNAL_SELF_INTRO
            )
            proposals.append(naming.NameProposal(cluster, name, signal))
            # A spoken title alongside the name is its own observation: it tiers the speaker, and
            # it is what lets a staff presenter with no roster entry and no voice print reach two
            # signals at all. `title_cue` is a separate field from `cue_kind` because a title can
            # ride inside a cue of another kind ("the chair recognizes Council Member Jane Doe").
            title_cue = str(candidate.get("title_cue") or "")
            if title_cue in TITLE_CUE_KINDS:
                kinds.add(title_cue)
                proposals.append(naming.NameProposal(cluster, name, naming.SIGNAL_TITLE_CUE))

        for turn, matches in zip(private_turns, matches_by_turn, strict=True):
            if not isinstance(turn, Mapping) or not matches:
                continue
            best = matches[0]
            if float(best.get("score") or -1.0) < minimum_score:
                continue
            name = canonical_name(str(best.get("display_name") or "").strip(), official_names)
            cluster = str(turn.get("cluster") or "")
            if name and cluster:
                proposals.append(naming.NameProposal(cluster, name, naming.SIGNAL_VOICE_PRINT))

        # Both untimed signals corroborate a name something else already proposed; neither ever
        # originates one, so they are added only against existing proposals rather than iterated
        # in their own right. Two of them together still cannot name anyone -- `UNTIMED_SIGNALS`.
        for proposal in list(proposals):
            normalized = norm_name(proposal.display_name)
            for names, signal in (
                (roster_names, naming.SIGNAL_ROSTER),
                (membership_names, naming.SIGNAL_MEMBERSHIP),
            ):
                if normalized in names:
                    proposals.append(
                        naming.NameProposal(proposal.cluster, proposal.display_name, signal)
                    )

        # Canonicalized on the same basis as the proposals above, or the comparison is made
        # against a different spelling of the same name: a member whose registry entry predates a
        # minutes spelling change would fail the established check forever, silently, despite
        # holding an approved voice profile.
        # Scoped to this body. Registry-wide, an approved profile for a *different* city's Jane
        # Doe would satisfy the member-confirmation check for the local Jane Doe -- publishing a
        # name no reviewer ever confirmed for this body. `allowed_ids` was already scoped for
        # exactly this reason (review/31 §C.4.3); this comparison was not.
        confirmed_names = [
            canonical_name(str(person.get("display_name") or ""), official_names)
            for person in (registry.get("people") or {}).values()
            if isinstance(person, Mapping)
            and person.get("status") == "active"
            and person.get("body_key") == scoped_body_key
        ]
        # Tiering asks "is this person on the body", which is exactly what standing membership
        # answers -- so it stands in for the roster here while minutes are pending. This is safe
        # in a way feeding `roster_person_ids` would not be: tiering only decides how much
        # scrutiny a name gets, it never removes a name or marks one confirmed.
        tier_roster = list(roster or ()) or list(membership or ())

        def _tier_of(name: str) -> str:
            return classify_speaker_tier(
                name, roster=tier_roster, cue_kinds=cue_kinds_by_name.get(norm_name(name), ())
            )

        return [
            naming.decide(
                candidate,
                precision_table,
                city_slug=city_slug,
                body=body,
                min_verdicts=min_verdicts,
                min_precision=min_precision,
                min_member_verdicts=min_member_verdicts,
                confirmed_names=confirmed_names,
            )
            for candidate in naming.fuse_proposals(proposals, tier_of=_tier_of)
        ]

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods import naming
        from citypods.speakers import _norm as _norm_display
        from citypods.speakers import (
            body_key,
            body_membership,
            canonical_name,
            chair_reference_candidates,
            cue_identity,
            naming_candidate_id,
            observe_attendance,
            pilot_capture_context,
            pilot_selected,
            profile_matches,
            quote_attribution,
            reference_candidate_id,
            refresh_membership_status,
            roster_person_ids,
            self_introduction_candidates,
            shadow_candidate_id,
        )

        stats = StageStats(self.name)
        store = ctx.speaker_store
        if store is None or ctx.storage is None or ctx.dry_run:
            return stats
        canonical_city_slug = city.city_entity or city.slug
        # Nothing here to observe or name: leave the private bucket alone.
        if not any(
            pilot_selected(ctx.speaker_config or {}, canonical_city_slug, ep.body)
            for ep in episodes
        ):
            return stats
        registry = store.registry()
        for ep in episodes:
            if not pilot_selected(ctx.speaker_config or {}, canonical_city_slug, ep.body):
                continue
            if ep.minutes_roster or ep.minutes_votes:
                # Compare against standing membership *before* observing, or this roster's own
                # names would be in the set it is being checked against. A roster that shares no
                # one with an established membership is the signature of a parse that succeeded
                # on the wrong text: name-shape validation rejects "a quorum was established",
                # but not a well-formed name lifted from the wrong part of the document, and a
                # plausible-but-wrong roster still narrows `allowed_ids`. A real body does not
                # replace its entire membership between meetings; a body with no history yet
                # (onboarding) has no established set to be disjoint from, so it is not counted.
                standing = [
                    str(row.get("name"))
                    for row in body_membership(
                        registry, city_slug=canonical_city_slug, body=ep.body
                    )
                ]
                known = {_norm_display(name) for name in standing}
                # Compared on canonical spellings: a minutes correction ("Gerrard" -> "Gerard") is
                # precisely what canonicalization absorbs elsewhere, and would otherwise read here
                # as a roster parsed from the wrong text -- raising a feed-health issue for the
                # system working as designed.
                incoming = {
                    _norm_display(canonical_name(str(row.get("name")), standing))
                    for row in ep.minutes_roster or ()
                    if isinstance(row, Mapping) and str(row.get("name") or "").strip()
                }
                if known and incoming and not (known & incoming):
                    # Log and count only. `minutes_roster` belongs to the audio lane, so a status
                    # written here is dropped by the speaker-identity lane's foreign-block
                    # protection on push -- the audit would never see it. `check_roster_quality`
                    # derives the same signal from records instead, which is also the pattern the
                    # other record-only checks use.
                    stats.quality("minutes-roster-disjoint-from-membership")
                    print(
                        f"[enrich] roster shares no member with prior meetings of this body "
                        f"uid={ep.uid or ep.guid} body={ep.body!r} "
                        f"parsed={len(incoming)} known={len(known)}",
                        flush=True,
                    )
                observe_attendance(
                    registry,
                    city_slug=canonical_city_slug,
                    body=ep.body,
                    episode_uid=ep.uid or ep.guid,
                    published=ep.published,
                    roster=ep.minutes_roster,
                    votes=ep.minutes_votes,
                )
        refresh_membership_status(registry)
        evaluation = store.evaluation()
        # Rebuilt from the review ledger each run rather than persisted alongside it -- one source
        # of truth for what humans actually ruled (review/31 §C.4.5).
        naming_config = ctx.speaker_config.get("naming") or {}
        precision_table = naming.PrecisionTable.from_evaluation(evaluation)
        naming_min_verdicts = int(naming_config.get("min_verdicts", naming.DEFAULT_MIN_VERDICTS))
        naming_min_precision = float(
            naming_config.get("min_precision", naming.DEFAULT_MIN_PRECISION)
        )
        naming_min_member_verdicts = int(
            naming_config.get("min_member_verdicts", naming.DEFAULT_MIN_MEMBER_VERDICTS)
        )
        # Everything that can change a naming decision for *any* episode, hashed once per run:
        # profiles, membership, confirmed names, learned precision, and the thresholds. When it
        # moves, every episode re-projects (a new voice profile can match any of them); when it
        # does not, per-episode work reduces to the two-object read this fingerprint avoids.
        run_digest = _naming_run_digest(
            registry,
            evaluation,
            minimum_score=float(ctx.speaker_config.get("minimum_match_score", 0.75)),
            min_verdicts=naming_min_verdicts,
            min_precision=naming_min_precision,
            min_member_verdicts=naming_min_member_verdicts,
            capture_context=json.dumps(
                (ctx.speaker_config or {}).get("pilot_bodies") or [],
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        projections = evaluation.get("projections")
        if not isinstance(projections, dict):
            projections = {}
            evaluation["projections"] = projections
        for ep in episodes:
            if not pilot_selected(ctx.speaker_config or {}, canonical_city_slug, ep.body):
                continue
            if not ep.speakers_key:
                continue
            # `stage_is_dirty` deliberately keeps this stage always-revisit, because a human
            # decision must never wait on a media mutation to take effect. That is right, and it
            # is also why the skip belongs here instead: the stage still gets to look at every
            # episode, it just does no I/O for the ones where nothing that feeds a decision has
            # moved -- the common case for a six-hourly cron over a long backlog.
            projection_key = _naming_projection_fingerprint(ep, run_digest=run_digest)
            if projections.get(ep.uid or ep.guid) == projection_key:
                stats.reused += 1
                continue
            raw = _read_storage_bytes(ctx.storage, ep.speakers_key)
            try:
                payload = json.loads((raw or b"{}").decode())
            except (UnicodeDecodeError, ValueError):
                continue
            turns = payload.get("turns") if isinstance(payload, dict) else None
            if not isinstance(turns, list):
                continue
            private_episode = store.meeting(ep.uid or ep.guid) or {}
            private_turns = private_episode.get("turns")
            if private_episode.get("spec_hash") != ep.speakers_spec_hash or not isinstance(
                private_turns, list
            ):
                private_turns = turns
            capture_context = pilot_capture_context(
                ctx.speaker_config or {}, canonical_city_slug, ep.body
            )
            if capture_context is None:
                continue
            embedding_recipe = str(
                payload.get("embedding_recipe")
                or f"{city.provider}:{payload.get('model') or 'unknown'}"
            )
            engine_recipe = ":".join(
                (
                    city.provider,
                    str(payload.get("engine") or "unknown"),
                    str(ep.speakers_pipeline_version or DIARIZE_PIPELINE_VERSION),
                    str(payload.get("model") or "unknown"),
                    embedding_recipe,
                )
            )
            known_names = [
                value
                for person in (registry.get("people") or {}).values()
                if isinstance(person, dict)
                for value in [person.get("display_name"), *(person.get("aliases") or [])]
                if value
            ]
            known_names.extend(
                str(item.get("name"))
                for item in ep.minutes_roster
                if isinstance(item, dict) and item.get("name")
            )
            # Per episode, before the conditional read. Scoped inside the loop it would either be
            # undefined for the first sidecar-less episode (a provider-supplied speaker artifact
            # has no word-sidecar prerequisite) or -- worse -- silently inherit the *previous*
            # episode's cues, whose cluster labels mean different speakers in a different meeting.
            cue_candidates: list[dict[str, Any]] = []
            if ep.transcript_words_key:
                words_raw = _read_storage_bytes(ctx.storage, ep.transcript_words_key)
                try:
                    words = json.loads((words_raw or b"{}").decode())
                except (UnicodeDecodeError, ValueError):
                    words = {}
                if isinstance(words, dict):
                    reference_rows = evaluation.setdefault("reference_candidates", {})
                    if not isinstance(reference_rows, dict):
                        reference_rows = {}
                        evaluation["reference_candidates"] = reference_rows
                    # Two independent automatic naming signals feed one candidate ledger: the
                    # chair naming someone else, and a speaker naming themselves within the first
                    # ~10s of their own turn (staff presenters and public commenters routinely
                    # do the latter -- review/31 §C.3). Both are review evidence only; neither
                    # ever assigns a name. Identical (name, turn) proposals from both signals
                    # collapse to one row via `reference_candidate_id`, so a reviewer sees one
                    # item, and agreement between signals is preserved as the `cue_kind` of
                    # whichever landed first rather than duplicating the human's work.
                    cue_candidates = [
                        *chair_reference_candidates(words, private_turns, known_names=known_names),
                        *self_introduction_candidates(
                            words, private_turns, known_names=known_names
                        ),
                    ]
                    for candidate in cue_candidates:
                        candidate_id = reference_candidate_id(
                            city_slug=canonical_city_slug,
                            body=ep.body,
                            episode_uid=ep.uid or ep.guid,
                            recipe=engine_recipe,
                            proposed_name=str(candidate["display_name"]),
                            cue_start=float(candidate["cue_start"]),
                            turn=candidate,
                        )
                        if candidate_id not in reference_rows:
                            stats.quality(f"{candidate['kind']}-candidate")
                        reference_rows[candidate_id] = {
                            **candidate,
                            "candidate_id": candidate_id,
                            "city_slug": canonical_city_slug,
                            "body": ep.body or "",
                            "engine_recipe": engine_recipe,
                            "episode_uid": ep.uid or ep.guid,
                            "episode_title": ep.title,
                            "embedding_recipe": embedding_recipe,
                            "capture_context": capture_context,
                        }
            # Scoped to this body, not the whole city registry: review/31 §C.4.3 rules out a
            # global person namespace because matching against everyone the project has ever seen
            # degrades accuracy for no benefit. Invisible while one body is piloted; wrong the
            # moment a second body in the same city has profiles.
            episode_body_key = body_key(canonical_city_slug, ep.body)
            allowed_ids = {
                ident
                for ident, person in (registry.get("people") or {}).items()
                if isinstance(person, dict)
                and person.get("status") == "active"
                and person.get("body_key") == episode_body_key
            }
            # Once minutes arrive their roster is a correction constraint.  It does not make a
            # name true by itself, but it may silently replace a previous provisional voice-only
            # assignment with the next calibrated roster candidate.
            roster_ids = roster_person_ids(registry, ep.minutes_roster)
            if roster_ids is not None:
                allowed_ids &= roster_ids

            # First pass: what does the voice print alone propose for each turn? Needed before
            # any publish decision, because the decision is now per *candidate name* (its tier
            # and which signals agreed), not one flag for the whole episode (review/31 §C.4).
            minimum_score = float(ctx.speaker_config.get("minimum_match_score", 0.75))
            matches_by_turn: list[list[dict[str, Any]]] = []
            for turn in private_turns:
                if not isinstance(turn, dict) or not isinstance(turn.get("embedding"), list):
                    matches_by_turn.append([])
                    continue
                matches_by_turn.append(
                    profile_matches(
                        registry,
                        turn["embedding"],
                        embedding_recipe=embedding_recipe,
                        allowed_ids=allowed_ids,
                    )
                )
            episode_membership = body_membership(
                registry, city_slug=canonical_city_slug, body=ep.body
            )
            decisions = self._naming_decisions(
                private_turns,
                matches_by_turn,
                cue_candidates=cue_candidates,
                roster=ep.minutes_roster,
                membership=episode_membership,
                registry=registry,
                precision_table=precision_table,
                city_slug=canonical_city_slug,
                body=ep.body or "",
                scoped_body_key=episode_body_key,
                minimum_score=minimum_score,
                min_verdicts=naming_min_verdicts,
                min_precision=naming_min_precision,
                min_member_verdicts=naming_min_member_verdicts,
            )
            # Approved *names* per cluster, not a boolean. A bare flag says only "something about
            # this cluster was approved", which `assign_turn` then applies to whichever name its
            # own best voice match picked -- so clearance for "Matt Bodine" could publish "Wrong
            # Person" whenever the voice print disagreed with the introduction that earned it.
            approved_by_cluster: dict[str, set[str]] = {}
            naming_rows = evaluation.setdefault("naming_candidates", {})
            if not isinstance(naming_rows, dict):
                naming_rows = {}
                evaluation["naming_candidates"] = naming_rows
            for decision in decisions:
                candidate = decision.candidate
                stats.quality(f"naming-{decision.reason}")
                if decision.publish:
                    approved_by_cluster.setdefault(candidate.cluster, set()).add(
                        _norm_display(candidate.display_name)
                    )
                if not decision.needs_review:
                    continue
                # Only review-bound candidates are ledgered, and they carry their own
                # `combination_key`: that field is the join that turns a human verdict back into
                # evidence about the signal combination, which is what lets the gate widen over
                # time instead of asking for the same 30 reviews in every new city.
                candidate_id = naming_candidate_id(
                    city_slug=canonical_city_slug,
                    body=ep.body,
                    episode_uid=ep.uid or ep.guid,
                    recipe=engine_recipe,
                    cluster=candidate.cluster,
                    proposed_name=candidate.display_name,
                )
                if candidate_id not in naming_rows:
                    stats.quality("naming-candidate")
                naming_rows[candidate_id] = {
                    "kind": "naming",
                    "candidate_id": candidate_id,
                    "city_slug": canonical_city_slug,
                    "body": ep.body or "",
                    "engine_recipe": engine_recipe,
                    "episode_uid": ep.uid or ep.guid,
                    "episode_title": ep.title,
                    "capture_context": capture_context,
                    "cluster": candidate.cluster,
                    "display_name": candidate.display_name,
                    "tier": candidate.tier,
                    "signals": list(candidate.signals),
                    "combination_key": candidate.combination_key,
                    "reason": decision.reason,
                    # Evidence a reviewer needs to answer "is cluster 2 Jane Doe": where this
                    # cluster speaks, and the words that proposed the name. Without them the issue
                    # asks about an opaque id and invites a judgement on name plausibility alone,
                    # which is exactly the ruling the precision table must not be trained on.
                    "turns": [
                        {"start": turn.get("start"), "end": turn.get("end")}
                        for turn in private_turns
                        if isinstance(turn, Mapping)
                        and str(turn.get("cluster")) == candidate.cluster
                    ][:5],
                    "cues": [
                        {
                            "kind": row.get("cue_kind"),
                            "text": row.get("cue_text"),
                            "start": row.get("cue_start"),
                        }
                        for row in cue_candidates
                        if str(row.get("cluster") or "") == candidate.cluster
                        and _norm_display(row.get("display_name"))
                        == _norm_display(candidate.display_name)
                    ][:3],
                }

            for cluster, names in list(approved_by_cluster.items()):
                if len(names) > 1:
                    # Diarization merged two speakers, or two signals disagree. Either way the
                    # gate cannot say which name belongs to this voice, and picking one would be
                    # a coin flip recorded as a fact.
                    stats.quality("naming-cluster-name-conflict")
                    approved_by_cluster.pop(cluster)

            changed = False
            enriched_turns = []
            for turn, matches in zip(private_turns, matches_by_turn, strict=True):
                if not isinstance(turn, dict) or not isinstance(turn.get("embedding"), list):
                    enriched_turns.append(turn)
                    continue
                from citypods.speakers import assign_turn

                enriched_turns.append(
                    assign_turn(
                        turn,
                        matches,
                        publish=True,
                        approved_names=approved_by_cluster.get(str(turn.get("cluster"))),
                        confirmed=roster_ids is not None,
                        minimum_score=minimum_score,
                    )
                )
            # `assign_turn` can only name a cluster that matched a stored voice print. Clusters
            # the gate cleared on agreeing cues alone -- the staff presenter with no profile yet,
            # which is most of them -- are named here instead, or they would stay anonymous until
            # someone hand-approved a golden reference.
            # Indexed under both the stored spelling and the canonical one, for the same reason
            # `confirmed_names` is canonicalized: a published candidate carries the official
            # spelling, so a registry entry predating a minutes spelling change would miss here
            # and the turn would lose its `speaker_id` -- and with it the speaker-page link.
            official_names = [
                str(row.get("name"))
                for row in (list(ep.minutes_roster or ()) or list(episode_membership or ()))
                if isinstance(row, Mapping) and str(row.get("name") or "").strip()
            ]
            person_ids: dict[str, str] = {}
            for ident, person in (registry.get("people") or {}).items():
                if (
                    not isinstance(person, dict)
                    or not person.get("display_name")
                    # Body-scoped: an identically-named person on another body would otherwise
                    # lend their opaque id to this attribution, pointing the speaker-page link at
                    # someone else entirely.
                    or person.get("body_key") != episode_body_key
                ):
                    continue
                stored = str(person.get("display_name"))
                person_ids.setdefault(_norm_display(stored), str(ident))
                person_ids.setdefault(
                    _norm_display(canonical_name(stored, official_names)), str(ident)
                )
            for decision in decisions:
                if not decision.publish or decision.candidate.cluster not in approved_by_cluster:
                    continue
                candidate = decision.candidate
                for index, turn in enumerate(enriched_turns):
                    if (
                        not isinstance(turn, dict)
                        or str(turn.get("cluster")) != candidate.cluster
                        or isinstance(turn.get("identity"), dict)
                    ):
                        continue
                    enriched_turns[index] = {
                        **turn,
                        "identity": cue_identity(
                            candidate.display_name,
                            signals=candidate.signals,
                            speaker_id=person_ids.get(_norm_display(candidate.display_name)),
                        ),
                    }
            for turn in enriched_turns:
                identity = turn.get("identity") if isinstance(turn, dict) else None
                if not isinstance(identity, dict) or identity.get("status") != "shadow":
                    continue
                candidate_id = shadow_candidate_id(
                    city_slug=canonical_city_slug,
                    body=ep.body,
                    episode_uid=ep.uid or ep.guid,
                    recipe=engine_recipe,
                    turn=turn,
                )
                candidate_rows = evaluation.setdefault("candidates", {})
                if not isinstance(candidate_rows, dict):
                    candidate_rows = {}
                    evaluation["candidates"] = candidate_rows
                candidate_rows[candidate_id] = {
                    "candidate_id": candidate_id,
                    "city_slug": canonical_city_slug,
                    "body": ep.body or "",
                    "engine_recipe": engine_recipe,
                    "episode_uid": ep.uid or ep.guid,
                    "episode_title": ep.title,
                    "start": turn.get("start"),
                    "end": turn.get("end"),
                    "speaker_id": identity.get("speaker_id"),
                    "display_name": identity.get("display_name"),
                    "transcript_text_hash": turn.get("transcript_text_hash"),
                    "capture_context": capture_context,
                }
            for candidate in ep.moment_pullquote_candidates or []:
                if not isinstance(candidate, dict):
                    continue
                attribution = quote_attribution(candidate, enriched_turns)
                if attribution != candidate.get("speaker_attribution"):
                    registry.setdefault("history", []).append(
                        {
                            "kind": "attribution-correction"
                            if ep.minutes_roster
                            else "attribution-projection",
                            "episode_uid": ep.uid or ep.guid,
                            "candidate_id": candidate.get("candidate_id"),
                            "prior": candidate.get("speaker_attribution"),
                            "next": attribution,
                            "observed_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    if attribution is None:
                        candidate.pop("speaker_attribution", None)
                    else:
                        candidate["speaker_attribution"] = attribution
                    changed = True
            if changed:
                # The diarization object is content-addressed solely by audio/transcript/model
                # inputs. Identity is a mutable, calibrated projection, so it belongs on the
                # durable R6 candidate ledger rather than rewriting immutable speaker bytes.
                stats.ran += 1
            # Recomputed rather than reused from the pre-loop value: the attributions this pass
            # just wrote are part of the fingerprint, so recording the stale one would re-do this
            # episode on every subsequent run and defeat the skip entirely.
            projections[ep.uid or ep.guid] = _naming_projection_fingerprint(
                ep, run_digest=run_digest
            )
        store.save_registry(registry)
        store.save_evaluation(evaluation)
        return stats


def _chapter_llm_backend(ctx):
    """Build one policy-aware chapter backend per run, cached on the shared context."""

    backend = getattr(ctx, "chapter_llm_backend", None)
    if backend is None:
        from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig

        backend = LiteLLMBackend(LLMBackendConfig.from_env(), storage=ctx.storage)
        ctx.chapter_llm_backend = backend
    return backend


def _cancel_chapter_fallbacks(ctx, stats: StageStats, states: list[dict]) -> None:
    """Cancel queued agenda or locator fallbacks and discard their matching deferred handles."""
    from citypods.compute.llm_deferred import discard_deferred

    candidates = [
        (state.get(recipe_key), state.get(ref_key))
        for state in states
        for recipe_key, ref_key in (("recipe", "job_ref"), ("locator_recipe", "locator_job_ref"))
        if isinstance(state.get(recipe_key), str) and isinstance(state.get(ref_key), str)
    ]
    # Split locator parts (GH#2651) are recorded by recipe only; resolve each to its submitted
    # handle so a provider-chapter exclusion cancels them with the single-job fallbacks.
    from citypods.compute.base import JobHandle
    from citypods.compute.llm_deferred import look_up_deferred

    for state in states:
        split = state.get("locator_split")
        recipes = split.get("part_recipes") if isinstance(split, dict) else None
        for recipe in recipes if isinstance(recipes, list) else ():
            if not isinstance(recipe, str):
                continue
            try:
                handle = look_up_deferred(ctx.storage, recipe)
            except Exception as exc:  # noqa: BLE001 -- exclusion must still prevent new work
                stats.errors.append(f"split part lookup: {exc}")
                continue
            if isinstance(handle, JobHandle) and handle.ref and handle.deferred_request is None:
                candidates.append((recipe, handle.ref))
    refs = [ref for _recipe, ref in candidates]
    cancelled_refs: set[str] = set()
    cancel = getattr(_chapter_llm_backend(ctx), "cancel_batch", None)
    if refs and callable(cancel):
        try:
            cancelled_refs = set(cancel(refs).get("cancelled", ()))
        except Exception as exc:  # noqa: BLE001 -- exclusion must still prevent new work
            stats.errors.append(f"provider chapter cancellation batch: {exc}")
    for recipe, ref in candidates:
        if ref in cancelled_refs:
            discard_deferred(ctx.storage, recipe, expected_ref=ref)


def _cancel_retired_locator_handle(ctx, stats: StageStats, handle, raw_agenda: dict) -> bool:
    """Cancel a submitted locator job whose model has left the lane; True once it is cancelled.

    The Worker checks the lane only when it admits a job, so a job queued before a model left the
    lane would otherwise keep running on that model's routes while the episode waits on it
    (review/58 WP8: DeepSeek V4.1 Flash). Only a coordinator-queued job is cancelled, with the
    same ``cancel_batch`` + ``discard_deferred`` pair the provider-chapter exclusion uses. A job
    already in flight, unknown to the Worker, or never submitted (an ingress-deferred capsule,
    which the deferred sweep retires on ``model_not_in_lane``) is left alone and the episode
    keeps waiting on it, as before.
    """
    from citypods.chapter_jobs import LOCATOR_MODELS
    from citypods.compute.llm_deferred import discard_deferred
    from citypods.compute.llm_policy import canonical_model

    model = handle.model
    recipe = raw_agenda.get("locator_recipe")
    if (
        not isinstance(model, str)
        or not model
        or handle.deferred_request is not None
        or not handle.ref
        or not isinstance(recipe, str)
        or canonical_model(model) in {canonical_model(m) for m in LOCATOR_MODELS}
    ):
        return False
    cancel = getattr(_chapter_llm_backend(ctx), "cancel_batch", None)
    if not callable(cancel):
        return False
    try:
        cancelled = set(cancel([handle.ref]).get("cancelled", ()))
    except Exception as exc:  # noqa: BLE001 -- the episode keeps waiting on its old job
        stats.errors.append(f"retired-model locator cancellation: {exc}")
        return False
    if handle.ref not in cancelled:
        return False
    return discard_deferred(ctx.storage, recipe, expected_ref=handle.ref)


def _write_chapter_json(storage, key: str, value: dict) -> str:
    """Upload a bounded generated-chapter artifact without exposing its local temp path."""

    with tempfile.TemporaryDirectory() as temp_dir:
        path = Path(temp_dir) / "chapter-artifact.json"
        path.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
        return storage.put_file(key, path, "application/json")


class AgendaChapterCandidatesStage(LLMProducerStage):
    """Extract source-grounded agenda candidates through the production LLM route."""

    name = "chapter_agenda"
    version = CHAPTER_AGENDA_PIPELINE_VERSION

    def telemetry_purposes(self, ctx):
        return ("chapter-agenda",) if ctx.storage is not None and not ctx.dry_run else ()

    def work_items(self, city, episodes, ctx):
        if not self.telemetry_purposes(ctx):
            return
        for ep in episodes:
            if ep.source_chapters or not (ep.uid or ep.guid):
                continue
            state = "ready" if episode_needs_chapter_agenda(ep) else "reused"
            uid = ep.uid or ep.guid
            reason = None
            if not (ep.links or {}).get("agenda_text_artifact_key"):
                state, reason = "blocked", _agenda_text_gap_reason(ep)
            elif not episode_needs_chapter_agenda(ep) and (
                (ep.generated_agenda_candidates or {}).get("status") == "retry_exhausted"
            ):
                state, reason = "blocked", "agenda-extraction-retry-exhausted"
            yield "chapter-agenda", uid, state
            if reason is not None:
                # Counted as a run-event quality figure, so "6,000 episodes blocked on agenda text"
                # reads as no agenda published / document rejected for <reason> / not yet fetched.
                ctx.llm_work.item("chapter-agenda", uid, producer=self.name).outcome(reason)

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods.chapter_artifacts import artifact_key
        from citypods.chapter_jobs import (
            AgendaCitationError,
            agenda_citation_retry_hint,
            build_agenda_job,
            finalize_agenda_job,
        )
        from citypods.chapter_titles import (
            AGENDA_BACKUP_MODELS,
            AGENDA_PRODUCTION_MODEL,
            AGENDA_PRODUCTION_MODELS,
            AGENDA_REUSABLE_MODELS,
        )
        from citypods.compute.base import JobHandle, JobResult
        from citypods.compute.llm import dispatch_job_batch
        from citypods.compute.llm_deferred import discard_completed_result, look_up_deferred

        stats = StageStats(self.name)
        self.census(city, episodes, ctx)
        if ctx.dry_run or ctx.storage is None:
            return stats

        materialized = _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
            work_class="chapter-agenda",
        )

        # Provider chapters are canonical.  Cancel any still-queued fallback job before clearing
        # its derived state; an in-flight attempt is deliberately allowed to settle, but cannot
        # be published because this stage records the exclusion below.  One batched cancellation
        # keeps this migration from recreating the per-episode Worker-invocation pattern v2 fixed.
        exclusions: list[tuple[Episode, dict]] = []
        for ep in materialized:
            if ep.source_chapters:
                exclusions.append((ep, dict(ep.generated_agenda_candidates or {})))
        if exclusions:
            _cancel_chapter_fallbacks(ctx, stats, [state for _ep, state in exclusions])
            for ep, _state in exclusions:
                ep.generated_agenda_candidates = {
                    "status": "not_applicable",
                    "reason": "provider_chapters",
                    "provider_chapter_count": len(ep.source_chapters),
                    "locator_status": "not_applicable",
                }
                ep.generated_chapters = []
                ep.generated_chapters_spec_hash = ""
                stats.reused += 1

        # Pass 1: validate and build every eligible episode's job without dispatching any of
        # them yet, so the whole run's jobs can be submitted in one enqueue_batch call below
        # instead of one Worker request per episode (see review/44's 2026-08-18 incident
        # retrospective -- per-job dispatch/reconcile calls were exactly the Worker-request
        # volume that incident flagged as the thing worth fixing next).
        prepared: list[tuple[Episode, str, Any, str, str, bool]] = []
        for ep in materialized:
            if ep.source_chapters:
                continue
            uid = ep.uid or ep.guid
            work = ctx.llm_work.item("chapter-agenda", uid, producer=self.name) if uid else None
            source_artifact = (ep.links or {}).get("agenda_text_artifact_key")
            if not uid or not source_artifact:
                # DIAGNOSTIC: split out the case that shouldn't be possible on paper -- agenda_text
                # already marked this episode `accepted` (so it presumably stored a document) but
                # this stage's own dependency, `links["agenda_text_artifact_key"]`, was never set.
                # A bounded sample of uids (`defer_samples`) lets a live run be cross-referenced
                # against agenda_text's `[agenda_text] artifact store result` line for the same
                # uid. Remove once root-caused; see the matching note in `_store_document`.
                if uid and (ep.agenda_text_quality or {}).get("status") == "accepted":
                    if work is not None:
                        work.defer("blocked")
                    stats.defer("missing-agenda-artifact-despite-accepted-quality", sample=uid)
                else:
                    if work is not None:
                        work.defer("blocked")
                    stats.defer("missing-agenda-artifact")
                continue

            raw_agenda = ep.generated_agenda_candidates or {}
            agenda_status = raw_agenda.get("status")
            if agenda_status in {
                "retry_exhausted",
                "retry_pending",
            } and not _agenda_retry_identity_matches(raw_agenda, source_artifact):
                # The agenda text, or the pipeline that reads it, changed since the retry state was
                # written. Its hint cites the old line count and its exhaustion judged the old
                # input, so start over.
                raw_agenda = {}
                ep.generated_agenda_candidates = {}
                agenda_status = None
            if agenda_status == "retry_exhausted":
                # The one corrective retry was spent and the response was still ungrounded. The
                # agenda text is the likelier problem now, so stop re-rolling the same extraction.
                if work is not None:
                    work.defer("blocked")
                stats.defer("agenda-repair-exhausted")
                continue
            # Retry bookkeeping must survive the pending record this stage writes next, or the
            # corrective retry could never be recognised as spent.
            carry = {
                key: raw_agenda[key]
                for key in (
                    "agenda_retry_count",
                    "agenda_retry_hint",
                    "agenda_retry_source",
                    "agenda_retry_pipeline",
                )
                if key in raw_agenda
            }
            # A completed/accepted artifact is only current -- and therefore safe to reuse without
            # redoing the extraction -- if it was produced by a CURRENTLY valid production model
            # (primary or backup: finalize_agenda_job legitimately records result.model as a
            # backup model once one completes the job, and that must not look stale just because
            # it isn't the primary) under the CURRENT pipeline version. Either changing means real
            # work: a new model to dispatch to, or (e.g. the recovery-shadow-layer wiring) new
            # post-processing behavior applied to what a model already returned. Without this
            # check, stage_is_dirty's own fingerprint (which does bake in both) makes every such
            # episode dirty, process() would reach this branch, "reuse" it anyway, and
            # _mark_stage_complete would then re-stamp it under the fresh fingerprint --
            # permanently laundering stale output as current.
            is_current_artifact = agenda_status == "not_applicable" or (
                raw_agenda.get("model") in AGENDA_REUSABLE_MODELS
                and raw_agenda.get("pipeline_version") == CHAPTER_AGENDA_PIPELINE_VERSION
            )
            if agenda_status in {"completed", "accepted", "not_applicable"} and is_current_artifact:
                if work is not None:
                    work.consumed(reused=True)
                stats.reused += 1
                continue

            # Short-circuit pending jobs: if the deferred registry already records a pending
            # handle, avoid reading the source artifact from storage and defer immediately.
            agenda_recipe = raw_agenda.get("recipe")
            if agenda_status == "pending" and isinstance(agenda_recipe, str):
                pending_model = raw_agenda.get("model")
                current_models = {*AGENDA_PRODUCTION_MODELS, *AGENDA_BACKUP_MODELS}
                if isinstance(pending_model, str) and pending_model not in current_models:
                    # This job was dispatched under a model no longer in production rotation (e.g.
                    # Mistral, now blocked by an account-tier issue) -- deferring to it forever
                    # would never pick up the current model. Retire it and fall through to a fresh
                    # build_agenda_job() dispatch below, same as an episode with no prior attempt.
                    # Membership is checked against the union of primary + backup models so a job
                    # that already legitimately escalated to a backup is left alone.
                    stale_state = {"recipe": agenda_recipe, "job_ref": raw_agenda.get("job_ref")}
                    _cancel_chapter_fallbacks(ctx, stats, [stale_state])
                    raw_agenda = {}
                    ep.generated_agenda_candidates = {}
                    agenda_status = None
                    agenda_recipe = None
                else:
                    cached = look_up_deferred(ctx.storage, agenda_recipe)
                    if isinstance(cached, JobHandle):
                        if cached.ref and cached.ref != raw_agenda.get("job_ref"):
                            raw_agenda = dict(raw_agenda)
                            raw_agenda["job_ref"] = cached.ref
                            ep.generated_agenda_candidates = raw_agenda
                        if work is not None:
                            work.defer("queued")
                        stats.defer("llm-pending")
                        continue

            raw = _read_storage_bytes(ctx.storage, source_artifact)
            if raw is None:
                # DIAGNOSTIC: a different failure mode than the one above -- the link exists but
                # the object it points at could not be read back (deleted, wrong bucket/prefix,
                # transient read error). Kept as its own reason so it doesn't get conflated with
                # "never had a link" in the aggregate breakdown.
                if work is not None:
                    work.defer("blocked")
                stats.defer("agenda-artifact-key-present-but-unreadable", sample=uid)
                continue
            agenda_text = raw.decode("utf-8", errors="replace")
            source_hash = hashlib.sha256(raw).hexdigest()
            if ctx.stop is not None and ctx.stop():
                if work is not None:
                    work.defer("stopped")
                stats.defer("stop-signal")
                continue
            try:
                job = build_agenda_job(
                    episode_uid=uid,
                    agenda_text=agenda_text,
                    agenda_source_hash=source_hash,
                    pipeline_version=CHAPTER_AGENDA_PIPELINE_VERSION,
                    retry_hint=(
                        carry["agenda_retry_hint"]
                        if isinstance(carry.get("agenda_retry_hint"), str)
                        else None
                    ),
                )
            except Exception as exc:  # noqa: BLE001 -- one malformed agenda must not abort the
                # build pass for every other episode
                if work is not None:
                    work.defer("errored")
                stats.errors.append(f"{uid}: agenda chapter extraction: {exc}")
                continue
            # As with the locator, episode metadata may lag an already-known current recipe.
            cached = look_up_deferred(ctx.storage, job.recipe_hash)
            is_new_dispatch = not (
                isinstance(cached, JobResult)
                or (isinstance(cached, JobHandle) and cached.deferred_request is None)
            )
            if is_new_dispatch and not ctx.reserve_chapter_agenda_dispatch():
                if work is not None:
                    work.defer("ingress_limited")
                stats.defer("producer-cap")
                continue
            job = work.bind(job)
            prepared.append((ep, uid, job, agenda_text, source_hash, is_new_dispatch, carry))

        if not prepared:
            return stats

        # Pass 2: one dispatch for the whole batch.
        results = dispatch_job_batch(
            _chapter_llm_backend(ctx), [job for _, _, job, _, _, _, _ in prepared]
        )

        # Pass 3: finalize each episode against its own result, same as the old per-job code.
        for (ep, uid, job, agenda_text, source_hash, is_new_dispatch, carry), result in zip(
            prepared, results, strict=True
        ):
            work = ctx.llm_work.item("chapter-agenda", uid, producer=self.name)
            if is_new_dispatch:
                ctx.settle_chapter_agenda_dispatch(dispatched=not isinstance(result, Exception))
            work.result(job, result)
            if isinstance(result, Exception):
                work.defer("errored")
                stats.errors.append(f"{uid}: agenda chapter extraction: {result}")
                continue
            if isinstance(result, JobHandle):
                ep.generated_agenda_candidates = {
                    "status": "pending",
                    "recipe": job.recipe_hash,
                    # AGENDA_PRODUCTION_MODELS (R13) now offers more than one same-priority
                    # candidate; record the model the scheduler actually reserved for this
                    # dispatch, not just the first/label candidate.
                    "model": result.model or AGENDA_PRODUCTION_MODEL,
                    "source_hash": source_hash,
                    "job_ref": result.ref,
                    **carry,
                }
                if work is not None:
                    work.defer("queued")
                stats.defer("llm-pending")
                continue
            if not isinstance(result, JobResult):
                work.defer("errored")
                stats.errors.append(f"{uid}: unexpected agenda job result")
                continue
            try:
                artifact = finalize_agenda_job(
                    result,
                    episode_uid=uid,
                    agenda_text=agenda_text,
                    agenda_source_hash=source_hash,
                    pipeline_version=CHAPTER_AGENDA_PIPELINE_VERSION,
                )
            except Exception as exc:  # noqa: BLE001 -- one malformed agenda must not abort the
                # finalize pass for every other episode
                if work is not None:
                    work.defer("errored")
                stats.errors.append(
                    f"{uid}: agenda chapter extraction model={result.model or 'unknown'}: {exc}"
                )
                # write_deferred never downgrades a completed record, and enqueue_batch serves any
                # look_up_deferred hit that is a JobResult straight back out (`cached_completed`)
                # without ever calling the LLM again -- so unless the stored "completed" record
                # for this exact (content-addressed) recipe is deleted, EVERY future submission
                # under it, no matter how many times this episode is retried or its own state
                # reset, would just replay this identical bad content forever. Discard it first.
                discard_completed_result(ctx.storage, result.recipe_hash, result)
                # A failure of the corrective job itself, whatever its kind (a malformed reply
                # included), spends the retry. Only the very first citation failure earns one;
                # anything else keeps the old clear-and-redraw behaviour below.
                spent = carry.get("agenda_retry_count", 0) >= 1
                if spent or isinstance(exc, AgendaCitationError):
                    identity = {
                        "agenda_retry_source": (ep.links or {}).get("agenda_text_artifact_key"),
                        "agenda_retry_pipeline": CHAPTER_AGENDA_PIPELINE_VERSION,
                    }
                    if spent:
                        ep.generated_agenda_candidates = {
                            "status": "retry_exhausted",
                            "agenda_retry_count": carry["agenda_retry_count"],
                            "agenda_retry_error": str(exc)[:300],
                            **identity,
                        }
                        stats.defer("agenda-repair-exhausted")
                    else:
                        ep.generated_agenda_candidates = {
                            "status": "retry_pending",
                            "agenda_retry_count": 1,
                            "agenda_retry_hint": agenda_citation_retry_hint(
                                exc, line_count=len(agenda_text.splitlines())
                            ),
                            **identity,
                        }
                        stats.defer("agenda-repair-pending")
                    continue
                # `result` is already a terminally-resolved JobResult -- re-fetching it next run
                # (Pass 1's `agenda_status == "pending"` branch, keyed on this same stored recipe)
                # would hand finalize_agenda_job the identical content and fail identically,
                # forever. Clear the episode's own pointer so the next run treats it as
                # never-attempted and builds a genuinely fresh job instead of wedging on a dead
                # recipe that can never finalize.
                ep.generated_agenda_candidates = {}
                continue
            try:
                key = artifact_key("agenda", uid, artifact.recipe)
                url = _write_chapter_json(ctx.storage, key, artifact.to_dict())
            except Exception as exc:  # noqa: BLE001 -- a storage hiccup on an already-validated
                # result must not discard a genuinely good completed record or the episode's
                # still-valid pending pointer to it; simply retry the write next run.
                if work is not None:
                    work.defer("errored")
                stats.errors.append(
                    f"{uid}: agenda chapter extraction model={result.model or 'unknown'}: {exc}"
                )
                continue
            ep.generated_agenda_candidates = {
                **artifact.to_dict(),
                "artifact_key": key,
                "artifact_url": url,
            }
            work.consumed()
            stats.ran += 1
        return stats


_PART_MARKER = re.compile(r"\(Part \d+ of \d+\)\s*$")


def _are_part_markers(chapters: Sequence[Mapping[str, Any]]) -> bool:
    return all(_PART_MARKER.search(str(ch.get("title") or "")) for ch in chapters)


def _chapter_title_rows(ep: Episode) -> tuple[list[dict], list[str]]:
    """The served chapters a title state is keyed to, and their ``chapter_id`` values.

    Provider chapters, else the stored served chapters, else our generated ones (an episode we
    chaptered ourselves): the same view the feeds publish, so a title state describes exactly the
    chapters an MP3 would carry.
    """
    from citypods.chapters import episode_public_chapters
    from citypods.tags import chapter_id

    chapters = episode_public_chapters(ep, include_generated=True, with_source_index=True)
    if not ep.source_chapters and chapters and _are_part_markers(chapters):
        # A concatenated meeting's served-only "(Part 1 of 2)" markers name no agenda item, so
        # the agenda lane never titles them: generated chapters, if any, stand in their place.
        chapters = episode_public_chapters(
            dataclasses.replace(ep, chapters=[]), include_generated=True, with_source_index=True
        )
    return chapters, [chapter_id(ep, ch, index) for index, ch in enumerate(chapters)]


def _chapter_titles_identity(ep: Episode, chapters: list[dict], ids: list[str]) -> dict:
    from citypods.provider_chapter_titles import (
        LANE_PROMPT_VERSION,
        PIPELINE_VERSION,
        chapters_hash,
    )

    return {
        "pipeline_version": PIPELINE_VERSION,
        "prompt_version": LANE_PROMPT_VERSION,
        "source_artifact": (ep.links or {}).get("agenda_text_artifact_key"),
        "chapters_hash": chapters_hash(chapters, ids),
    }


def _chapter_titles_current(state: Mapping[str, Any], identity: Mapping[str, Any]) -> bool:
    return all(state.get(key) == value for key, value in identity.items())


def _chapter_title_next_model(
    state: Mapping[str, Any], cid: str, chain: Sequence[str], *, failures_key: str = "failures"
) -> str | None:
    """The first model of the chain that has not yet failed this chapter (None: all have)."""
    tried = {
        attempt.get("model")
        for attempt in (state.get(failures_key) or {}).get(cid) or []
        if isinstance(attempt, Mapping)
    }
    return next((model for model in chain if model not in tried), None)


def _has_transcript_fallback_candidates(state: Mapping[str, Any], ids: Sequence[str]) -> bool:
    """Whether any chapter is a provider fallback or position-only title."""
    from citypods.provider_chapter_titles import POSITION_ONLY, clean_title

    titles = state.get("titles") or {}
    fallbacks = set(state.get("provider_fallbacks") or ())
    for cid in ids:
        if cid in fallbacks:
            return True
        entry = titles.get(cid)
        short = entry.get("short") if isinstance(entry, Mapping) else None
        if isinstance(short, str) and POSITION_ONLY.match(clean_title(short)):
            return True
    return False


def _transcript_backfill_due(ep: Episode, state: Mapping[str, Any], ids: Sequence[str]) -> bool:
    """Whether the episode has a transcript the transcript tier has not settled against yet and a
    chapter it could still improve (review/62 §14.30)."""
    return bool(
        ep.transcript_key
        and state.get("transcript_key") != ep.transcript_key
        and _has_transcript_fallback_candidates(state, ids)
    )


def _transcript_fallback_open(
    state: Mapping[str, Any],
    ids: Sequence[str],
    excerpts: Sequence[str],
    chain: Sequence[str],
) -> list[str]:
    """Chapters whose agenda chain ended as fallback or position-only and have a transcript."""
    from citypods.provider_chapter_titles import POSITION_ONLY, clean_title

    titles = state.get("titles") or {}
    abstained = set(state.get("abstained") or ())
    out: list[str] = []
    for cid, excerpt in zip(ids, excerpts, strict=True):
        if not excerpt:
            continue
        entry = titles.get(cid)
        short = entry.get("short") if isinstance(entry, Mapping) else None
        is_pos_only = isinstance(short, str) and bool(POSITION_ONLY.match(clean_title(short)))
        agenda_done = (
            cid not in titles
            and cid not in abstained
            and _chapter_title_next_model(state, cid, chain) is None
        )
        if not (is_pos_only or agenda_done):
            continue
        if (
            _chapter_title_next_model(state, cid, chain, failures_key="transcript_failures")
            is not None
        ):
            out.append(cid)
    return out


def _chapter_title_entry_is_current(entry: Mapping[str, Any], chain: Sequence[str]) -> bool:
    """Whether a stored pending entry's model is still one of the lane's models.

    The Worker checks the lane only when it admits a job, so a handle queued before a model left
    the lane is never rejected: it just sits there. Settling needs an empty ``pending``, and this
    stage resubmits a stored recipe instead of re-planning it, so without this check the episode
    waits on that model forever (the failure chapter-agenda and chapter-locator already retire).
    """
    from citypods.compute.llm_policy import canonical_model

    model = entry.get("model")
    return isinstance(model, str) and canonical_model(model) in {
        canonical_model(current) for current in chain
    }


def _chapter_titles_open(state: Mapping[str, Any], ids: Sequence[str], chain) -> list[str]:
    """Chapters with neither a title nor an abstention that a model is still left to try."""
    titles = state.get("titles") or {}
    abstained = set(state.get("abstained") or ())
    return [
        cid
        for cid in ids
        if cid not in titles
        and cid not in abstained
        and _chapter_title_next_model(state, cid, chain) is not None
    ]


def has_titleable_chapters(ep: Episode) -> bool:
    """Any chapter source the title lane covers: provider, served, or our generated chapters."""
    if ep.source_chapters or ep.generated_chapters:
        return True
    return bool(ep.chapters) and not _are_part_markers(ep.chapters)


def episode_needs_chapter_titles(ep: Episode, *, transcript_fallback: bool = False) -> bool:
    """Chaptered episode with an agenda whose titles are missing, stale or in flight."""
    if not has_titleable_chapters(ep) or not (ep.links or {}).get("agenda_text_artifact_key"):
        return False
    chapters, ids = _chapter_title_rows(ep)
    if not chapters:
        return False
    from citypods.provider_chapter_titles import LOCATOR_VERSION

    state = ep.provider_chapter_titles or {}
    if not _chapter_titles_current(state, _chapter_titles_identity(ep, chapters, ids)):
        return True
    # A newer locator reopens what the old one left untitled (review/62 §14.29).
    if state.get("status") != "completed" or state.get("locator_version") != LOCATOR_VERSION:
        return True
    # A transcript the tier has not used yet reopens a meeting with fallback / position-only
    # chapters (review/62 §14.30), only while the tier is on.
    return transcript_fallback and _transcript_backfill_due(ep, state, ids)


def _is_chapter_title_model_failure(error: Exception) -> bool:
    """A failure of the model's own answer, which moves the chapters to the next model.

    Anything else (transport, storage, a lost handle) is transient: the same job is retried on a
    later pass, so an outage never spends a model of the chain.
    """
    from citypods.compute.llm import (
        LLMDispatchMissingError,
        LLMDispatchRejectedError,
        LLMDispatchTerminalError,
        LLMStructuredOutputError,
    )

    if isinstance(error, LLMDispatchMissingError):
        return False
    return isinstance(
        error, LLMDispatchTerminalError | LLMStructuredOutputError | LLMDispatchRejectedError
    )


# Meetings per pass of the chapter-titles stage between mid-run checkpoints.
CHAPTER_TITLES_CHUNK = 200


CHAPTER_TITLES_PREFETCH_WORKERS = 8
CHAPTER_TITLES_PREFETCH_AHEAD = 24


class _ChapterTitlesPrefetch:
    """Reads the next meetings' agendas and pending records on a small thread pool.

    The stage's cost is mostly waiting on storage, one object at a time. This keeps a bounded
    window of meetings ahead of the loop in flight. It only reads, never writes an episode, and
    a failed read is left for the loop to repeat itself so errors surface where they did before.
    Nothing is read once the dispatch cap is spent: those meetings are skipped unread.
    """

    def __init__(self, ctx: StageContext) -> None:
        self._ctx = ctx
        self._pool = ThreadPoolExecutor(
            max_workers=CHAPTER_TITLES_PREFETCH_WORKERS, thread_name_prefix="chapter-titles-read"
        )
        self._futures: dict[str, Future] = {}
        self._queue: list[Episode] = []
        self._pos: dict[str, int] = {}
        self._next = 0

    def start(self, episodes: list[Episode]) -> None:
        # Reads left over from the previous chunk (a meeting that needed no agenda) are dropped.
        for future in self._futures.values():
            future.cancel()
        self._futures.clear()
        self._queue = [
            ep
            for ep in episodes
            if (ep.uid or ep.guid)
            and (ep.links or {}).get("agenda_text_artifact_key")
            and episode_needs_chapter_titles(
                ep, transcript_fallback=self._ctx.chapter_titles_transcript_fallback
            )
        ]
        self._next = 0
        self._pos = {(ep.uid or ep.guid): i for i, ep in enumerate(self._queue)}
        self._fill()

    def reached(self, uid: str) -> None:
        """The loop is at ``uid``: forget reads for meetings it has passed, keep the window full."""
        here = self._pos.get(uid)
        if here is not None:
            for stale in [u for u in self._futures if self._pos[u] < here]:
                del self._futures[stale]
        self._fill()

    def _closed(self) -> bool:
        return self._ctx.chapter_titles_dispatch_exhausted.is_set()

    def _fill(self) -> None:
        while len(self._futures) < CHAPTER_TITLES_PREFETCH_AHEAD and self._next < len(self._queue):
            ep = self._queue[self._next]
            self._next += 1
            uid = ep.uid or ep.guid
            if not (ep.provider_chapter_titles or {}).get("pending") and self._closed():
                continue
            self._futures[uid] = self._pool.submit(self._read, ep)

    def _read(self, ep: Episode) -> tuple[bytes | None, dict[str, Any]]:
        from citypods.compute.llm_deferred import look_up_deferred

        storage = self._ctx.storage
        records: dict[str, Any] = {}
        for entry in (ep.provider_chapter_titles or {}).get("pending") or []:
            recipe = entry.get("recipe") if isinstance(entry, dict) else None
            if recipe:
                records[recipe] = look_up_deferred(storage, recipe)
        key = (ep.links or {}).get("agenda_text_artifact_key")
        return _read_storage_bytes(storage, key), records

    def _take(self, uid: str) -> tuple[bytes | None, dict[str, Any]] | None:
        future = self._futures.pop(uid, None)
        self._fill()
        if future is None:
            return None
        try:
            return future.result()
        except Exception:  # noqa: BLE001 -- the loop repeats the read and reports its own error
            return None

    def lookup(self, uid: str, recipe: str):
        from citypods.compute.llm_deferred import look_up_deferred

        # Peek, do not pop: the agenda for this meeting is read right after its records.
        future = self._futures.get(uid)
        if future is not None:
            try:
                records = future.result()[1]
            except Exception:  # noqa: BLE001
                records = {}
            if recipe in records:
                return records[recipe]
        return look_up_deferred(self._ctx.storage, recipe)

    def agenda(self, uid: str, key: str | None) -> bytes | None:
        taken = self._take(uid)
        if taken is not None and taken[0] is not None:
            return taken[0]
        return _read_storage_bytes(self._ctx.storage, key)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


class ProviderChapterTitlesStage(LLMProducerStage):
    """Agenda-grounded display titles for provider chapters (review/62 §12, GH#2859).

    Provider chapters stay canonical: this writes only ``ep.provider_chapter_titles``, which the
    feed chapters JSON and meeting page project behind ``reference_chapter_overlays_enabled``;
    audio never embeds it. Each job titles up to ten chapters of one meeting from their item
    windows (window-first, review/62 §14.15) and is pinned to one model of the ``chapter-titles``
    lane. A chapter whose answer fails is asked again of the next model, and keeps its provider
    title only when every model has failed it.
    """

    name = "chapter_titles"
    version = "1"

    def telemetry_purposes(self, ctx):
        enabled = ctx.provider_chapter_titles_enabled and ctx.storage is not None
        return ("chapter-titles",) if enabled and not ctx.dry_run else ()

    def work_items(self, city, episodes, ctx):
        if not self.telemetry_purposes(ctx):
            return
        for ep in episodes:
            uid = ep.uid or ep.guid
            if not has_titleable_chapters(ep) or not uid:
                continue
            if not (ep.links or {}).get("agenda_text_artifact_key"):
                yield "chapter-titles", uid, "blocked"
                continue
            ready = episode_needs_chapter_titles(
                ep, transcript_fallback=ctx.chapter_titles_transcript_fallback
            )
            yield "chapter-titles", uid, "ready" if ready else "reused"

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods.provider_chapter_titles import chain_models

        stats = StageStats(self.name)
        self.census(city, episodes, ctx)
        if not self.telemetry_purposes(ctx):
            return stats
        chain = chain_models()
        materialized = sorted(
            _materialize_set(
                episodes,
                city.full_artifact_episodes,
                feed_visible_per_body=city.max_episodes,
                policy=ctx.backlog_policy,
                city_slug=city.slug,
                work_class="chapter-titles",
            ),
            # Newest meetings first (review/62 §9): they are the ones people open.
            key=lambda e: e.published,
            reverse=True,
        )

        # A source can hold thousands of meetings, and a killed run keeps only what it persisted:
        # work in chunks, newest first, and let the run checkpoint between them. Once the stop
        # signal is up the remaining chunks wait for the next run (deferred, not failed).
        prefetch = _ChapterTitlesPrefetch(ctx)
        try:
            for start in range(0, len(materialized), CHAPTER_TITLES_CHUNK):
                if start and ctx.stop is not None and ctx.stop():
                    stats.defer("stop-signal", len(materialized) - start)
                    break
                self._process_chunk(
                    materialized[start : start + CHAPTER_TITLES_CHUNK],
                    ctx,
                    stats,
                    chain,
                    prefetch,
                )
                if ctx.progress is not None:
                    ctx.progress()
        finally:
            prefetch.close()
        return stats

    def _process_chunk(
        self,
        materialized: list[Episode],
        ctx: StageContext,
        stats: StageStats,
        chain,
        prefetch: _ChapterTitlesPrefetch | None = None,
    ) -> None:
        from citypods.chapter_title_transcript import (
            build_transcript_title_job,
            chapter_transcript_windows,
            finalize_transcript_titles,
            pack_transcript_jobs,
        )
        from citypods.compute.base import JobHandle, JobResult
        from citypods.compute.llm import dispatch_job_batch
        from citypods.compute.llm_deferred import look_up_deferred
        from citypods.provider_chapter_titles import (
            CHAPTERS_PER_JOB,
            LOCATOR_VERSION,
            build_bundle_job,
            build_title_job,
            bundle_prompt_chars,
            finalize_titles,
            job_models,
            parse_answers,
            reopen_for_locator,
            unbundle_answers,
        )

        # Pass 1: per episode, the jobs this pass submits -- every pending job whose handle is no
        # longer pending (resubmitting the same recipe returns its stored result), plus new jobs
        # for open chapters, grouped by each chapter's next model.
        prepared: list[tuple[Episode, dict, dict, Any, bool]] = []
        context: dict[int, tuple[str, list[dict], list[str]]] = {}
        transcript_context: dict[int, tuple[list[str], str]] = {}
        pass1_held_episodes: set[int] = set()
        # Stored answers to bundled jobs (review/62 §14.21), applied in pass 3 without a dispatch.
        stored_bundles: list[tuple[Episode, dict, Any]] = []
        if prefetch is not None:
            prefetch.start(materialized)
        for ep in materialized:
            uid = ep.uid or ep.guid
            if not uid or not episode_needs_chapter_titles(
                ep, transcript_fallback=ctx.chapter_titles_transcript_fallback
            ):
                continue
            work = ctx.llm_work.item("chapter-titles", uid, producer=self.name)
            if prefetch is not None:
                prefetch.reached(uid)
            # Once the cap is spent, a meeting with no pending job can only be held back: skip its
            # agenda read and job build. A pending job still takes the full path below, so its
            # stored answer is applied. (The stop signal does not skip: a stored answer for a job
            # no saved state names is still applied during wrap-up.)
            if (
                not (ep.provider_chapter_titles or {}).get("pending")
                and ctx.chapter_titles_dispatch_exhausted.is_set()
            ):
                work.defer("ingress_limited")
                stats.defer("producer-cap")
                continue
            chapters, ids = _chapter_title_rows(ep)
            identity = _chapter_titles_identity(ep, chapters, ids)
            state = dict(ep.provider_chapter_titles or {})
            if not _chapter_titles_current(state, identity):
                if state.get("pending"):
                    _cancel_chapter_title_jobs(ctx, stats, list(state["pending"]))
                state = {**identity, "titles": {}, "abstained": [], "failures": {}, "pending": []}
            state, reopened = reopen_for_locator(state, ids)
            if reopened:
                stats.quality("reopened-by-locator", len(reopened))
            pending = [p for p in state.get("pending") or [] if isinstance(p, dict)]
            stale = [
                p
                for p in pending
                if not _chapter_title_entry_is_current(p, chain)
                or (p.get("tier") == "transcript" and not ctx.chapter_titles_transcript_fallback)
                # Queued before transcript jobs named their fallback models.
                or (
                    p.get("tier") == "transcript"
                    and len(job_models(str(p.get("model")))) > 1
                    and not p.get("fallback")
                )
            ]
            if stale:
                # Retire a pending job whose model has left the lane: cancel its queued handle,
                # discard the client record, and drop the entry so its chapters are asked again
                # of the current chain instead of waiting on a model that can no longer answer.
                _cancel_chapter_title_jobs(ctx, stats, stale)
                stats.defer("retired-model")
                retired_recipes = {p.get("recipe") for p in stale}
                pending = [p for p in pending if p.get("recipe") not in retired_recipes]
                # Settlement reads the episode's own list: leaving the retired entries there would
                # report a pending job that no longer exists and never complete the episode.
                state["pending"] = pending
            in_flight: list[dict] = []
            resubmit: list[dict] = []
            lost: list[dict] = []
            for entry in pending:
                cached = (
                    prefetch.lookup(uid, entry["recipe"])
                    if prefetch is not None
                    else look_up_deferred(ctx.storage, entry["recipe"])
                )
                if entry.get("bundle"):
                    # A bundled job names other meetings, so this episode cannot rebuild it. A
                    # stored answer is applied as it stands; a record that is gone is dropped and
                    # its chapters are asked again.
                    if isinstance(cached, JobResult):
                        stored_bundles.append((ep, entry, cached))
                    elif isinstance(cached, JobHandle):
                        in_flight.append(entry)
                    else:
                        lost.append(entry)
                        stats.defer("bundle-lost")
                    continue
                (in_flight if isinstance(cached, JobHandle) else resubmit).append(entry)
            mine = [b for b in stored_bundles if b[0] is ep]
            if lost:
                pending = [p for p in pending if p not in lost]
                state["pending"] = pending
            held = {cid for entry in pending for cid in entry.get("ids") or ()}
            fresh = [cid for cid in _chapter_titles_open(state, ids, chain) if cid not in held]
            tx_on = ctx.chapter_titles_transcript_fallback
            tx_pending = tx_on and any(e.get("tier") == "transcript" for e in pending)
            tx_backfill = tx_on and _transcript_backfill_due(ep, state, ids)
            if not resubmit and not fresh and not mine and not tx_pending and not tx_backfill:
                ep.provider_chapter_titles = _settle_chapter_titles(state, ids, chain)
                if in_flight:
                    work.defer("queued")
                    stats.defer("llm-pending")
                else:
                    work.consumed()
                    stats.ran += 1
                continue
            raw = (
                prefetch.agenda(uid, identity["source_artifact"])
                if prefetch is not None
                else _read_storage_bytes(ctx.storage, identity["source_artifact"])
            )
            if raw is None:
                # Its stored bundle answers cannot be applied without the agenda: they stay
                # pending and are tried again once the artifact reads.
                stored_bundles[:] = [b for b in stored_bundles if b[0] is not ep]
                work.defer("blocked")
                stats.defer("agenda-artifact-key-present-but-unreadable", sample=uid)
                continue
            source_hash = hashlib.sha256(raw).hexdigest()
            if state.get("source_hash") not in {None, source_hash}:
                # Same key, new bytes: nothing already answered describes this agenda.
                _cancel_chapter_title_jobs(ctx, stats, pending)
                state = {
                    **identity,
                    "titles": {},
                    "abstained": [],
                    "failures": {},
                    "pending": [],
                    "locator_version": LOCATOR_VERSION,
                }
                in_flight, resubmit = [], []
                stored_bundles[:] = [b for b in stored_bundles if b[0] is not ep]
                mine = []
                fresh = _chapter_titles_open(state, ids, chain)
            state["source_hash"] = source_hash
            # A resubmitted job leaves `pending` only once its result is applied in pass 3, so a
            # cap or stop before it is sent keeps its exact recipe (and stored result) for later.
            state["pending"] = in_flight + resubmit + [entry for _ep, entry, _r in mine]
            ep.provider_chapter_titles = state
            agenda_text = raw.decode("utf-8", errors="replace")
            context[id(ep)] = (agenda_text, chapters, ids)
            index_of = {cid: index for index, cid in enumerate(ids)}
            excerpts: list[str] | None = None
            tx_hash = ""
            tx_needed = bool(
                tx_on
                and ep.transcript_key
                and (
                    tx_pending
                    or (
                        state.get("transcript_key") != ep.transcript_key
                        and (not _chapter_titles_open(state, ids, chain) or tx_backfill)
                    )
                )
            )
            if tx_needed:
                tx_bytes = _read_storage_bytes(ctx.storage, ep.transcript_key)
                if tx_bytes is None:
                    if not resubmit and not fresh and not mine:
                        work.defer("blocked")
                        stats.defer("transcript-key-present-but-unreadable", sample=uid)
                        continue
                else:
                    # Failures belong to the transcript they were made against. ``transcript_key``
                    # is only the key the tier last *settled* on, so comparing with it would wipe
                    # a new transcript's failures on every pass until it settles, and the chain
                    # would retry its first model forever instead of advancing.
                    if state.get("transcript_failures_key") != ep.transcript_key:
                        state["transcript_failures"] = {}
                        state["transcript_failures_key"] = ep.transcript_key
                    excerpts = chapter_transcript_windows(
                        chapters, tx_bytes, ep.transcript_format or "vtt"
                    )
                    tx_hash = hashlib.sha256(tx_bytes).hexdigest()
                    transcript_context[id(ep)] = (excerpts, tx_hash)
            tx_fresh = (
                [
                    cid
                    for cid in _transcript_fallback_open(state, ids, excerpts, chain)
                    if cid not in held
                ]
                if excerpts is not None
                else []
            )
            if (
                not resubmit
                and not fresh
                and not mine
                and not tx_fresh
                and excerpts is not None
                and not in_flight
            ):
                ep.provider_chapter_titles = _settle_chapter_titles(
                    state, ids, chain, transcript_key=ep.transcript_key
                )
                work.consumed()
                stats.ran += 1
                continue
            groups: list[tuple[str, list[str], str | None, str | None]] = [
                (entry["model"], list(entry["ids"]), entry["recipe"], entry.get("tier"))
                for entry in resubmit
            ]
            by_model: dict[str, list[str]] = {}
            for cid in fresh:
                by_model.setdefault(_chapter_title_next_model(state, cid, chain), []).append(cid)
            for model, cids in by_model.items():
                groups += [
                    (model, cids[i : i + CHAPTERS_PER_JOB], None, None)
                    for i in range(0, len(cids), CHAPTERS_PER_JOB)
                ]
            tx_by_model: dict[str, list[str]] = {}
            for cid in tx_fresh:
                tx_model = _chapter_title_next_model(
                    state, cid, chain, failures_key="transcript_failures"
                )
                if tx_model is not None:
                    tx_by_model.setdefault(tx_model, []).append(cid)
            tx_chars = {cid: len(excerpts[index_of[cid]]) for cid in tx_fresh} if excerpts else {}
            for model, cids in tx_by_model.items():
                groups += [
                    (model, job_ids, None, "transcript")
                    for job_ids in pack_transcript_jobs(
                        cids, tx_chars, max_chapters=CHAPTERS_PER_JOB
                    )
                ]
            held_back: str | None = None
            for model, cids, stored_recipe, tier in groups:
                rows = [(cid, index_of[cid]) for cid in cids if cid in index_of]
                if not rows:
                    continue
                try:
                    if tier == "transcript":
                        if excerpts is None:
                            continue
                        job = build_transcript_title_job(
                            episode_uid=uid,
                            body=ep.body or "",
                            published=ep.published.isoformat(),
                            transcript_source_hash=tx_hash,
                            chapters=chapters,
                            excerpts=excerpts,
                            rows=rows,
                            model=model,
                        )
                    else:
                        job = build_title_job(
                            episode_uid=uid,
                            body=ep.body or "",
                            published=ep.published.isoformat(),
                            agenda_text=agenda_text,
                            agenda_source_hash=source_hash,
                            chapters=chapters,
                            rows=rows,
                            model=model,
                        )
                except Exception as exc:  # noqa: BLE001 -- one bad episode must not stop the pass
                    work.defer("errored")
                    stats.errors.append(f"{uid}: chapter titles: {exc}")
                    break
                if stored_recipe is not None and stored_recipe != job.recipe_hash:
                    # The prompt inputs moved (e.g. a corrected body label): the stored recipe
                    # can never be resubmitted, so retire it rather than leave it pending.
                    state["pending"] = [
                        p for p in state["pending"] if p.get("recipe") != stored_recipe
                    ]
                cached = look_up_deferred(ctx.storage, job.recipe_hash)
                is_new = not (
                    isinstance(cached, JobResult)
                    or (isinstance(cached, JobHandle) and cached.deferred_request is None)
                )
                # The stop signal and an already-spent cap gate new work before bundling; the
                # actual per-dispatch reservation runs after bundling so one Worker request costs
                # one slot of max_dispatches_per_run instead of one slot per bundled meeting.
                if is_new and ctx.stop is not None and ctx.stop():
                    held_back = held_back or "stopped"
                    continue
                if is_new and ctx.chapter_titles_dispatch_capped():
                    held_back = held_back or "ingress_limited"
                    continue
                group: dict[str, Any] = {
                    "recipe": job.recipe_hash,
                    "model": model,
                    "ids": [c for c, _ in rows],
                }
                if tier:
                    group["tier"] = tier
                    if len(job_models(model)) > 1:
                        group["fallback"] = True
                prepared.append((ep, state, group, work.bind(job), is_new))
            if held_back is not None:
                pass1_held_episodes.add(id(ep))
                work.defer(held_back)
                stats.defer("stop-signal" if held_back == "stopped" else "producer-cap")

        if not prepared and not stored_bundles:
            return

        # Pass 1b (review/62 §14.21): pack several meetings' new jobs for one model into one
        # request. A unit is the (episode, state, group, job, is_new) members one request answers.
        units: list[tuple[list[tuple[Episode, dict, dict, Any, bool]], Any]] = [
            ([p], p[3]) for p in prepared
        ]
        bundled_superseded: dict[int, list[tuple[dict, str]]] = {}
        if ctx.chapter_titles_bundle_meetings:
            units = _bundle_chapter_title_units(
                prepared,
                context,
                build_bundle_job=build_bundle_job,
                prompt_chars=bundle_prompt_chars,
                bind=lambda ep, job: ctx.llm_work.item(
                    "chapter-titles", ep.uid or ep.guid, producer=self.name
                ).bind(job),
                stats=stats,
                superseded=bundled_superseded,
            )

        # Preserve newest-first priority across models when bundles pack by model before admission.
        if ctx.chapter_titles_bundle_meetings and len(units) > 1:
            prep_order = {
                (id(ep), group["model"], tuple(group["ids"]), group.get("tier")): idx
                for idx, (ep, _state, group, _job, _is_new) in enumerate(prepared)
            }
            units.sort(
                key=lambda u: min(
                    prep_order[(id(ep), group["model"], tuple(group["ids"]), group.get("tier"))]
                    for ep, _state, group, _job, _is_new in u[0]
                )
            )

        # Meter max_dispatches_per_run on actual Worker requests (units), not pre-bundle meetings.
        admitted_units: list[tuple[list[tuple[Episode, dict, dict, Any, bool]], Any, bool]] = []
        held_episodes: set[int] = set()
        for members, unit_job in units:
            unit_is_new = any(is_new for *_rest, is_new in members)
            if unit_is_new and not ctx.reserve_chapter_titles_dispatch():
                for ep, _state, _group, _job, is_new in members:
                    if is_new and id(ep) not in pass1_held_episodes and id(ep) not in held_episodes:
                        held_episodes.add(id(ep))
                        work = ctx.llm_work.item(
                            "chapter-titles", ep.uid or ep.guid, producer=self.name
                        )
                        work.defer("ingress_limited")
                        stats.defer("producer-cap")
                continue
            retired = bundled_superseded.pop(id(members), None)
            if retired is not None:
                for state, old_recipe in retired:
                    state["pending"] = [
                        p for p in state["pending"] if p.get("recipe") != old_recipe
                    ]
                stats.quality("bundled-jobs", 1)
                stats.quality("bundled-meetings", len(members))
            admitted_units.append((members, unit_job, unit_is_new))

        # Pass 2: one dispatch for the whole batch.
        try:
            results = (
                dispatch_job_batch(_chapter_llm_backend(ctx), [u[1] for u in admitted_units])
                if admitted_units
                else []
            )
        except Exception:
            # Nothing was admitted: release this run's reservations before the stage fails.
            for _members, _unit_job, unit_is_new in admitted_units:
                if unit_is_new:
                    ctx.settle_chapter_titles_dispatch(dispatched=False)
            raise

        # Pass 3: apply each job's answers to its episode's state.
        touched: dict[int, Episode] = {}
        applied: list[tuple[Episode, dict, dict, Any, Any]] = []
        for (members, _unit_job, unit_is_new), result in zip(admitted_units, results, strict=True):
            if unit_is_new:
                ctx.settle_chapter_titles_dispatch(dispatched=not isinstance(result, Exception))
            for ep, state, group, job, _is_new in members:
                applied.append((ep, state, group, job, result))
        for ep, entry, stored_result in stored_bundles:
            applied.append(
                (
                    ep,
                    ep.provider_chapter_titles,
                    {k: v for k, v in entry.items() if k != "job_ref"},
                    SimpleNamespace(recipe_hash=entry["recipe"]),
                    stored_result,
                )
            )
        valid = ValidItems()
        for ep, state, group, job, result in applied:
            uid = ep.uid or ep.guid
            work = ctx.llm_work.item("chapter-titles", uid, producer=self.name)
            work.result(job, result)
            touched[id(ep)] = ep
            agenda_text, chapters, ids = context[id(ep)]
            model = group["model"]
            state["pending"] = [p for p in state["pending"] if p.get("recipe") != group["recipe"]]
            if isinstance(result, JobHandle):
                state["pending"].append({**group, "job_ref": result.ref})
                continue
            failure: list[str] | None = None
            answers: dict = {}
            if isinstance(result, Exception):
                if not _is_chapter_title_model_failure(result):
                    # Transient: keep the job pending so a later pass submits it again.
                    state["pending"].append({**group, "job_ref": None})
                    stats.errors.append(f"{uid}: chapter titles model={model}: {result}")
                    continue
                failure = [type(result).__name__]
            elif isinstance(result, JobResult):
                try:
                    answers = parse_answers(result.output)
                    if group.get("bundle"):
                        answers = unbundle_answers(answers, uid)
                except Exception as exc:  # noqa: BLE001 -- an unparseable reply is the model's
                    failure = [f"unparseable: {type(exc).__name__}"]
            else:
                failure = ["unexpected-result"]
            index_of = {cid: index for index, cid in enumerate(ids)}
            rows = [(cid, index_of[cid]) for cid in group["ids"] if cid in index_of]
            rejected: dict[str, dict] = {}
            is_tx_tier = group.get("tier") == "transcript"
            if failure is None:
                if is_tx_tier:
                    excerpts = transcript_context[id(ep)][0]
                    accepted, failed = finalize_transcript_titles(
                        answers,
                        chapters=chapters,
                        excerpts=excerpts,
                        rows=rows,
                        model=model,
                        route_id=getattr(result, "route_id", None),
                        recipe=group["recipe"],
                        rejected=rejected,
                    )
                    abstained = []
                else:
                    accepted, abstained, failed = finalize_titles(
                        answers,
                        agenda_text=agenda_text,
                        chapters=chapters,
                        rows=rows,
                        model=model,
                        route_id=getattr(result, "route_id", None),
                        recipe=group["recipe"],
                        rejected=rejected,
                    )
            else:
                accepted, abstained, failed = {}, [], {cid: failure for cid, _ in rows}
            if isinstance(result, JobResult):
                valid.add(group["recipe"], uid, len(accepted), abstained=len(abstained))
            # A fallback model may have answered (provider_chapter_titles.job_models). Titles
            # name who wrote them; failures keep the job's model, so the chain still advances.
            answered_by = getattr(result, "model", None)
            if answered_by:
                for title in accepted.values():
                    title["model"] = answered_by
            state.setdefault("titles", {}).update(accepted)
            if not is_tx_tier:
                state["abstained"] = sorted({*(state.get("abstained") or ()), *abstained})
            failures = state.setdefault("transcript_failures" if is_tx_tier else "failures", {})
            for cid, reasons in failed.items():
                attempt: dict[str, Any] = {"model": model, "reasons": reasons}
                if cid in rejected:
                    # Never served (review/62 §14.27): kept so fallbacks can be studied.
                    attempt["answer"] = rejected[cid]
                failures.setdefault(cid, []).append(attempt)
            for reason in sorted({r for reasons in failed.values() for r in reasons}):
                stats.quality(f"rejected:{reason}")
            stats.quality("accepted", len(accepted))
        valid.write(ctx.storage)

        for ep in touched.values():
            _agenda, _chapters, ids = context[id(ep)]
            cur_state = ep.provider_chapter_titles
            settled_tx_key: str | None = None
            if (
                ep.transcript_key
                and id(ep) in transcript_context
                and not cur_state.get("pending")
                and not _chapter_titles_open(cur_state, ids, chain)
                and not _transcript_fallback_open(
                    cur_state, ids, transcript_context[id(ep)][0], chain
                )
            ):
                settled_tx_key = ep.transcript_key
            state = _settle_chapter_titles(cur_state, ids, chain, transcript_key=settled_tx_key)
            ep.provider_chapter_titles = state
            work = ctx.llm_work.item("chapter-titles", ep.uid or ep.guid, producer=self.name)
            if state["status"] == "completed":
                work.consumed()
                stats.ran += 1
            else:
                work.defer("queued")
                stats.defer("llm-pending")


def _bundle_chapter_title_units(
    prepared,
    context,
    *,
    build_bundle_job,
    prompt_chars,
    bind,
    stats,
    superseded: dict[int, list[tuple[dict, str]]] | None = None,
):
    """Pack new title jobs of several meetings, per model, into one request each (review/62 §14.21).

    ``prepared`` holds ``(episode, state, group, job, is_new)``. Only a new job is packed: one
    whose answer is already stored is applied as it stands. A meeting appears once per bundle, a
    bundle of one stays the job it was, and the packing bounds are those of
    ``chapter_title_window.pack_bundles``. Returns ``(members, job)`` units in the original order.
    """
    from citypods.chapter_title_window import pack_bundles

    units: list[tuple[list, Any]] = []
    by_model: dict[str, list] = {}
    for item in prepared:
        if item[4] and item[2].get("tier") != "transcript":
            by_model.setdefault(item[2]["model"], []).append(item)
        else:
            units.append(([item], item[3]))
    for model, items in by_model.items():
        # One group per meeting per bundle: a long meeting's later groups wait for the next pass
        # of the packer rather than repeat its section of the prompt.
        buckets: list[list] = []
        for item in items:
            for bucket in buckets:
                if all(other[0] is not item[0] for other in bucket):
                    bucket.append(item)
                    break
            else:
                buckets.append([item])
        for bucket in buckets:
            members = []
            for ep, state, group, _job, _is_new in bucket:
                agenda_text, chapters, ids = context[id(ep)]
                index_of = {cid: index for index, cid in enumerate(ids)}
                members.append(
                    {
                        "uid": ep.uid or ep.guid,
                        "body": ep.body or "",
                        "published": ep.published.isoformat(),
                        "agenda_text": agenda_text,
                        "agenda_source_hash": state["source_hash"],
                        "chapters": chapters,
                        "rows": [(cid, index_of[cid]) for cid in group["ids"] if cid in index_of],
                    }
                )
            sizes = [(len(m["rows"]), prompt_chars(m)) for m in members]
            for picked in pack_bundles(sizes):
                chosen = [bucket[i] for i in picked]
                if len(chosen) == 1:
                    units.append(([chosen[0]], chosen[0][3]))
                    continue
                job = build_bundle_job([members[i] for i in picked], model=model)
                members_out = []
                retired = []
                for ep, state, group, _job, is_new in chosen:
                    # The meeting's own job is replaced by the bundle: retire its pending entry so
                    # the bundle's outcome is the only one left to settle. Defer mutation until
                    # the bundle passes the dispatch cap when `superseded` is provided.
                    if superseded is None:
                        state["pending"] = [
                            p for p in state["pending"] if p.get("recipe") != group["recipe"]
                        ]
                    else:
                        retired.append((state, group["recipe"]))
                    members_out.append(
                        (
                            ep,
                            state,
                            {**group, "recipe": job.recipe_hash, "bundle": True},
                            job,
                            is_new,
                        )
                    )
                # The request is tracked under its first meeting's work item.
                units.append((members_out, bind(chosen[0][0], job)))
                if superseded is None:
                    stats.quality("bundled-jobs", 1)
                    stats.quality("bundled-meetings", len(chosen))
                else:
                    superseded[id(members_out)] = retired
    return units


def _cancel_chapter_title_jobs(ctx, stats, entries: list[dict]) -> None:
    """Cancel queued title jobs this meeting no longer needs.

    A bundled job (review/62 §14.21) is shared: other meetings still wait on its answer, so one
    meeting going stale only drops its own pending entry (the caller does) and leaves the job.
    """
    _cancel_chapter_fallbacks(ctx, stats, [e for e in entries if not e.get("bundle")])


def _settle_chapter_titles(
    state: Mapping[str, Any],
    ids: Sequence[str],
    chain,
    *,
    transcript_key: str | None = None,
) -> dict:
    """Mark the state completed once no job is pending and no chapter has a model left to try.

    ``provider_fallbacks`` lists the chapters every model failed: they keep the provider title.
    """
    out = dict(state)
    titles = out.get("titles") or {}
    abstained = set(out.get("abstained") or ())
    done = not out.get("pending") and not _chapter_titles_open(out, ids, chain)
    out["status"] = "completed" if done else "pending"
    if transcript_key is not None and done:
        out["transcript_key"] = transcript_key
    out["provider_fallbacks"] = [
        cid
        for cid in ids
        if cid not in titles
        and cid not in abstained
        and _chapter_title_next_model(out, cid, chain) is None
    ]
    return out


class ChapterBoundaryLocatorStage(LLMProducerStage):
    """Locate agenda candidates in the complete timed transcript."""

    name = "chapter_locator"
    version = CHAPTER_LOCATOR_PIPELINE_VERSION

    def telemetry_purposes(self, ctx):
        return ("chapter-locator",) if ctx.storage is not None and not ctx.dry_run else ()

    def work_items(self, city, episodes, ctx):
        if not self.telemetry_purposes(ctx):
            return
        for ep in episodes:
            if ep.source_chapters or not (ep.uid or ep.guid):
                continue
            raw_agenda = ep.generated_agenda_candidates or {}
            state = "ready" if episode_needs_chapter_locator(ep) else "reused"
            zero_agenda = False
            if raw_agenda.get("status") not in {"completed", "accepted"}:
                state = "blocked"
            elif not (ep.transcript_key or ep.transcript_words_key):
                state = "blocked"
            elif raw_agenda.get(
                "locator_status"
            ) != "not_applicable" and not locator_agenda_has_accepted_items(raw_agenda):
                # review/58 §12.3: nothing to locate, never planned, so not ready work.
                state = "blocked"
                zero_agenda = True
            yield "chapter-locator", ep.uid or ep.guid, state
            if zero_agenda:
                ctx.llm_work.item("chapter-locator", ep.uid or ep.guid, producer=self.name).outcome(
                    "zero-agenda"
                )

    def process(
        self, provider, city: City, episodes: list[Episode], ctx: StageContext
    ) -> StageStats:
        from citypods import chapter_locator
        from citypods.chapter_artifacts import AgendaCandidatesArtifact, artifact_key
        from citypods.chapter_jobs import (
            LOCATOR_MODELS,
            LOCATOR_PROMPT_VERSION,
            LOCATOR_ROUTING_VERSION,
            build_locator_job,
            finalize_locator_job,
        )
        from citypods.chapter_locator import (
            DuplicateLocatorStartError,
            DuplicateLocatorUnitError,
            LocatorInputOverCapError,
            build_locator_units,
        )
        from citypods.chapter_locator_split import locator_split_enabled
        from citypods.compute.base import JobHandle, JobResult
        from citypods.compute.llm import dispatch_job_batch
        from citypods.compute.llm_deferred import (
            discard_completed_result,
            look_up_deferred,
        )
        from citypods.compute.llm_policy import estimate_tokens

        stats = StageStats(self.name)
        self.census(city, episodes, ctx)
        if ctx.dry_run or ctx.storage is None:
            return stats

        # Pass 1: validate and build every eligible episode's job without dispatching any of
        # them yet -- see AgendaChapterCandidatesStage.process for why (review/44's 2026-08-18
        # incident retrospective).
        prepared: list[tuple[Episode, str, Any, Any, str, list, str, dict, bool]] = []
        for ep in _materialize_set(
            episodes,
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=ctx.backlog_policy,
            city_slug=city.slug,
            work_class="chapter-locator",
        ):
            if ep.source_chapters:
                # AgendaChapterCandidatesStage normally records this at the same time it clears
                # historical generated output. Keep the locator independently safe for a
                # locator-only lane invocation or a partially persisted earlier agenda pass.
                raw = dict(ep.generated_agenda_candidates or {})
                _cancel_chapter_fallbacks(ctx, stats, [raw])
                raw.update(
                    {
                        "status": "not_applicable",
                        "reason": "provider_chapters",
                        "provider_chapter_count": len(ep.source_chapters),
                        "locator_status": "not_applicable",
                    }
                )
                ep.generated_agenda_candidates = raw
                ep.generated_chapters = []
                ep.generated_chapters_spec_hash = ""
                stats.reused += 1
                continue
            uid = ep.uid or ep.guid
            work = ctx.llm_work.item("chapter-locator", uid, producer=self.name) if uid else None
            raw_agenda = ep.generated_agenda_candidates or {}
            if not uid or raw_agenda.get("status") not in {"completed", "accepted"}:
                if work is not None:
                    work.defer("blocked")
                stats.defer("agenda-not-complete")
                continue

            locator_status = raw_agenda.get("locator_status")
            # Mirrors AgendaChapterCandidatesStage's own is_current_artifact check (see its
            # comment): a completed/accepted locator result is only safe to reuse if it was
            # produced by the CURRENTLY configured model under the CURRENT prompt version.
            # LOCATOR_PROMPT_VERSION feeds build_locator_job's own recipe hash directly (see that
            # constant's bump comment), so without this check a version bump would only dirty
            # stage_is_dirty's outer marker -- process() would reach this branch, "reuse" the
            # stale result anyway, and _mark_stage_complete would re-stamp it under the fresh
            # fingerprint, permanently laundering stale output as current.
            is_current_locator_artifact = locator_status == "not_applicable" or (
                locator_metadata_is_current(raw_agenda)
            )
            if (
                locator_status in {"completed", "accepted", "not_applicable"}
                and is_current_locator_artifact
            ):
                work.consumed(reused=True)
                stats.reused += 1
                continue

            locator_recipe = raw_agenda.get("locator_recipe")
            if locator_status == "pending" and isinstance(locator_recipe, str):
                cached = look_up_deferred(ctx.storage, locator_recipe)
                if isinstance(cached, JobHandle) and _cancel_retired_locator_handle(
                    ctx, stats, cached, raw_agenda
                ):
                    # The queued job named a model the lane no longer has (review/58 WP8: V4.1).
                    # It is cancelled at the Worker, so re-plan the episode on the lane as
                    # configured now, in this run.
                    raw_agenda = dict(raw_agenda)
                    for field in ("locator_status", "locator_recipe", "locator_job_ref"):
                        raw_agenda.pop(field, None)
                    ep.generated_agenda_candidates = raw_agenda
                    locator_status = None
                elif isinstance(cached, JobHandle):
                    if cached.ref and cached.ref != raw_agenda.get("locator_job_ref"):
                        raw_agenda = dict(raw_agenda)
                        raw_agenda["locator_job_ref"] = cached.ref
                        ep.generated_agenda_candidates = raw_agenda
                    if work is not None:
                        work.defer("queued")
                    stats.defer("llm-pending")
                    continue

            # A completed agenda artifact can legitimately carry zero accepted items (everything
            # rejected, or a procedural-only agenda). There is nothing to locate, and
            # build_locator_request would raise on every run, so classify it as a deferral
            # instead of a recurring stage error.
            if not locator_agenda_has_accepted_items(raw_agenda):
                if work is not None:
                    work.defer("blocked")
                    work.outcome("zero-agenda")
                stats.defer("no-accepted-agenda-items")
                stats.quality("locator-zero-agenda")
                continue

            words = _read_storage_bytes(ctx.storage, ep.transcript_words_key)
            vtt = _read_storage_bytes(ctx.storage, ep.transcript_key)
            units, unit_source = build_locator_units(words_data=words, vtt_data=vtt)
            if not units:
                if work is not None:
                    work.defer("blocked")
                stats.defer("missing-timed-transcript")
                continue
            if ctx.stop is not None and ctx.stop():
                if work is not None:
                    work.defer("stopped")
                stats.defer("stop-signal")
                continue
            # review/58 §12.3: a completed result whose record metadata is stale (written over by
            # the agenda lane before the locator lane owned those keys) is restamped, with no LLM
            # call, only when its stored evidence proves it current. Runs after the stop check, so
            # the wall-clock budget bounds it, and before any planning, so a proven result is never
            # re-sent. Once restamped the reuse check above takes the episode, so it is idempotent.
            if locator_status in {"completed", "accepted"} and locator_metadata_repair_enabled():
                try:
                    proof_agenda = AgendaCandidatesArtifact.from_dict(raw_agenda)
                    proof_data = words if unit_source == "words" else vtt
                    proven_model = prove_locator_result_current(
                        ctx.storage,
                        ep,
                        raw_agenda,
                        uid=uid,
                        agenda=proof_agenda,
                        transcript_hash=hashlib.sha256(proof_data or b"").hexdigest(),
                    )
                except Exception:  # noqa: BLE001 -- unprovable; the build path reports errors
                    proven_model = None
                if proven_model is not None:
                    ep.generated_agenda_candidates = {
                        **dict(raw_agenda),
                        "locator_model": proven_model,
                        "locator_prompt_version": LOCATOR_PROMPT_VERSION,
                        "locator_routing_version": LOCATOR_ROUTING_VERSION,
                    }
                    work.outcome("metadata-repaired")
                    work.consumed(reused=True)
                    stats.reused += 1
                    stats.quality("locator-metadata-repaired")
                    continue
                work.outcome("metadata-not-provable")
                stats.quality("locator-metadata-not-provable")
            try:
                agenda = AgendaCandidatesArtifact.from_dict(raw_agenda)
                selected_data = words if unit_source == "words" else vtt
                transcript_hash = hashlib.sha256(selected_data or b"").hexdigest()
                policy_fingerprint = hashlib.sha256(
                    json.dumps(
                        [LOCATOR_PROMPT_VERSION, LOCATOR_ROUTING_VERSION, LOCATOR_MODELS]
                    ).encode()
                ).hexdigest()
                input_fingerprint = hashlib.sha256(
                    json.dumps([uid, agenda.to_dict(), transcript_hash], sort_keys=True).encode()
                ).hexdigest()
                if locator_status == "retry_exhausted":
                    if (
                        raw_agenda.get("locator_retry_policy") == policy_fingerprint
                        and raw_agenda.get("locator_retry_input") == input_fingerprint
                    ):
                        if work is not None:
                            work.defer("blocked")
                        stats.defer("locator-repair-exhausted")
                        continue
                    raw_agenda = dict(raw_agenda)
                    for field in (
                        "locator_status",
                        "locator_retry_count",
                        "locator_retry_hint",
                        "locator_retry_error",
                        "locator_retry_policy",
                        "locator_retry_input",
                        "locator_split_retries",
                    ):
                        raw_agenda.pop(field, None)
                    ep.generated_agenda_candidates = raw_agenda
                raw_agenda = {
                    **raw_agenda,
                    "locator_retry_policy": policy_fingerprint,
                    "locator_retry_input": input_fingerprint,
                }
                job = build_locator_job(
                    episode_uid=uid,
                    agenda=agenda,
                    transcript_hash=transcript_hash,
                    units=units,
                    retry_hint=(
                        raw_agenda.get("locator_retry_hint")
                        if isinstance(raw_agenda.get("locator_retry_hint"), str)
                        else None
                    ),
                )
            except LocatorInputOverCapError as exc:
                # Deferred, not failed (review/58 WP8): nothing is submitted, no state changes, and
                # the episode is re-measured each run, so it becomes eligible once the cap rises.
                if locator_split_enabled():
                    # GH#2651 (default off): submit the over-cap packet as time-window parts, and
                    # once all are complete carry the merged result through the normal finalize.
                    split_prepared = _drive_locator_split(
                        ctx, stats, ep, uid, work, agenda, transcript_hash, units, raw_agenda, exc
                    )
                    if split_prepared is None:
                        continue
                    job, raw_agenda = split_prepared
                else:
                    if work is not None:
                        work.defer("policy_held")
                    stats.defer(
                        "locator-over-input-cap",
                        sample=f"{uid}: {exc.input_tokens} estimated tokens",
                    )
                    record_oversize(
                        lane="chapter-locator",
                        reason="over_input_cap",
                        uid=uid,
                        input_tokens=exc.input_tokens,
                        limit=exc.cap,
                        city=city.slug,
                        transcript_hash=transcript_hash,
                    )
                    continue
            except Exception as exc:  # noqa: BLE001 -- one locator failure must not abort the
                # build pass for every other episode
                if work is not None:
                    work.defer("errored")
                stats.errors.append(f"{uid}: chapter locator: {exc}")
                continue
            # Episode metadata can lag the deferred registry. Check the current recipe before
            # reserving a slot: consuming a cached result or replaying an existing handle must
            # not displace new work, even when this run has already exhausted its producer cap.
            try:
                refused = locator_split_enabled() and _must_shrink(ctx.storage, job)
            except Exception as exc:  # noqa: BLE001 -- an unreadable marker defers this episode
                if work is not None:
                    work.defer("errored")
                stats.errors.append(f"{uid}: chapter locator: reading failure marker: {exc}")
                continue
            if refused:
                # The Worker ran out of routes for this packet (too large for every one left, or
                # every one had its turn): re-plan it as smaller parts.
                oversize = LocatorInputOverCapError(
                    estimate_tokens(job.inputs["messages"]),
                    chapter_locator.LOCATOR_OVERFLOW_MAX_INPUT_TOKENS,
                )
                split_prepared = _drive_locator_split(
                    ctx,
                    stats,
                    ep,
                    uid,
                    work,
                    agenda,
                    transcript_hash,
                    units,
                    raw_agenda,
                    oversize,
                    shrink=True,
                )
                if split_prepared is None:
                    continue
                job, raw_agenda = split_prepared
            cached = look_up_deferred(ctx.storage, job.recipe_hash)
            is_new_dispatch = not (
                isinstance(cached, JobResult)
                or (isinstance(cached, JobHandle) and cached.deferred_request is None)
            )
            if is_new_dispatch and not ctx.reserve_chapter_locator_dispatch():
                if work is not None:
                    work.defer("ingress_limited")
                stats.defer("producer-cap")
                continue
            job = work.bind(job)
            prepared.append(
                (
                    ep,
                    uid,
                    job,
                    agenda,
                    transcript_hash,
                    units,
                    unit_source,
                    raw_agenda,
                    is_new_dispatch,
                )
            )

        if not prepared:
            return stats

        # Pass 2: one dispatch for the whole batch.
        results = dispatch_job_batch(
            _chapter_llm_backend(ctx), [job for _, _, job, _, _, _, _, _, _ in prepared]
        )

        # Pass 3: finalize each episode against its own result, same as the old per-job code.
        valid = ValidItems()
        for (
            ep,
            uid,
            job,
            agenda,
            transcript_hash,
            units,
            unit_source,
            raw_agenda,
            is_new_dispatch,
        ), result in zip(prepared, results, strict=True):
            work = ctx.llm_work.item("chapter-locator", uid, producer=self.name)
            if is_new_dispatch:
                ctx.settle_chapter_locator_dispatch(dispatched=not isinstance(result, Exception))
            work.result(job, result)
            if isinstance(result, Exception):
                work.defer("errored")
                stats.errors.append(f"{uid}: chapter locator: {result}")
                continue
            if isinstance(result, JobHandle):
                raw_agenda = dict(raw_agenda)
                raw_agenda.update(
                    {
                        "locator_status": "pending",
                        "locator_recipe": job.recipe_hash,
                        "locator_job_ref": result.ref,
                    }
                )
                ep.generated_agenda_candidates = raw_agenda
                if work is not None:
                    work.defer("queued")
                stats.defer("llm-pending")
                continue
            if not isinstance(result, JobResult):
                work.defer("errored")
                stats.errors.append(f"{uid}: unexpected locator job result")
                continue
            try:
                boundary = finalize_locator_job(
                    result,
                    episode_uid=uid,
                    agenda=agenda,
                    transcript_hash=transcript_hash,
                    units=units,
                )
                valid.add(job.recipe_hash, uid, len(boundary.anchors))
            except Exception as exc:  # noqa: BLE001 -- one locator failure must not abort the
                # finalize pass for every other episode
                valid.add(job.recipe_hash, uid, 0)
                if work is not None:
                    work.defer("errored")
                stats.errors.append(
                    f"{uid}: chapter locator model={result.model or 'unknown'}: {exc}"
                )
                # write_deferred never downgrades a completed record, and enqueue_batch serves any
                # look_up_deferred hit that is a JobResult straight back out (`cached_completed`)
                # without ever calling the LLM again -- so unless the stored "completed" record
                # for this exact (content-addressed) recipe is deleted, EVERY future submission
                # under it would just replay this identical bad content forever. Discard it first.
                discard_completed_result(ctx.storage, result.recipe_hash, result)
                # Same reasoning as AgendaChapterCandidatesStage's own finalize except-clause:
                # `result` is already terminal, so retrying next run against the same stored
                # locator_recipe would just refetch the identical content and fail identically
                # forever. Clear only the locator-owned fields -- the agenda fields in raw_agenda
                # (chapter-agenda's own output) must survive so that stage's own reuse check is
                # unaffected -- so the next run dispatches a genuinely fresh locator job.
                stale = dict(raw_agenda)
                stale.pop("locator_status", None)
                stale.pop("locator_recipe", None)
                stale.pop("locator_job_ref", None)
                retry_count = stale.get("locator_retry_count", 0)
                retry_count = retry_count if isinstance(retry_count, int) else 0
                if retry_count >= 1:
                    stale["locator_status"] = "retry_exhausted"
                    stale["locator_retry_error"] = str(exc)[:300]
                    ep.generated_agenda_candidates = stale
                    if work is not None:
                        work.defer("blocked")
                    stats.defer("locator-repair-exhausted")
                    continue
                if isinstance(exc, DuplicateLocatorUnitError):
                    first, second = exc.agenda_item_indices
                    stale["locator_retry_count"] = 1
                    stale["locator_retry_hint"] = (
                        "Every anchor in the previous answer was placed on transcript unit "
                        f"{exc.unit_id} or collided there, including agenda items {first} and "
                        f"{second}. One unit can start only one chapter. Return an anchor only "
                        "for an item whose announcement or discussion you can quote from its own "
                        "supplied unit, and never reuse a unit. Omit any item you cannot place "
                        "that way; omitting is correct. Never invent or offset a timestamp. "
                        "Return the complete corrected JSON object in assistant message content, "
                        "matching the requested schema."
                    )
                    stale["locator_status"] = "repair_pending"
                    ep.generated_agenda_candidates = stale
                    stats.defer("locator-repair-pending")
                    continue
                if isinstance(exc, DuplicateLocatorStartError):
                    first, second = exc.agenda_item_indices
                    stale["locator_retry_count"] = 1
                    stale["locator_retry_hint"] = (
                        "Repair only the conflicting anchors for agenda items "
                        f"{first} and {second}, whose selected units both start at "
                        f"{exc.start:.3f} seconds. Reconsider only these anchors. Use a "
                        "different supplied unit only if its transcript text shows a real "
                        "later substantive start. Otherwise keep the strongest, most "
                        "specific chapter and omit the more general duplicate section "
                        "heading. Never invent or offset a timestamp. Return the complete "
                        "corrected JSON object in assistant message content, matching the "
                        "requested schema."
                    )
                    stale["locator_status"] = "repair_pending"
                    ep.generated_agenda_candidates = stale
                    stats.defer("locator-repair-pending")
                    continue
                ep.generated_agenda_candidates = stale
                continue
            try:
                boundary_key = artifact_key("boundary", uid, boundary.recipe)
                boundary_url = _write_chapter_json(ctx.storage, boundary_key, boundary.to_dict())
            except Exception as exc:  # noqa: BLE001 -- a storage hiccup on an already-validated
                # result must not discard a genuinely good completed record or the episode's
                # still-valid pending pointer to it; simply retry the write next run.
                if work is not None:
                    work.defer("errored")
                stats.errors.append(
                    f"{uid}: chapter locator model={result.model or 'unknown'}: {exc}"
                )
                continue
            items = {item.index: item for item in agenda.items}
            generated = []
            for anchor in boundary.anchors:
                item = items.get(anchor.get("agenda_item_index"))
                start = anchor.get("start")
                # BoundaryResultArtifact schema ensures start is always set, but guard
                # defensively so a malformed persisted anchor cannot cause a TypeError in
                # episode_public_chapters (which calls float(start) unconditionally).
                if item is None or item.status != "accepted" or start is None:
                    continue
                generated.append(
                    {
                        "start": start,
                        "title": item.title,
                        "agenda_item_index": item.index,
                        "display_ref": item.display_ref,
                        "evidence_text": item.evidence_text,
                        "unit_id": anchor.get("unit_id"),
                        "transition_quote": anchor.get("transition_quote"),
                        "basis": anchor.get("basis", "served"),
                        "generated": True,
                        "model": boundary.model,
                        "prompt_version": boundary.prompt_version,
                        "artifact_key": boundary_key,
                    }
                )
            unit_conflicts = boundary.diagnostics.get("unit_conflicts") or []
            if unit_conflicts:
                stats.quality(
                    "locator-unit-conflict",
                    sum(len(conflict["agenda_item_indices"]) for conflict in unit_conflicts),
                )
            ep.generated_chapters = generated
            ep.generated_chapters_spec_hash = boundary.recipe
            ep.generated_agenda_candidates = {
                **dict(raw_agenda),
                "locator_status": "completed",
                # Recorded so the reuse check above (is_current_locator_artifact) can tell a
                # stale completion from a current one on a later run.
                "locator_model": boundary.model,
                "locator_prompt_version": boundary.prompt_version,
                "locator_routing_version": LOCATOR_ROUTING_VERSION,
                "boundary_artifact_key": boundary_key,
                "boundary_artifact_url": boundary_url,
                "transcript_unit_source": unit_source,
            }
            ep.generated_agenda_candidates.pop("locator_retry_count", None)
            ep.generated_agenda_candidates.pop("locator_retry_hint", None)
            ep.generated_agenda_candidates.pop("locator_retry_error", None)
            ep.generated_agenda_candidates.pop("locator_retry_policy", None)
            ep.generated_agenda_candidates.pop("locator_retry_input", None)
            work.consumed()
            stats.ran += 1
        valid.write(ctx.storage)
        return stats


def _moments_can_split(segments: Sequence[Any]) -> bool:
    """Whether a moments packet over these segments can still be cut into two parts."""
    from citypods.moments_split import RE_SPLIT_MIN_SEGMENTS, moments_split_enabled

    return moments_split_enabled() and len(segments) >= RE_SPLIT_MIN_SEGMENTS * 2


def _must_shrink(storage: Any, job: Any) -> bool:
    """Whether the Worker's failure of this exact packet calls for re-planning it smaller.

    A packet that cannot shrink is only re-planned when no route can admit it at all; after any
    other failure it is retried as it is.
    """
    from citypods.compute.llm_deferred import needs_split, structurally_unadmissible
    from citypods.compute.llm_packing import splittable

    if structurally_unadmissible(storage, job.recipe_hash):
        return True
    return splittable(job.inputs) and needs_split(storage, job.recipe_hash)


def _drive_locator_split(
    ctx, stats, ep, uid, work, agenda, transcript_hash, units, raw_agenda, exc, *, shrink=False
):
    """Run one over-cap episode through the split path (GH#2651; switch on only).

    Enqueues missing parts; once every part is complete, merges them and returns
    ``(job, raw_agenda)`` where ``job`` is a cached-result job for the merged answer, which the
    caller prepares like any other locator job. Returns ``None`` when the episode is not ready
    (the stats and work state are already recorded). Never raises.
    """
    from citypods.chapter_locator_split_stage import (
        dispatch_split_parts,
        merge_split_parts,
        merged_result_job,
        plan_split,
        raw_part_cap,
        resolve_empty_split_parts,
        worker_part_tier,
    )
    from citypods.compute.llm_deferred import discard_completed_result

    part_tier = worker_part_tier(_chapter_llm_backend(ctx))
    max_part = raw_part_cap(part_tier)
    if shrink:
        # The refused packet may be under every stated limit; force it into at least two parts.
        smaller = int(exc.input_tokens * 0.7)
        max_part = smaller if max_part is None else min(max_part, smaller)
    try:
        plan = plan_split(
            episode_uid=uid,
            agenda=agenda,
            transcript_hash=transcript_hash,
            units=units,
            input_tokens=exc.input_tokens,
            max_part_tokens=max_part,
            part_token_tier=part_tier,
        )
        # A part the Worker has since failed as too large would be rebuilt unchanged: cut smaller
        # until no planned part carries that record (the budget is part of each part's recipe).
        # Ends when no part is refused, or plan_split can cut no smaller (ValueError below), so a
        # refused plan is never dispatched.
        while any(_must_shrink(ctx.storage, j) for j in plan.jobs):
            plan = plan_split(
                episode_uid=uid,
                agenda=agenda,
                transcript_hash=transcript_hash,
                units=units,
                input_tokens=exc.input_tokens,
                max_part_tokens=int(plan.part_budget * 0.7),
                part_token_tier=part_tier,
            )
    except ValueError as plan_error:
        if work is not None:
            work.defer("policy_held")
        stats.defer("locator-over-input-cap", sample=f"{uid}: split not possible: {plan_error}")
        return None
    except Exception as exc:  # noqa: BLE001 -- an unreadable marker defers this episode
        if work is not None:
            work.defer("errored")
        stats.errors.append(f"{uid}: chapter locator split: planning: {exc}")
        return None
    outcome = dispatch_split_parts(ctx, plan, work=work, backend=_chapter_llm_backend(ctx))
    metadata = plan.metadata()
    raw_agenda = {**dict(raw_agenda), "locator_split": metadata}
    ep.generated_agenda_candidates = raw_agenda
    for error in outcome.errors:
        stats.errors.append(f"{uid}: chapter locator split part: {error}")
    if outcome.errors:
        work.defer("errored")
        return None
    if outcome.capped:
        work.defer("ingress_limited")
        stats.defer("producer-cap")
        return None
    if not outcome.completed:
        work.defer("queued")
        stats.defer("llm-pending")
        return None
    merge = merge_split_parts(
        plan,
        list(outcome.results),
        agenda_item_count=len(agenda.items),
        units=units,
    )
    valid = ValidItems()
    for result, count in zip(outcome.results, merge.part_counts, strict=True):
        valid.add(result.recipe_hash, uid, count)
    # Written now: verifying an empty part can leave this function early, for many passes.
    valid.write(ctx.storage)
    if merge.empty_parts and not merge.invalid_parts:
        verified_empty = raw_agenda.get("locator_split_verified_empty")
        resolution = resolve_empty_split_parts(
            ctx,
            plan,
            list(outcome.results),
            merge.empty_parts,
            work=work,
            backend=_chapter_llm_backend(ctx),
            units=units,
            agenda_item_count=len(agenda.items),
            verified_empty=verified_empty if isinstance(verified_empty, dict) else {},
        )
        if resolution.verified_empty:
            raw_agenda = {**raw_agenda, "locator_split_verified_empty": resolution.verified_empty}
            ep.generated_agenda_candidates = raw_agenda
        for error in resolution.errors:
            stats.errors.append(f"{uid}: chapter locator split empty-verify: {error}")
        if resolution.errors:
            work.defer("errored")
            return None
        if resolution.capped:
            work.defer("ingress_limited")
            stats.defer("producer-cap")
            return None
        if resolution.pending:
            work.defer("queued")
            stats.defer("llm-pending")
            return None
        if resolution.changed:
            merge = merge_split_parts(
                plan,
                list(resolution.results),
                agenda_item_count=len(agenda.items),
                units=units,
            )
            for result, count in zip(resolution.results, merge.part_counts, strict=True):
                valid.add(result.recipe_hash, uid, count)
    valid.write(ctx.storage)
    if merge.merged is None:
        # A bad part is never "no anchors": discard its stored result so it is re-sent, once. A
        # second failure (or a merge-gate failure) blocks the episode, as an unsplit locator does.
        retries = raw_agenda.get("locator_split_retries")
        retries = retries if isinstance(retries, int) else 0
        reason = merge.merge_error or f"invalid split parts {list(merge.invalid_parts)}"
        stats.errors.append(f"{uid}: chapter locator split merge: {reason}")
        if retries >= 1 or merge.merge_error:
            ep.generated_agenda_candidates = {
                **raw_agenda,
                "locator_status": "retry_exhausted",
                "locator_retry_error": reason[:300],
            }
            work.defer("blocked")
            stats.defer("locator-repair-exhausted")
            return None
        for index in merge.invalid_parts:
            discard_completed_result(
                ctx.storage, plan.jobs[index].recipe_hash, outcome.results[index]
            )
        ep.generated_agenda_candidates = {**raw_agenda, "locator_split_retries": retries + 1}
        work.defer("errored")
        return None
    try:
        merged_job = merged_result_job(plan, merge.merged, ctx.storage)
    except Exception as store_error:  # noqa: BLE001 -- a storage failure must not abort the pass
        stats.errors.append(f"{uid}: chapter locator split: recording merged result: {store_error}")
        work.defer("errored")
        return None
    if merged_job is None:
        work.defer("errored")
        stats.errors.append(f"{uid}: chapter locator split: merged result was not recorded")
        return None
    raw_agenda = {
        **raw_agenda,
        "locator_split": {**metadata, "merge_conflicts": list(merge.conflicts)},
    }
    ep.generated_agenda_candidates = raw_agenda
    return merged_job, raw_agenda


def _agenda_retry_identity_matches(raw_agenda: Mapping[str, Any], source_key: Any) -> bool:
    """Whether retry state still describes the extraction input and pipeline now in force.

    Retry bookkeeping is bound to the agenda artifact key (content-addressed, so a corrected agenda
    gets a new key) and the chapter-agenda pipeline version. State written before this binding
    existed carries neither and counts as stale.
    """
    return (
        raw_agenda.get("agenda_retry_source") == source_key
        and raw_agenda.get("agenda_retry_pipeline") == CHAPTER_AGENDA_PIPELINE_VERSION
    )


def _agenda_text_gap_reason(ep: Episode) -> str:
    """Why an episode has no agenda text for chapter extraction, as a stable counter name."""
    links = ep.links or {}
    if not (links.get("agenda_portal") or links.get("agenda") or links.get("agenda_packet")):
        return "no-agenda-link"
    quality = ep.agenda_text_quality or {}
    status = quality.get("status")
    if status == "accepted":
        # Accepted but never linked: the diagnostic case agenda_text already reports separately.
        return "agenda-accepted-without-artifact"
    if status:
        reason = str(quality.get("reason") or status)
        return f"agenda-rejected-{reason}"
    if ep.agenda_text_attempts:
        return "agenda-fetch-failed"
    return "agenda-not-yet-fetched"


def episode_needs_chapter_agenda(ep: Episode) -> bool:
    """Return True if episode requires agenda chapter extraction or status reconciliation.

    This is the pre-filter `run.py` applies to `state["candidate_episodes"]` *before*
    `AgendaChapterCandidatesStage.process()` ever sees an episode (`--lane chapter-agenda`/
    `chapter` invocations, i.e. every production chapter-agenda workflow run). It must apply the
    same staleness check that stage's own `is_current_artifact` does -- otherwise a completed
    episode produced under a retired model or a since-bumped CHAPTER_AGENDA_PIPELINE_VERSION would
    never reach the stage at all, silently defeating that stage's own reuse-eligibility check and
    leaving the "current artifacts get re-extracted" backfill promise (see
    CHAPTER_AGENDA_PIPELINE_VERSION's own bump comment) unfulfilled for this lane invocation.
    """
    if ep.source_chapters:
        return (ep.generated_agenda_candidates or {}).get("status") != "not_applicable"
    if not (ep.links or {}).get("agenda_text_artifact_key"):
        return False
    raw_agenda = ep.generated_agenda_candidates or {}
    status = raw_agenda.get("status")
    if status == "retry_exhausted" and _agenda_retry_identity_matches(
        raw_agenda, (ep.links or {}).get("agenda_text_artifact_key")
    ):
        return False
    if status not in {"completed", "accepted", "not_applicable"}:
        return True
    if status == "not_applicable":
        return False
    from citypods.chapter_titles import AGENDA_REUSABLE_MODELS

    is_current_artifact = (
        raw_agenda.get("model") in AGENDA_REUSABLE_MODELS
        and raw_agenda.get("pipeline_version") == CHAPTER_AGENDA_PIPELINE_VERSION
    )
    return not is_current_artifact


def episode_needs_chapter_locator(ep: Episode) -> bool:
    """Return True if episode requires chapter boundary location in its timed transcript.

    Same reasoning as `episode_needs_chapter_agenda` above, mirrored against
    `ChapterBoundaryLocatorStage.process()`'s own `is_current_locator_artifact` check: this
    pre-filter must recognize a stale completed locator result (produced under a since-bumped
    LOCATOR_PROMPT_VERSION, routing version, or a retired model) as still needing work, or it never
    reaches that stage's own check at all.
    """
    if ep.source_chapters:
        return (ep.generated_agenda_candidates or {}).get("locator_status") != "not_applicable"
    raw_agenda = ep.generated_agenda_candidates or {}
    if raw_agenda.get("status") not in {"completed", "accepted"}:
        return False
    if not ep.transcript_words_key and not ep.transcript_key:
        return False
    locator_status = raw_agenda.get("locator_status")
    if locator_status == "not_applicable":
        return False
    # review/58 §12.3: an agenda with zero accepted items has nothing to locate. process() defers
    # it on every visit, so counting it here made the census report it as ready work forever.
    if not locator_agenda_has_accepted_items(raw_agenda):
        return False
    if locator_status not in {"completed", "accepted"}:
        return True
    return not locator_metadata_is_current(raw_agenda)


# review/58 §12.3. One switch for the evidence-proven locator metadata repair in
# ChapterBoundaryLocatorStage.process(). On unless set to 0/false/no/off; an environment variable
# (not site_config.yml) so turning it off never deploys the Worker.
LOCATOR_METADATA_REPAIR_ENV = "CITYPODS_LOCATOR_METADATA_REPAIR"


def locator_metadata_repair_enabled() -> bool:
    value = os.environ.get(LOCATOR_METADATA_REPAIR_ENV, "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def locator_agenda_has_accepted_items(raw_agenda: Mapping[str, Any]) -> bool:
    """Whether a completed agenda result has any accepted item for the locator to place.

    An unparseable agenda counts as having items, so the build path reports it as an error
    instead of this check hiding it."""
    from citypods.chapter_artifacts import AgendaCandidatesArtifact

    try:
        return any(
            item.status == "accepted"
            for item in AgendaCandidatesArtifact.from_dict(raw_agenda).items
        )
    except Exception:  # noqa: BLE001 -- see docstring
        return True


def locator_metadata_is_current(raw_agenda: Mapping[str, Any]) -> bool:
    """The record says its locator result came from a reusable model under the current prompt and
    routing versions. The one definition shared by process(), the lane prefilter and the census."""
    from citypods.chapter_jobs import (
        LOCATOR_PROMPT_VERSION,
        LOCATOR_REUSABLE_MODELS,
        LOCATOR_ROUTING_VERSION,
    )

    return (
        raw_agenda.get("locator_model") in LOCATOR_REUSABLE_MODELS
        and raw_agenda.get("locator_prompt_version") == LOCATOR_PROMPT_VERSION
        and raw_agenda.get("locator_routing_version") == LOCATOR_ROUTING_VERSION
    )


def fold_locator_work_outcomes(stage_totals, snapshot: Mapping[str, Any]) -> None:
    """Set the run's ``locator-zero-agenda`` quality count from the LLM work census.

    The lane prefilter keeps zero-agenda episodes away from process(), so only the census sees
    them all; it labels each episode once, so the count is never doubled. ``stage_totals`` is the
    runner's per-stage totals mapping (a defaultdict)."""
    purposes = snapshot.get("purposes") if isinstance(snapshot, Mapping) else None
    locator = (purposes or {}).get("chapter-locator") or {}
    zero = (locator.get("outcomes") or {}).get("zero-agenda", 0)
    if zero:
        stage_totals["chapter_locator"]["quality_counts"]["locator-zero-agenda"] = int(zero)
    # The agenda census labels every blocked episode once (no agenda link, document rejected for
    # <reason>, fetch failed, not yet fetched, extraction retries exhausted); surface those as
    # quality figures so each run log says why the agenda lane's backlog is not submittable.
    agenda = (purposes or {}).get("chapter-agenda") or {}
    for label, count in (agenda.get("outcomes") or {}).items():
        if count and (label == "no-agenda-link" or str(label).startswith("agenda-")):
            stage_totals["chapter_agenda"]["quality_counts"][label] = int(count)


def _locator_policy_fingerprint(models: Sequence[str]) -> str:
    """The ``locator_retry_policy`` value process() stamps when it plans a job under ``models``."""
    from citypods.chapter_jobs import LOCATOR_PROMPT_VERSION, LOCATOR_ROUTING_VERSION

    return hashlib.sha256(
        json.dumps([LOCATOR_PROMPT_VERSION, LOCATOR_ROUTING_VERSION, models]).encode()
    ).hexdigest()


def _current_prompt_policy_fingerprints() -> frozenset[str]:
    """Retry-policy fingerprints of every lane model list used under the current prompt and routing
    versions: the lane now, and its earlier Kimi K3, V4.1, and MiniMax model lists. A stored
    policy outside this set proves nothing."""
    from citypods.chapter_jobs import LOCATOR_MODELS
    from citypods.chapter_locator import (
        DEEPSEEK_FREE_LOCATOR_MODEL,
        DEEPSEEK_V41_LOCATOR_MODEL,
        KIMI_LOCATOR_MODEL,
        MINIMAX_LOCATOR_MODEL,
    )

    return frozenset(
        _locator_policy_fingerprint(list(models))
        for models in (
            tuple(LOCATOR_MODELS),
            (DEEPSEEK_FREE_LOCATOR_MODEL, MINIMAX_LOCATOR_MODEL, KIMI_LOCATOR_MODEL),
            (DEEPSEEK_FREE_LOCATOR_MODEL, KIMI_LOCATOR_MODEL),
            (DEEPSEEK_FREE_LOCATOR_MODEL, DEEPSEEK_V41_LOCATOR_MODEL),
            (DEEPSEEK_FREE_LOCATOR_MODEL, MINIMAX_LOCATOR_MODEL),
        )
    )


def prove_locator_result_current(
    storage,
    ep: Episode,
    raw_agenda: Mapping[str, Any],
    *,
    uid: str,
    agenda,
    transcript_hash: str,
) -> str | None:
    """Return the model that produced ``ep``'s stored locator result when the stored evidence
    proves the result is what the current lane would accept, else None (review/58 §12.3).

    Proof needs all of: the boundary artifact the record points at, stored under the record's own
    recipe, written for this episode, this agenda and this transcript by a reusable model under the
    current prompt version; the stored chapters hashed to that recipe and being exactly the
    chapters that artifact yields; and the routing version shown either by every stored chapter's
    record metadata or by the planning-time retry-policy fingerprint. A result with no chapters must
    carry that fingerprint. Nothing weaker counts: anything unproven is planned normally.
    """
    from citypods.chapter_artifacts import BoundaryResultArtifact, artifact_key
    from citypods.chapter_jobs import (
        LOCATOR_PROMPT_VERSION,
        LOCATOR_REUSABLE_MODELS,
        LOCATOR_ROUTING_VERSION,
    )

    recipe = raw_agenda.get("locator_recipe")
    if not isinstance(recipe, str) or not recipe or ep.generated_chapters_spec_hash != recipe:
        return None
    key = artifact_key("boundary", uid, recipe)
    if raw_agenda.get("boundary_artifact_key") != key:
        return None
    try:
        data = _read_storage_bytes(storage, key)
        boundary = BoundaryResultArtifact.from_dict(json.loads(data or b"null") or {})
    except Exception:  # noqa: BLE001 -- unreadable or invalid evidence proves nothing
        return None
    if not (
        boundary.recipe == recipe
        and boundary.episode_uid == uid
        and boundary.status == "completed"
        and boundary.model in LOCATOR_REUSABLE_MODELS
        and boundary.prompt_version == LOCATOR_PROMPT_VERSION
        and boundary.agenda_recipe == agenda.recipe
        and boundary.transcript_hash == transcript_hash
    ):
        return None
    items = {item.index: item for item in agenda.items}
    # The chapters finalize would project from this file: same items, starts and titles.
    expected = [
        (item.index, anchor.get("start"), item.title)
        for anchor in boundary.anchors
        if (item := items.get(anchor.get("agenda_item_index"))) is not None
        and item.status == "accepted"
        and anchor.get("start") is not None
    ]
    chapters = ep.generated_chapters
    if not isinstance(chapters, list) or len(chapters) != len(expected):
        return None
    for chapter, (index, start, title) in zip(chapters, expected, strict=True):
        if not (
            isinstance(chapter, Mapping)
            and chapter.get("agenda_item_index") == index
            and chapter.get("start") == start
            and chapter.get("title") == title
            and chapter.get("prompt_version") == LOCATOR_PROMPT_VERSION
            and chapter.get("model") == boundary.model
            and chapter.get("artifact_key") == key
        ):
            return None
    policy_proven = raw_agenda.get("locator_retry_policy") in _current_prompt_policy_fingerprints()
    if chapters:
        routing_proven = (
            policy_proven or raw_agenda.get("locator_routing_version") == LOCATOR_ROUTING_VERSION
        )
    else:
        routing_proven = policy_proven
    return boundary.model if routing_proven else None


def default_stages() -> list[EnrichmentStage]:
    """Ordered: audio-affecting stages must precede ``audio`` so a change re-encodes;
    feed-only stages (``links``) follow it. This is the full list — used by a one-shot
    ``citypods build`` (local dev / PR preview / tests). Production splits it across two
    phases via :func:`render_stages` + :func:`enrich_stages` (see build).

    Ordering invariant: ``chapters`` → ``timeline`` → ``remap`` → ``audio``.
    Chapters must arrive (source-time) before timeline plans the EDL; remap converts
    them to served-time before audio embeds them as M4A markers."""
    from citypods.concat import SwagitConcatPlanner
    from citypods.silence import SilencePlanner

    return [
        ChaptersStage(),
        TimelineStage(planners=[SwagitConcatPlanner(), SilencePlanner()]),
        RemapStage(),
        AudioStage(),
        TranscriptStage(),
        LinksStage(),
        AgendaTextStage(),
        MinutesTextStage(),
        TagsStage(),
    ]


def render_stages() -> list[EnrichmentStage]:
    """The *cheap* stages that run in the fast render+deploy phase: no per-item network or encode,
    so the feeds/pages publish in ~minutes. ``links`` only normalizes data already in hand from the
    provider fetch (see LinksStage). Audio/chapters already produced by a prior run's enrich are
    carried onto the feed via the record store (merge_persisted), so the render still shows them —
    only *this* run's new encodes/chapters defer to the next deploy (graceful, like missing
    audio)."""
    return [LinksStage()]


def enrich_stages() -> list[EnrichmentStage]:
    """The *expensive*, deferrable stages that run in the heavy phase after the deploy: chapter
    scraping (per-item network), timeline planning (silence + concat planners), and
    audio encoding (download+ffmpeg), bounded by the wall-clock ``stop`` window.

    Ordering: ``chapters`` → ``timeline`` → ``audio`` (each feeds the next's spec hash)."""
    from citypods.concat import SwagitConcatPlanner
    from citypods.silence import SilencePlanner

    return [
        ChaptersStage(),
        TimelineStage(planners=[SwagitConcatPlanner(), SilencePlanner()]),
        RemapStage(),
        AudioStage(),
        TranscriptStage(),
        LinksStage(),
        AgendaTextStage(),
        MinutesTextStage(),
        TagsStage(),
    ]


def judge_stages() -> list[EnrichmentStage]:
    """review/53: the judge lane's only stage."""
    return [JudgeStage()]


def r6_stages() -> list[EnrichmentStage]:
    """R6's opt-in stages, kept separate so legacy stage ordering remains stable."""
    return [MomentsStage(), MomentAdmissionStage(), VideoClipsStage()]


def resources_stages() -> list[EnrichmentStage]:
    """review/64: registered by ``run`` only when ``resource_links.enabled`` is true."""
    return [ResourcesStage()]


def slides_stages() -> list[EnrichmentStage]:
    """review/61: the slides lane's only stage. Never part of ``enrich_stages()``."""
    return [SlidesStage()]


def r7_stages() -> list[EnrichmentStage]:
    """R7 is opt-in while its per-body identity calibration warms up."""
    return [NativeDiarizeStage(), SpeakerIdentityStage()]


# Which stages each H6b lane runs (review/12 §H6). A lane runs ONLY its own work-class stages so it
# never re-derives — and so, via the whole-record state push, never regresses — a sibling lane's
# artifact: the ``transcribe`` lane must not re-run ``audio`` (which would write an audio block from
# its start-of-run snapshot), and the ``audio`` lane must not run ``transcript``. The default/None
# lane (full ``enrich``/``all``, manual single-source) runs every stage. This pairs with
# ``records.protected_blocks_for_lane`` — owned-stages and owned-blocks must stay consistent; extend
# both together when a lane lands (e.g. ``"diarize": frozenset({"diarize"})`` — review/12 §H5).
LANE_STAGES: dict[str, frozenset[str]] = {
    # The audio worker owns document extraction too: it is source-scoped, needs the complete
    # meeting list for conservative prior-meeting minutes inheritance, and does not depend on ASR.
    "audio": frozenset(
        {
            "chapters",
            "timeline",
            "remap",
            "audio",
            "links",
            "agenda_text",
            "minutes_text",
        }
    ),
    "transcribe": frozenset({"transcript"}),
    "align": frozenset({"transcript"}),
    "diarize": frozenset({"native_diarize"}),
    "speaker-identity": frozenset({"speaker_identity"}),
    "tag": frozenset({"tags"}),
    "moments": frozenset({"moments", "moment-admission", "video-clips", "resources"}),
    "chapter-agenda": frozenset({"chapter_agenda"}),
    "chapter-locator": frozenset({"chapter_locator", "generated_chapters"}),
    "chapter": frozenset({"chapter_agenda", "chapter_locator", "generated_chapters"}),
    "chapter-titles": frozenset({"chapter_titles"}),
    # review/53: the judge stack runs in its own lane and only reads persisted candidates.
    "judge": frozenset({"judge"}),
    # review/61: video slide detection reads records and writes only the `slides` block.
    "slides": frozenset({"slides"}),
}


def run_judge_across_sources(
    stage: JudgeStage, sources: Sequence[tuple[City, list[Episode]]], ctx: StageContext
) -> StageStats:
    """``run_stages`` for the judge stage over every source at once (review/53 PR4 dry run).

    The same census, dirtiness, timing and completion bookkeeping as ``run_stages``, but one
    ``process_sources`` call, so the newest dirty episodes anywhere get the run's caps first."""
    allowed = LANE_STAGES.get(ctx.lane) if ctx.lane is not None else None
    if allowed is not None and stage.name not in allowed:
        return StageStats(stage.name)
    dirty_by_source: list[tuple[City, list[Episode]]] = []
    clean = 0
    for city, episodes in sources:
        stage.census(city, episodes, ctx)
        dirty = [
            ep
            for ep in episodes
            if stage_is_dirty(
                stage,
                ep,
                city,
                speaker_config=ctx.speaker_config,
                judging_config=ctx.judging_config,
                judge_audit_rows=ctx.judge_audit_rows,
            )
        ]
        clean += len(episodes) - len(dirty)
        if dirty:
            dirty_by_source.append((city, dirty))
    if not dirty_by_source:
        return StageStats(stage.name, reused=clean)
    t0 = time.perf_counter()
    with ctx.llm_work.producer(stage.name):
        stat = stage.process_sources(dirty_by_source, ctx)
    stat.seconds = time.perf_counter() - t0
    stat.reused += clean
    for city, dirty in dirty_by_source:
        _mark_stage_complete(stage, dirty, city, stat, speaker_config=ctx.speaker_config)
    return stat


def run_stages(
    provider,
    city: City,
    episodes: list[Episode],
    stages: list[EnrichmentStage],
    ctx: StageContext,
    *,
    quiet: bool = False,
) -> list[StageStats]:
    """Run ``stages`` over ``episodes`` in order, timing each. ``quiet`` suppresses the
    per-stage log lines — used by the PR3 global queue, which dispatches per *episode* and
    would otherwise emit thousands of per-stage lines; it logs its own per-item summary.

    When ``ctx.lane`` selects an H6b work-class lane, stages outside that lane are skipped
    (``LANE_STAGES``) so the lane computes only its own artifact — the second half of the
    cross-lane write-isolation fix (review/12 §H6)."""
    allowed = LANE_STAGES.get(ctx.lane) if ctx.lane is not None else None
    out: list[StageStats] = []
    for stage in stages:
        if allowed is not None and stage.name not in allowed:
            continue
        if ctx.llm_work.is_producer(stage.name):
            if not callable(getattr(stage, "census", None)):
                raise ValueError(
                    f"Registered LLM stage {stage.name} requires an eligibility census"
                )
            stage.census(city, episodes, ctx)
        dirty = [
            ep
            for ep in episodes
            if stage_is_dirty(
                stage,
                ep,
                city,
                speaker_config=ctx.speaker_config,
                judging_config=ctx.judging_config,
                judge_audit_rows=ctx.judge_audit_rows,
                tag_llm_enabled=bool(ctx.tag_backend),
                # review/62 §13.5 step (e): without this an episode whose M4A is already current
                # is "clean" here and never reaches the MP3 step, so only episodes that needed
                # M4A work this run would ever get a chaptered MP3.
                embedded_chapters_enabled=ctx.embedded_chapter_overlays_enabled,
                embedded_chapters_flame_enabled=ctx.embedded_chapters_flame_enabled,
                embedded_chapters_mp3_kbps=ctx.embedded_chapters_mp3_kbps,
                chapter_titles_transcript_fallback=ctx.chapter_titles_transcript_fallback,
            )
        ]
        clean = len(episodes) - len(dirty)
        if not dirty:
            stat = StageStats(stage.name, reused=clean)
            out.append(stat)
            if not quiet:
                print(
                    f"[enrich] stage skip slug={city.slug} provider={city.provider} "
                    f"stage={stage.name} episodes={len(episodes)} reason=completion-cache",
                    flush=True,
                )
            continue
        if not quiet:
            print(
                f"[enrich] stage start slug={city.slug} provider={city.provider} "
                f"stage={stage.name} episodes={len(dirty)} clean={clean}",
                flush=True,
            )
        t0 = time.perf_counter()
        with ctx.llm_work.producer(stage.name):
            stat = stage.process(provider, city, dirty, ctx)
        stat.seconds = time.perf_counter() - t0
        stat.reused += clean
        _mark_stage_complete(stage, dirty, city, stat, speaker_config=ctx.speaker_config)
        if not quiet:
            print(
                f"[enrich] stage done slug={city.slug} provider={city.provider} stage={stage.name} "
                f"ran={stat.ran} reused={stat.reused} queued={stat.skipped} "
                f"errors={len(stat.errors)} seconds={stat.seconds:.1f}",
                flush=True,
            )
        out.append(stat)
        # A provider throttle in a planner is the materialization attempt for this item. Continuing
        # to AudioStage would immediately repeat the same source-cache request and double-count one
        # failure, so stop after recording the backoff.
        if stat.rate_limited:
            break
    return out
