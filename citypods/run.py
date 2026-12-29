"""Build orchestration: source-level enrichment, per-feed rendering, and writing docs/.

Two phases per build:
  1. **Per source** (once, shared across a city's combined + per-board feeds): fetch episodes,
     assign stable uids, merge persisted records, (re-)host audio content-addressed by spec,
     and persist the record store. See citypods/records.py.
  2. **Per feed/slug**: filter the source's episodes to one body, cap, and — unless the
     feed_content_hash is unchanged and outputs already exist — render feeds/page/artwork.
"""

from __future__ import annotations

import collections
import faulthandler
import gc
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager as _contextmanager
from contextlib import nullcontext as _nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from citypods.archive_visibility import archive_policy_hash, is_archive_only, load_archive_index
from citypods.artwork import render_cover
from citypods.bodies import filter_by_body, source_body_filter, source_body_inclusions
from citypods.compute import DispatchCoordinator, make_compute
from citypods.compute.llm_lanes import lane_for
from citypods.compute.llm_submission_telemetry import record_producer_caps, record_stage_activity
from citypods.config import (
    RESERVED_PUBLIC_DIRS as _RESERVED_DOC_NAMES,
)
from citypods.config import (
    filter_city_configs,
    load_backlog_policy,
    load_city_configs,
    load_site_config,
)
from citypods.discovery.refresh import (
    dirty_uids as discovery_dirty_uids,
)
from citypods.discovery.refresh import (
    episode_input_fingerprints,
    load_refresh_state,
    next_poll_at,
    normalized_content_digest,
    refresh_due,
    save_refresh_state,
    token_from_dict,
    token_to_dict,
    tokens_equal,
)
from citypods.feeds import build_rss, chapters_json, chapters_url, has_items
from citypods.h16_identity import H16IdentityTracker
from citypods.http import HOST_LIMITER
from citypods.integrity import (
    REPAIR_AUDIO_REMATERIALIZE,
    REPAIR_TIMELINE_REPLAN,
    needs_timeline_audio_repair,
)
from citypods.media import (
    DEFAULT_AUDIO_CONCAT_TIMEOUT_SECONDS,
    DEFAULT_SOURCE_MEDIA_MAX_BYTES,
    CommandFfmpeg,
    FfmpegRunner,
    HostedKeysCache,
    ProviderTransportTelemetry,
    SourceCache,
    probe_hosted_audio_duration_seconds,
)
from citypods.membership import backfill_roll_calls, sync_city_membership
from citypods.models import (
    DEFAULT_FULL_ARTIFACT_EPISODES,
    DEFAULT_METADATA_RETENTION_EPISODES,
    AgendaRecord,
    City,
    Episode,
)
from citypods.ops.maintenance_leases import (
    CHAPTER_RECORD_WRITE_MAINTENANCE_LEASE_KEY,
    CompositeMaintenanceLease,
    MaintenanceLease,
    MaintenanceLeaseBusy,
)
from citypods.ops.maintenance_leases import (
    acquire as acquire_maintenance_lease,
)
from citypods.ops.workqueue import (
    build_manifest,
    load_manifest,
    order_cities_by_policy,
    overlay_leases,
    save_manifest,
)
from citypods.progress import PROGRESS, format_snapshot
from citypods.provider_chapter_titles import current_state
from citypods.provider_leases import DISTRIBUTED_PROVIDER_LEASES
from citypods.providers import get_provider
from citypods.providers.base import ProviderError, is_transient_provider_error
from citypods.publication_selection import (
    SelectionIndex,
    load_selection_index,
    select_feed_publication,
)
from citypods.records import (
    RESET_GUARDED_AGENDA_LINK_KEYS,
    assign_uids,
    attach_auxiliary_agenda_links,
    episode_to_record,
    feed_content_hash,
    load_calendar_records,
    load_records,
    meeting_page_hash,
    merge_calendar_backfill,
    merge_calendar_records,
    merge_persisted,
    migrate_legacy_manifests,
    open_audio_failure,
    pin_persisted_uids,
    project_body_retained_archive,
    project_calendar_records,
    protected_blocks_for_lane,
    reconcile_cross_feed_episodes,
    record_to_episode,
    rekey_claimed_aggregate_uids,
    save_calendar_records,
    save_records,
    source_key,
)
from citypods.resource_flag import resource_links_enabled
from citypods.resources import (
    MemoryReservation,
    NativeWorkGate,
    ResourceAdmission,
    current_snapshot,
    snapshot_string,
)
from citypods.search import build_search_index
from citypods.security import SecurityError
from citypods.seeds import merge_seed_episodes
from citypods.sharding import (
    create_shard_plan,
    episodes_for_shard,
    load_shard_plan,
    state_snapshot_fingerprint,
)
from citypods.site import (
    render_city_archive_page,
    render_city_page,
    render_city_request_page,
    render_index,
    render_meeting_page,
    render_redirect_feed,
    render_redirect_page,
    render_search_page,
    render_speaker_page,
    speaker_page_rows,
)
from citypods.speakers import valid_speaker_id
from citypods.stages import (
    ASR_PIPELINE_VERSION,
    LANE_STAGES,
    AgendaChapterCandidatesStage,
    ChapterBoundaryLocatorStage,
    ProviderChapterTitlesStage,
    StageContext,
    StageStats,
    _materialize_set,
    default_stages,
    enrich_stages,
    fold_locator_work_outcomes,
    judge_stages,
    r6_stages,
    r7_stages,
    render_stages,
    resources_stages,
    run_judge_across_sources,
    run_stages,
    slides_repair_pending,
    slides_stages,
    stage_is_dirty,
)
from citypods.state import (
    build_fingerprint,
    load_etag_cache,
    resolve_state_dir,
    save_etag_cache,
)
from citypods.statesync import (
    pull_state,
    push_asr_runtime_log_merged,
    push_calendar_records_merged,
    push_membership_merged,
    push_records_merged,
    push_refresh_state_merged,
    push_state,
    push_transcript_quality_log_merged,
    reconcile_state,
)
from citypods.storage import make_storage
from citypods.transcript_quality import load_quality_config, load_quality_routes

# Retention caps are supplied by config/site_config.yml.  DEFAULT_FULL_ARTIFACT_EPISODES and
# DEFAULT_METADATA_RETENTION_EPISODES (imported above from citypods.models, the single source of
# truth) remain a code fallback only for lightweight direct-call tests and orchestration doubles.
DEFAULT_MAX_ARCHIVE_AGE_YEARS = 1000.0
# Stages that run once per source over its whole retained episode list instead of once per episode.
# The judge stage (review/53) is here so its packets can span a source's episodes and its run caps
# are spent once per run, not re-created for every episode.
#
# `chapter_titles` is here (review/62 §14.21): the stage makes one `dispatch_job_batch` per call,
# so a per-episode call sent one Worker enqueue request per meeting. The 2026-12-02 run did exactly
# that against a full queue: thousands of one-job requests, each refused, ~6M Durable Object row
# reads. Per source it sends one bulk request for every meeting it has work for.
_SOURCE_STAGE_NAMES = frozenset({"links", "agenda_text", "minutes_text", "judge", "chapter_titles"})
_FAST_EXIT_RUN_EVENTS = {"push", "workflow_dispatch"}
# The judge lane's wall-clock budget when `defaults.judge_run_time_budget_minutes` is unset: its
# 2-hour cron interval, so the window (this x `budget_safety`) plus setup and the persistence tail
# ends before the next scheduled pass. The run-history record uses the same value.
JUDGE_RUN_TIME_BUDGET_MINUTES = 120

_RECORD_BACKED_LANES = frozenset(
    {
        "transcribe",
        "align",
        "diarize",
        "speaker-identity",
        "tag",
        "moments",
        "chapter-agenda",
        "chapter-locator",
        "chapter",
        "chapter-titles",
        "judge",
        "slides",
    }
)

# Lanes whose GitHub workflow the dispatch Worker triggers while keeping its own schedule as a
# fallback guarded by scripts/producer_schedule_guard.sh. A schedule run queued behind the
# dispatched run is that fallback waiting for its turn: yielding to it makes the guard see the
# yielded dispatched run as a recent success and skip the fallback too, so these lanes ignore
# queued schedule runs when deciding to yield. A newer push or manual run still supersedes.
_SCHEDULE_FALLBACK_LANES = frozenset(
    {
        "audio",
        "chapter-agenda",
        "chapter-locator",
        "chapter-titles",
        "judge",
        "moments",
        "tag",
    }
)

# Masks variable substrings (episode uids, hex ids, unit numbers, item counts) in a StageStats
# error message so repeated failures of the same *kind* collapse into one bucket instead of
# hundreds of visually-distinct strings -- mirrors how StageStats.defer_reasons already buckets
# deferrals by a stable reason token. Errors previously had no equivalent breakdown: a stage
# reporting hundreds of errors showed only a raw count and (until the cap below was raised) 3 raw
# samples, which is how a real bug (chapter-agenda/chapter-locator dispatching with no usable
# max_tokens) went unnoticed for a long time -- nothing surfaced *which* failure mode dominated.
_ERROR_REASON_VARIABLE_RE = re.compile(r"[0-9a-fA-F]{6,}|\d+")
# Stdout-only (this run's own build log), never fed into the JSONL telemetry artifact --
# llm_submission_telemetry.py's own module docstring says that file must never carry "prompts,
# results, ... or credentials", and a normalized error reason is still derived from model output.
_ERROR_SAMPLE_CAP = 10
# Tag jobs are handed to the Worker as soon as this many have gathered, or this long after the last
# submission, rather than only at the heavyweight state checkpoint. A bulk request carries up to
# the client's 1,000-job limit, so this is far below the cap and only bounds how long a runner holds
# work the Worker could already be pacing.
_TAG_EARLY_FLUSH_JOBS = 100
_TAG_EARLY_FLUSH_SECONDS = 30.0


def _error_reason(message: str) -> str:
    """Collapse one error message to a stable, coarse-grained bucket key."""
    return _ERROR_REASON_VARIABLE_RE.sub("#", message).strip()


class SourcePipeline:
    """Fetch + enrich each distinct source once per build and share the result across all of
    its per-board feeds. Work is serialized per source key (so N board feeds don't re-fetch /
    re-enrich the same source concurrently); different sources still run in parallel.

    Enrichment runs an ordered list of stages (see citypods/stages.py); audio is the only
    built-in stage today, but transcript/summary/chapters/links slot in without touching this.
    """

    def __init__(
        self,
        *,
        state_dir: Path,
        stages,
        ctx: StageContext,
        full_artifact_episodes: int,
        metadata_retention_episodes: int,
        max_archive_age_years: float = DEFAULT_MAX_ARCHIVE_AGE_YEARS,
        persist_records: bool = True,
        refresh_state: dict[str, dict] | None = None,
        refresh_ttl_hours: float = 0.0,
        refresh_full_days: float = 7.0,
    ):
        self.state_dir = state_dir
        self.stages = stages
        self.ctx = ctx
        self.full_artifact_episodes = full_artifact_episodes
        self.metadata_retention_episodes = metadata_retention_episodes
        self.max_archive_age_years = max_archive_age_years
        # One cutoff instant makes prospective planning and every incremental/final persistence
        # checkpoint use an identical age boundary, even during a long-running enrich job.
        self.retention_now = datetime.now(UTC)
        # The render phase writes only docs/: it persists no records, so a stale render push can't
        # clobber audio/transcripts written by the separate enrich workflow (review/12 §H6/H11b).
        self.persist_records = persist_records
        self.refresh_state = refresh_state if refresh_state is not None else {}
        self.refresh_ttl_hours = max(0.0, float(refresh_ttl_hours))
        self.refresh_full_days = max(0.0, float(refresh_full_days))
        self.h16_identity = H16IdentityTracker(
            storage=ctx.storage,
            max_kbps=ctx.max_kbps,
            loudness_profile=ctx.loudness_profile,
            processing_profile=ctx.audio_processing_profile,
            enabled=ctx.lane == "audio",
        )
        self._cache: dict[str, list[Episode]] = {}
        self._cache_cities: dict[str, City] = {}
        self._membership_synced: set[str] = set()
        # A companion's no-video rows live beside, but never inside, episodes.json.
        self._calendar_cache: dict[str, list[AgendaRecord]] = {}
        self._calendar_store: dict[str, dict[str, AgendaRecord]] = {}
        self._aggregate_persist: dict[str, list[Episode]] = {}
        self._notes: dict[str, str] = {}
        self._dirty_uids: dict[str, dict[str, str]] = {}
        # Each source's RESET_GUARDED_AGENDA_LINK_KEYS values as pulled at the START of this run
        # (fetch_merge's ``persisted``, before any stage touches them this run) — the audio lane's
        # push uses it to tell a stale carried-over links value apart from one this run actually
        # (re)derived, so a concurrent agenda/chapter maintenance reset's tombstone is never
        # resurrected. See ARCHITECTURE.md's maintenance-lease section and
        # records.merge_preserving_foreign's ``agenda_link_baseline``.
        self.agenda_link_baseline: dict[str, dict[str, dict[str, object]]] = {}
        self._locks: dict[str, threading.Lock] = collections.defaultdict(threading.Lock)
        self._guard = threading.Lock()
        # Per-stage cost totals across all sources this run (for run history / projection).
        self.stage_totals: dict[str, dict] = collections.defaultdict(
            lambda: {
                "ran": 0,
                "encoded": 0,
                "credited": 0,
                "aligned": 0,
                "transcribed": 0,
                "reused": 0,
                "backlog": 0,
                "seconds": 0.0,
                "bytes": 0,
                "errors": 0,
                "error_samples": [],
                "error_reasons": {},
                "rate_limited": 0,
                "asr_migration_copied": 0,
                "asr_migration_already_present": 0,
                "asr_migration_missing": 0,
                "asr_migration_regenerated": 0,
                "defer_reasons": {},
                "defer_samples": [],
                "quality_counts": {},
            }
        )

    def release_cached_records(self) -> None:
        """Drop hydrated source and calendar caches once finalize no longer needs them."""
        with self._guard:
            self._cache.clear()
            self._cache_cities.clear()
            self._calendar_cache.clear()
            self._calendar_store.clear()
            self._aggregate_persist.clear()

    def _hydrate_calendar(self, key: str) -> dict[str, AgendaRecord]:
        """Load and cache the durable calendar catalog for ``key``.

        Callers hold the corresponding source lock, so the store and list cache remain
        consistent with the on-disk calendar snapshot.
        """
        calendar = load_calendar_records(self.state_dir, key)
        self._calendar_store[key] = calendar
        self._calendar_cache[key] = list(calendar.values())
        return calendar

    def dirty_uids(self, key: str) -> frozenset[str] | None:
        """Return the source's changed UID set; ``None`` means legacy/unfiltered planning."""
        if key not in self._dirty_uids:
            return None
        return frozenset(self._dirty_uids[key])

    def _sync_membership(self, city: City) -> None:
        """Best-effort provider roster scrape once per city entity per run."""
        if not self.persist_records or self.ctx.dry_run or self.ctx.storage is None:
            return
        entity = city.city_entity or city.slug
        with self._guard:
            if entity in self._membership_synced:
                return
            self._membership_synced.add(entity)
        try:
            added = sync_city_membership(city, self.state_dir)
            if added:
                print(
                    f"[enrich] membership synced slug={city.slug} entity={entity} added={added}",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 — membership is additive and best-effort
            print(
                f"[enrich] membership failed slug={city.slug} entity={entity} error={exc}",
                flush=True,
            )

    def _backfill_roll_calls(self, city: City, records: dict) -> None:
        """Best-effort copy of stored minutes roll calls into the city's membership ledger."""
        if not self.persist_records or self.ctx.dry_run or self.ctx.storage is None:
            return
        entity = city.city_entity or city.slug
        try:
            added = backfill_roll_calls(self.state_dir, entity, records)
            if added:
                print(f"[enrich] roll calls recorded entity={entity} added={added}", flush=True)
        except Exception as exc:  # noqa: BLE001 — membership is additive and best-effort
            print(f"[enrich] roll calls failed entity={entity} error={exc}", flush=True)

    def _refresh_meta(
        self,
        key: str,
        *,
        token=None,
        fingerprints: dict[str, str] | None = None,
        outcome: str,
        dirty: dict[str, str] | None = None,
        error: str | None = None,
    ) -> None:
        previous = self.refresh_state.get(key) or {}
        current = dict(previous)
        timestamp = datetime.now(UTC).isoformat()
        current.update(
            {
                "last_attempt": timestamp,
                "validator_outcome": outcome,
                "last_success": timestamp
                if outcome in {"changed", "unchanged", "fetched"}
                else previous.get("last_success"),
                "next_poll_at": next_poll_at(ttl_hours=self.refresh_ttl_hours),
            }
        )
        if outcome in {"changed", "fetched"}:
            current["last_full_refresh"] = current["last_success"]
        if token is not None:
            current["change_token"] = token_to_dict(token)
        if fingerprints is not None:
            current["episode_fingerprints"] = fingerprints
            current["content_digest"] = normalized_content_digest(fingerprints)
        if dirty is not None:
            current["dirty_uids"] = dirty
            current["dirty_episode_count"] = len(dirty)
        if error:
            current["last_error"] = error
        else:
            current.pop("last_error", None)
        self.refresh_state[key] = current

    def _records_archive(self, city: City, key: str, persisted: dict) -> list[Episode]:
        episodes = merge_seed_episodes(city, [])
        assign_uids(city, episodes)
        episodes.extend(record_to_episode(rec) for rec in persisted.values())
        # A seed can collide with a persisted UID; preserve one deterministic row.
        by_uid = {ep.uid or ep.guid: ep for ep in episodes}
        archive = list(by_uid.values())
        self._cache_cities[key] = city
        self._hydrate_calendar(key)
        return archive

    def _cached_dirty(
        self, city: City, episodes: list[Episode], persisted: dict, metadata: dict
    ) -> dict[str, str]:
        previous = metadata.get("episode_fingerprints")
        if not isinstance(previous, dict):
            dirty = {
                ep.uid or ep.guid: "fingerprint_baseline_missing"
                for ep in episodes
                if ep.uid or ep.guid
            }
        else:
            # A validator-unchanged result is already the provider's assertion that its current
            # listing is unchanged. Do not compare the durable archive (which is intentionally
            # wider than the provider window) to the window-scoped baseline and dirty every
            # archived episode on each run.
            dirty = {}
        for uid, reason in self._backfill_dirty(city, episodes):
            dirty.setdefault(uid, reason)
        return dirty

    def _backfill_dirty(self, city: City, episodes: list[Episode]) -> list[tuple[str, str]]:
        """Keep every stage with incomplete/deferred output eligible after unchanged discovery."""
        result: list[tuple[str, str]] = []
        allowed = LANE_STAGES.get(self.ctx.lane)
        stages = tuple(stage for stage in self.stages if allowed is None or stage.name in allowed)
        for ep in episodes:
            uid = ep.uid or ep.guid
            if not uid:
                continue
            if ep.integrity:
                result.append((uid, "repair_requested"))
            for stage in stages:
                if stage_is_dirty(
                    stage,
                    ep,
                    city,
                    speaker_config=self.ctx.speaker_config,
                    judging_config=self.ctx.judging_config,
                    judge_audit_rows=self.ctx.judge_audit_rows,
                    tag_llm_enabled=bool(self.ctx.tag_backend),
                    embedded_chapters_enabled=self.ctx.embedded_chapter_overlays_enabled,
                    embedded_chapters_flame_enabled=self.ctx.embedded_chapters_flame_enabled,
                    embedded_chapters_mp3_kbps=self.ctx.embedded_chapters_mp3_kbps,
                    chapter_titles_transcript_fallback=self.ctx.chapter_titles_transcript_fallback,
                ):
                    result.append((uid, f"{stage.name}_incomplete"))
        return result

    def fetch_merge(self, city: City, key: str) -> tuple[object, list[Episode], dict, int]:
        """Fetch the source + merge persisted records + migrate legacy manifests. The cheap
        prepare step shared by ``enrich`` (per-source) and the global orchestrator (PR3).
        Returns ``(provider, episodes, persisted, seeded)``. ``ProviderError`` propagates."""
        provider = get_provider(city.provider)
        self._sync_membership(city)
        persisted = load_records(self.state_dir, key)
        self._backfill_roll_calls(city, persisted)
        # Snapshot BEFORE any stage below can touch it — see ``agenda_link_baseline``'s docstring
        # at __init__. `enrich()` calls `fetch_merge` at most once per source per run (cache-guarded
        # by `self._cache`), so this always reflects the state this run actually started from.
        self.agenda_link_baseline[key] = {
            uid: {k: (rec.get("links") or {}).get(k) for k in RESET_GUARDED_AGENDA_LINK_KEYS}
            for uid, rec in persisted.items()
        }
        metadata = self.refresh_state.get(key) or {}
        due = refresh_due(
            metadata,
            ttl_hours=self.refresh_ttl_hours,
            full_refresh_days=self.refresh_full_days,
        )
        token = None
        validator_error: str | None = None
        if not due and persisted:
            episodes = self._records_archive(city, key, persisted)
            dirty = self._cached_dirty(city, episodes, persisted, metadata)
            self._dirty_uids[key] = dirty
            print(
                f"[enrich] source refresh deferred slug={city.slug} provider={city.provider} "
                f"source={key} reason=ttl dirty={len(dirty)}",
                flush=True,
            )
            return provider, episodes, persisted, 0
        try:
            token = provider.detect_change(city.source)
        except ProviderError as exc:
            # A failed validator is not evidence of an unchanged source. Fall back to the full
            # listing; a later run retries the cheap probe.
            validator_error = str(exc)
            print(
                f"[enrich] source validator failed slug={city.slug} provider={city.provider} "
                f"source={key} error={exc}; falling back to fetch",
                flush=True,
            )
        cached_token = token_from_dict(metadata.get("change_token"))
        if validator_error is None and tokens_equal(token, cached_token) and persisted:
            episodes = self._records_archive(city, key, persisted)
            dirty = self._cached_dirty(city, episodes, persisted, metadata)
            self._dirty_uids[key] = dirty
            self._refresh_meta(
                key,
                token=token,
                fingerprints=None,
                outcome="unchanged",
                dirty=dirty,
            )
            print(
                f"[enrich] source unchanged slug={city.slug} provider={city.provider} "
                f"source={key} episodes={len(episodes)} dirty={len(dirty)}",
                flush=True,
            )
            return provider, episodes, persisted, 0

        episodes = merge_seed_episodes(city, provider.fetch_episodes(city.source))
        persisted_calendar = load_calendar_records(self.state_dir, key)
        fresh_calendar: list[AgendaRecord] = []
        if city.aux_provider and city.aux_source:
            try:
                aux_provider = get_provider(city.aux_provider)
                fetch_calendar_index = getattr(aux_provider, "fetch_calendar_index", None)
                if callable(fetch_calendar_index):
                    index = fetch_calendar_index(city.aux_source)
                    fresh_calendar = list(index.records)
                else:
                    fetch_agenda_index = getattr(aux_provider, "fetch_agenda_index", None)
                    source_records = (
                        fetch_agenda_index(city.aux_source)
                        if callable(fetch_agenda_index)
                        else aux_provider.fetch_episodes(city.aux_source)
                    )
                    fresh_calendar = [
                        record
                        if isinstance(record, AgendaRecord)
                        else AgendaRecord(
                            body=record.body or "",
                            title=record.title,
                            published=record.published,
                            links=dict(record.links or {}),
                        )
                        for record in source_records
                        if record.body
                    ]
                merge_calendar_backfill(episodes, fresh_calendar)
                print(
                    f"[enrich] companion fetched slug={city.slug} provider={city.aux_provider} "
                    f"source={key} records={len(fresh_calendar)} "
                    f"recorded={sum(bool(record.video_guid) for record in fresh_calendar)}",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 — a companion is strictly best-effort
                # A companion is additive: preserve its last-known calendar state and
                # never suppress primary archive discovery when it is temporarily down.
                print(
                    f"[enrich] companion failed slug={city.slug} provider={city.aux_provider} "
                    f"source={key} error={exc}",
                    flush=True,
                )
        assign_uids(city, fresh_calendar)
        calendar = project_calendar_records(
            merge_calendar_records(persisted_calendar, fresh_calendar),
            metadata_retention_episodes=self.metadata_retention_episodes,
        )
        # Calendar rows and fetched episodes must share their provider-independent UIDs before
        # UID-based matching. The later assignment remains intentional: an accepted, reviewed
        # title-date correction can change the derived date while uid_overrides preserve identity.
        assign_uids(city, episodes)
        attach_auxiliary_agenda_links(
            episodes,
            list(calendar.values()),
            allow_title_date_fallback=bool(city.source.get("published_is_upload_time")),
            uid_overrides=city.uid_overrides,
        )
        if city.aux_provider or calendar:
            self._calendar_store[key] = calendar
            self._calendar_cache[key] = list(calendar.values())
        print(
            f"[enrich] source fetched slug={city.slug} provider={city.provider} "
            f"source={key} episodes={len(episodes)}",
            flush=True,
        )
        assign_uids(city, episodes)
        pin_persisted_uids(city, episodes, persisted)
        if city.source.get("aggregate"):
            rekey_claimed_aggregate_uids(episodes, persisted)
        previous = self.refresh_state.get(key, {}).get("episode_fingerprints")
        previous_fingerprints = previous if isinstance(previous, dict) else {}
        current_fingerprints = episode_input_fingerprints(episodes)
        dirty = (
            discovery_dirty_uids(previous_fingerprints, current_fingerprints)
            if previous_fingerprints
            else {uid: "fingerprint_baseline_missing" for uid in current_fingerprints}
        )
        for uid, reason in self._backfill_dirty(city, episodes):
            dirty.setdefault(uid, reason)
        self._dirty_uids[key] = dirty
        self._refresh_meta(
            key,
            token=token,
            fingerprints=current_fingerprints,
            outcome="fetched" if not dirty else "changed",
            dirty=dirty,
            error=validator_error,
        )
        merge_persisted(episodes, persisted)
        self._cache_cities[key] = city
        if city.source.get("aggregate"):
            episodes, complete, reconciled = self.reconcile_aggregate(city, episodes)
            self._aggregate_persist[key] = complete
            if reconciled:
                print(
                    f"[enrich] cross-feed reconciled slug={city.slug} duplicates={reconciled}",
                    flush=True,
                )
        seeded = migrate_legacy_manifests(self.state_dir, episodes)
        self.h16_identity.capture(city, episodes)
        print(
            f"[enrich] source refresh slug={city.slug} provider={city.provider} source={key} "
            f"dirty={len(dirty)}",
            flush=True,
        )
        return provider, episodes, persisted, seeded

    def reconcile_aggregate(
        self, city: City, episodes: list[Episode]
    ) -> tuple[list[Episode], list[Episode], int]:
        """Reconcile an aggregate source against already-prepared dedicated feeds for its city."""
        canonical_by_key = {
            key: archive
            for key, archive in self._cache.items()
            if key != source_key(city)
            and (peer := self._cache_cities.get(key)) is not None
            and peer.city_entity == city.city_entity
            and peer.provider == city.provider
            and not peer.source.get("aggregate")
        }
        unique, complete, reconciled = reconcile_cross_feed_episodes(
            canonical_by_key.values(), episodes
        )
        if reconciled and self.persist_records and not self.ctx.dry_run:
            # The aggregate may carry links absent from a dedicated view. Persist those link-only
            # enrichments back to the canonical source store without changing its UID or audio key.
            for key, archive in canonical_by_key.items():
                save_records(
                    self.state_dir,
                    key,
                    {episode.uid: episode_to_record(episode) for episode in archive if episode.uid},
                )
        return unique, complete, reconciled

    def fetch_merge_from_records(
        self, city: City, key: str, reason: Exception | None = None
    ) -> tuple[object, list[Episode], dict, int]:
        """Prepare a source directly from the persisted archive.

        Downstream record-backed enrichment lanes (transcribe, align, tag, moments, chapter
        extraction/locator) operate on already-hosted audio and stored documents in
        ``episodes.json``; they do not need fresh provider metadata to enrich existing records.
        Loading that archive first keeps their bounded work window for the actual backlog instead
        of spending it scraping every provider. Fresh observations remain the audio/render lanes'
        responsibility and are merged into the same append-only archive before the next run.
        """
        provider = get_provider(city.provider)
        persisted = load_records(self.state_dir, key)
        if not persisted:
            detail = f": {reason}" if reason is not None else ""
            raise ProviderError(f"no persisted archive for record-backed lane{detail}") from reason
        episodes = [record_to_episode(rec) for rec in persisted.values()]
        self._hydrate_calendar(key)
        if reason is not None:
            self._notes[key] = f"stale provider fetch failed: {reason}"
        print(
            f"[enrich] source records slug={city.slug} provider={city.provider} "
            f"source={key} archive={len(episodes)}"
            f"{f' fallback_reason={reason}' if reason is not None else ''}",
            flush=True,
        )
        return provider, episodes, persisted, 0

    def accumulate_stats(self, stats: list) -> None:
        """Fold a ``run_stages`` result into the run-wide per-stage totals (thread-safe)."""
        with self._guard:
            for s in stats:
                t = self.stage_totals[s.name]
                t["ran"] += s.ran
                t["encoded"] += s.encoded
                t["credited"] += s.credited
                t["aligned"] += s.aligned
                t["transcribed"] += s.transcribed
                t["reused"] += s.reused
                t["backlog"] += s.skipped
                t["seconds"] += s.seconds
                t["bytes"] += s.bytes_written
                t["errors"] += len(s.errors)
                if s.errors and len(t["error_samples"]) < _ERROR_SAMPLE_CAP:
                    remaining = _ERROR_SAMPLE_CAP - len(t["error_samples"])
                    t["error_samples"].extend(s.errors[:remaining])
                for message in s.errors:
                    reason = _error_reason(message)
                    t["error_reasons"][reason] = t["error_reasons"].get(reason, 0) + 1
                t["rate_limited"] += s.rate_limited
                t["asr_migration_copied"] += s.asr_migration_copied
                t["asr_migration_already_present"] += s.asr_migration_already_present
                t["asr_migration_missing"] += s.asr_migration_missing
                t["asr_migration_regenerated"] += s.asr_migration_regenerated
                for reason, count in s.defer_reasons.items():
                    t["defer_reasons"][reason] = t["defer_reasons"].get(reason, 0) + count
                if s.defer_samples and len(t["defer_samples"]) < 5:
                    t["defer_samples"].extend(s.defer_samples[: 5 - len(t["defer_samples"])])
                for outcome, count in s.quality_counts.items():
                    t["quality_counts"][outcome] = t["quality_counts"].get(outcome, 0) + count

    def h16_availability_summary(self) -> dict:
        """Census of durable media-availability verdicts across this run's known catalog (H16 PR3).

        Counted over the per-source archives the run loaded, so it reflects the current
        classification (persisted verdicts + this run's fresh ones), not just freshly-touched
        episodes. ``withheld`` is the count kept out of feeds; ``by_state`` breaks down the
        effective state (operator overrides included)."""
        by_state: dict[str, int] = collections.defaultdict(int)
        withheld = 0
        classified = 0
        seen: set[str] = set()
        with self._guard:
            archives = list(self._cache.values())
        for episodes in archives:
            for ep in episodes:
                av = ep.media_availability
                if av is None:
                    continue
                # One verdict per stable uid (a meeting may appear under several source views).
                marker = ep.uid or ep.guid
                if marker in seen:
                    continue
                seen.add(marker)
                classified += 1
                by_state[av.effective_state()] += 1
                if av.is_withheld():
                    withheld += 1
        return {
            "classified": classified,
            "withheld": withheld,
            "by_state": dict(sorted(by_state.items())),
        }

    def persist_source(
        self, key: str, episodes: list[Episode], persisted: dict, *, notes: list[str]
    ) -> list[Episode]:
        """Build + persist the append-only record store for one source, cache the rendered
        archive, and return it. Shared by ``enrich`` and the global orchestrator (PR3)."""
        # Copy notes so a repeat persist of the same source (GH#377 incremental persistence: once
        # after the audio pass, again after the transcript pass) doesn't append "{n} archived"
        # twice to the caller's list — keeps repeat persistence idempotent.
        notes = list(notes)
        self.h16_identity.verify(key, episodes)
        # Append-only archive (issue #109): merge this run's freshly-enriched records over
        # the persisted store (fresh wins on uid) instead of replacing it, so a meeting that
        # left the provider window keeps its record + audio. Bounded by the (high) retention
        # caps so it never grows truly unbounded.
        fresh = {ep.uid: episode_to_record(ep) for ep in episodes if ep.uid}
        # DIAGNOSTIC (agenda-extraction storage-recall investigation -- see the `_store_document`/
        # AgendaTextStage notes in stages.py): a fresh links[*_artifact_key] mutation has been
        # confirmed to happen in memory (logged there) but not to survive to the persisted B2
        # record. This checkpoint (and the "combined" one below) bisects whether the value is
        # already gone by the time it reaches this function's own merge machinery, or is still
        # correct here and gets lost later (push_records_merged). Bounded to genuinely new
        # artifact keys this run -- tracks each stage's own low `ran` count, never the full
        # backlog, so it never fires for the steady-state "reused" majority. Remove once
        # root-caused.
        _diag_new_artifact_keys: dict[str, dict[str, str]] = {}
        for uid, rec in fresh.items():
            old_links = (persisted.get(uid) or {}).get("links") or {}
            new_links = rec.get("links") or {}
            added = {
                k: v
                for k, v in new_links.items()
                if k.endswith("_artifact_key") and old_links.get(k) != v
            }
            if added:
                _diag_new_artifact_keys[uid] = added
                print(
                    f"[persist_source] checkpoint=fresh source={key} uid={uid} "
                    f"new_artifact_keys={added}",
                    flush=True,
                )
        combined = project_body_retained_archive(
            persisted,
            fresh,
            full_artifact_episodes=self.full_artifact_episodes,
            metadata_retention_episodes=self.metadata_retention_episodes,
            max_age_years=self.max_archive_age_years,
            now=self.retention_now,
        )
        for uid, added in _diag_new_artifact_keys.items():
            combined_links = (combined.get(uid) or {}).get("links") or {}
            actual = {k: combined_links.get(k) for k in added}
            print(
                f"[persist_source] checkpoint=combined source={key} uid={uid} "
                f"expected={added} actual={actual} match={actual == added}",
                flush=True,
            )
        archived = len(combined) - len(fresh)
        if archived > 0:
            notes.append(f"{archived} archived")
        if not self.ctx.dry_run and self.persist_records:
            save_records(self.state_dir, key, combined)
            if key in self._calendar_store:
                save_calendar_records(self.state_dir, key, self._calendar_store[key])

        # Render from the full archive: prefer this run's in-memory enriched Episode for a
        # uid, else rehydrate a persisted-only one (dropped from the provider window).
        fetched_by_uid = {ep.uid: ep for ep in episodes if ep.uid}
        archive = [
            fetched_by_uid.get(uid) or record_to_episode(rec) for uid, rec in combined.items()
        ]
        self._cache[key] = archive
        self._notes[key] = ", ".join(notes)
        return archive

    def enrich(self, city: City) -> list[Episode]:
        key = source_key(city)
        with self._guard:
            lock = self._locks[key]
        with lock:
            if key in self._cache:
                print(
                    f"[enrich] source cache-hit slug={city.slug} "
                    f"provider={city.provider} source={key}",
                    flush=True,
                )
                return self._cache[key]
            if self.ctx.lane == "moments":
                rollout = (self.ctx.moment_evaluation_config or {}).get(
                    "rollout_meeting_families"
                ) or []
                family = str(city.extra.get("meeting_family") or "default")
                if rollout and family not in rollout:
                    print(
                        f"[enrich] moments skip non-rollout family={family} slug={city.slug}",
                        flush=True,
                    )
                    self._cache[key] = []
                    return []
            t0 = time.perf_counter()
            thread_name = threading.current_thread().name
            print(
                f"[enrich] source start slug={city.slug} provider={city.provider} "
                f"source={key} thread={thread_name}",
                flush=True,
            )
            provider, episodes, persisted, seeded = self.fetch_merge(city, key)
            persist_episodes = self._aggregate_persist.pop(key, episodes)
            retained_episodes = _retained_working_set(
                self,
                city,
                episodes,
                persist_episodes,
                persisted,
                None,
            )
            work_episodes = _retained_working_set(
                self,
                city,
                episodes,
                persist_episodes,
                persisted,
                self.dirty_uids(key),
            )
            if self.ctx.lane != "audio":
                _normalize_episode_durations_for_dispatch(
                    key,
                    work_episodes,
                    storage=self.ctx.storage,
                    ffmpeg_binary=getattr(self.ctx.ffmpeg, "binary", "ffmpeg"),
                    allow_probe=not self.ctx.dry_run,
                    stop=self.ctx.stop,
                )
            stats: list = []
            for stage in self.stages:
                target = retained_episodes if stage.name in _SOURCE_STAGE_NAMES else work_episodes
                stats.extend(run_stages(provider, city, target, [stage], self.ctx))
            notes = [s.note() for s in stats if s.note()]
            self.accumulate_stats(stats)
            if seeded:
                notes.append(f"{seeded} legacy")
            archive = self.persist_source(key, persist_episodes, persisted, notes=notes)
            if city.source.get("aggregate"):
                # The durable source archive retains suppressed observations, while callers
                # receive the aggregate's deduplicated public projection.
                self._cache[key] = episodes
                archive = episodes
            elapsed = time.perf_counter() - t0
            print(
                f"[enrich] source done slug={city.slug} provider={city.provider} source={key} "
                f"archive={len(archive)} seconds={elapsed:.1f}",
                flush=True,
            )
            return archive

    def note(self, city: City) -> str:
        return self._notes.get(source_key(city), "")

    def calendar_records(self, city: City) -> list[AgendaRecord]:
        """Return the source's durable non-podcast calendar catalog for this feed."""
        key = source_key(city)
        with self._guard:
            lock = self._locks[key]
        with lock:
            if key not in self._calendar_cache:
                self._hydrate_calendar(key)
            return self._calendar_cache[key]

    def render_from_records(self, city: City) -> list[Episode]:
        """Load the city's last-known archive from the record store with **no provider connection**
        — the ``--no-refresh`` render path (PR preview). Unlike :meth:`archive_from_records` (the
        transient-failure fallback, which errors on an empty store), an empty store here is fine and
        returns ``[]`` (renders an empty feed). No enrich stages, no persist."""
        key = source_key(city)
        with self._guard:
            lock = self._locks[key]
        with lock:
            if key in self._cache:
                return self._cache[key]
            records = load_records(self.state_dir, key)
            archive = [record_to_episode(rec) for rec in records.values()]
            if city.source.get("aggregate"):
                archive = [
                    episode
                    for episode in archive
                    if not (episode.integrity or {}).get("aggregate_suppressed")
                ]
            self._cache[key] = archive
            self._hydrate_calendar(key)
            return archive

    def archive_from_records(self, city: City, reason: Exception) -> list[Episode]:
        """Render fallback for transient provider fetch failures.

        The production render phase should prefer publishing the last known-good archive over
        failing the whole Pages deploy when one provider endpoint times out. Heavy enrich/all
        phases still fetch live data and report failures normally.
        """
        key = source_key(city)
        with self._guard:
            lock = self._locks[key]
        with lock:
            if key in self._cache:
                print(
                    f"[render] source cache-hit stale slug={city.slug} "
                    f"provider={city.provider} source={key}",
                    flush=True,
                )
                return self._cache[key]
            records = load_records(self.state_dir, key)
            if not records:
                raise ProviderError(str(reason)) from reason
            archive = [record_to_episode(rec) for rec in records.values()]
            if city.source.get("aggregate"):
                archive = [
                    episode
                    for episode in archive
                    if not (episode.integrity or {}).get("aggregate_suppressed")
                ]
            self._cache[key] = archive
            self._hydrate_calendar(key)
            self._notes[key] = f"stale provider fetch failed: {reason}"
            print(
                f"[render] source stale slug={city.slug} provider={city.provider} "
                f"source={key} archive={len(archive)} reason={reason}",
                flush=True,
            )
            return archive


@dataclass
class CityResult:
    slug: str
    status: str  # "built" | "skipped" | "error"
    episode_count: int = 0
    detail: str = ""
    has_audio: bool = True
    has_video: bool = False


def _run_bounded(
    pool: ThreadPoolExecutor,
    fn: Callable[[object], object],
    items,
    *,
    max_pending: int,
    on_progress: Callable[[], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> None:
    """Run *fn* over an iterator with a rolling submission window.

    ``ThreadPoolExecutor.map`` eagerly submits the entire iterable.  That is harmless for
    cheap bookkeeping, but it obscures backpressure for audio work and makes it too easy for
    a future implementation to prefetch far beyond what downstream materialization can drain.
    Keep only a bounded number of futures submitted and refill immediately as each one finishes;
    the producer never waits for the whole current batch to drain.

    ``on_progress``, if given, runs after each drain cycle -- always from this function's own
    (calling) thread and never concurrently with itself. Used for periodic mid-pass checkpointing
    on passes with no natural end-of-phase persist boundary (see the `tag` lane's checkpoint push
    in ``_run_enrich_global_queue``).

    ``stop``, if given, tells the coordinator to stop refilling the submission window once triggered
    (wall-clock budget expired, newer build queued, or producer quotas exhausted). In-flight tasks
    are drained cleanly before this function exits.

    **The submission window is refilled BEFORE ``on_progress`` runs, not after.** ``on_progress``
    is not necessarily cheap: the tag lane's checkpoint measured **272s and 589s** against a
    180-second interval in production (run #72, 2026-09-04), dominated by the durable state push
    (225s then 555s) rather than the local record persist (47s then 34s). Refilling afterwards meant
    the pool sat at whatever depth the drain left it -- often empty -- for that entire window, so
    a lane with eight workers completed *one* item per ~250-second cycle and spent ~90% of a
    three-hour run with idle workers (runs #70/#71/#72, 2026-09-03/04: one `stage start`, one
    `stage done`, then 229 seconds of nothing but heartbeats, repeatedly). Filling first keeps the
    workers busy across the checkpoint.

    This does not change *whether* ``fn`` runs concurrently with ``on_progress`` -- ``wait``
    returns on the FIRST completion, so siblings were always still running -- only how many. A
    callback that mutates state the running ``fn`` also touches must already tolerate that;
    ``_persist_all``'s record merge is append-only and idempotent for exactly this reason.
    """
    iterator = iter(items)
    pending: set = set()

    def _fill() -> None:
        if stop is not None and stop():
            return
        while len(pending) < max(1, max_pending):
            if stop is not None and stop():
                return
            try:
                item = next(iterator)
            except StopIteration:
                return
            pending.add(pool.submit(fn, item))

    _fill()
    while pending:
        done, pending = wait(pending, return_when=FIRST_COMPLETED)
        for future in done:
            future.result()
        _fill()
        if on_progress is not None:
            on_progress()


@dataclass
class DurationNormalizationStats:
    normalized_from_probe: int = 0
    fallback_from_timeline: int = 0
    probe_failed: int = 0
    missing_after_normalization: int = 0


def _normalize_episode_durations_for_dispatch(
    source_key: str,
    episodes: list[Episode],
    *,
    storage,
    ffmpeg_binary: str,
    allow_probe: bool,
    stop: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> DurationNormalizationStats:
    """Heal missing served durations before transcript dispatch/work planning."""
    from citypods.durations import episode_served_duration_seconds, set_served_duration_seconds

    emit = log or (lambda msg: print(msg, flush=True))
    stats = DurationNormalizationStats()
    for ep in episodes:
        if episode_served_duration_seconds(ep) is not None:
            continue
        uid = ep.uid or ep.guid
        normalized = False
        probe_attempted = False
        if allow_probe and ep.hosted_audio_url and ep.audio_key:
            if stop is not None and stop():
                break
            probe_attempted = True
            try:
                probed, basis = probe_hosted_audio_duration_seconds(
                    storage,
                    ep.audio_key,
                    ffmpeg_binary=ffmpeg_binary,
                )
            except Exception:
                probed, basis = None, "probe-exception"
            if probed is not None and probed > 0:
                set_served_duration_seconds(ep, probed)
                stats.normalized_from_probe += 1
                emit(
                    f"duration_normalized_from_probe source={source_key} uid={uid} "
                    f"seconds={probed:.3f} basis={basis or 'probe'}"
                )
                normalized = True
            elif probe_attempted:
                stats.probe_failed += 1
                emit(
                    f"duration_probe_failed source={source_key} uid={uid} "
                    f"basis={basis or 'probe-failed'}"
                )
        if not normalized and episode_served_duration_seconds(ep) is None:
            stats.missing_after_normalization += 1
            emit(
                f"duration_missing_after_normalization source={source_key} uid={uid} "
                f"hosted={bool(ep.hosted_audio_url)} "
                f"timeline={bool(ep.timeline and ep.timeline.segments)}"
            )
    return stats


def _city_outputs_exist(output_dir: Path, slug: str) -> bool:
    # audio_feed.xml is the always-present feed (video may be absent for HLS providers).
    return (output_dir / slug / "audio_feed.xml").exists()


def _process_city(
    city: City,
    base_url: str,
    output_dir: Path,
    cache: dict,
    request_delay: float,
    dry_run: bool,
    pipeline: SourcePipeline,
    site_config: dict,
    fingerprint: str,
    render: bool = True,
    no_refresh: bool = False,
    *,
    selection_index: SelectionIndex | None = None,
) -> tuple[CityResult, dict | None]:
    """Enrich the city (runs the pipeline's stages) and, when ``render`` is set, write its feeds/
    pages. In the enrich phase ``render`` is False: the expensive stages still run and persist via
    ``pipeline.enrich``, but ``docs/`` is left untouched. When ``no_refresh`` is set (render phase
    only), the city is rendered purely from the record store with no provider connection at all (PR
    preview). Returns the result and the new render-cache entry (or None to leave it unchanged)."""
    if request_delay and not no_refresh and city.lifecycle.polls_provider():
        time.sleep(request_delay)

    if no_refresh or not city.lifecycle.polls_provider():
        # PR preview: render from the last-known archive, no provider fetch (immune to outages).
        # Retired feeds use the same path in every phase: preserve public history while making
        # the lifecycle promise that their upstream provider is never polled.
        episodes = pipeline.render_from_records(city)
    else:
        try:
            episodes = pipeline.enrich(city)
        except ProviderError as exc:
            if render:
                try:
                    episodes = pipeline.archive_from_records(city, exc)
                except ProviderError:
                    return CityResult(city.slug, "error", detail=str(exc)), None
            else:
                return CityResult(city.slug, "error", detail=str(exc)), None
        except SecurityError as exc:
            # SecurityError: a source/redirect URL was blocked by the SSRF gate (audit #S1) —
            # treat as a per-city error so one bad submission can't fail the whole build.
            return CityResult(city.slug, "error", detail=str(exc)), None

    if render:
        try:
            _validate_publication_note_identities(city, episodes)
        except ValueError as exc:
            return CityResult(city.slug, "error", detail=str(exc)), None

    # Filter the shared source archive to this feed's body, then cap to the most-recent
    # max_episodes (a feed never shows more; the archive itself retains far more — issue #109).
    archived = len(episodes)
    body_filter = source_body_filter(city.source)
    body_inclusions = source_body_inclusions(city.source)
    retained_eps = sorted(
        filter_by_body(episodes, body_filter, body_inclusions),
        key=lambda e: e.published,
        reverse=True,
    )
    raw_retained_eps = retained_eps
    selection_hash = None
    visibility_hash = None
    hidden_recording_guids = set()
    if render:
        selection_index = selection_index or load_selection_index([city])
        if any(group.feed_slug == city.slug for group in selection_index.groups):
            plan = select_feed_publication(
                selection_index,
                city,
                retained_eps,
                load_records(pipeline.state_dir, source_key(city)),
            )
            if plan.held:
                detail = "; ".join(str(diagnostic) for diagnostic in plan.diagnostics)
                print(f"publication selection held {city.slug}: {detail}", flush=True)
                previous_dir = output_dir / city.slug
                return (
                    CityResult(
                        city.slug,
                        "held",
                        detail=detail,
                        has_audio=(previous_dir / "audio_feed.xml").is_file(),
                        has_video=(previous_dir / "video_feed.xml").is_file(),
                    ),
                    None,
                )
            retained_eps = list(plan.public_items)
            selection_hash = plan.policy_hash
            fingerprint = hashlib.sha256(
                json.dumps(
                    [fingerprint, selection_hash, plan.selected_uids], separators=(",", ":")
                ).encode()
            ).hexdigest()
        archive_index = load_archive_index(list(selection_index.owners.values()))
        visibility_hash = archive_policy_hash(archive_index, source_key(city))
        try:
            hidden_recording_guids = {
                ep.guid for ep in episodes if is_archive_only(archive_index, source_key(city), ep)
            }
            retained_eps = [
                ep
                for ep in retained_eps
                if not is_archive_only(archive_index, source_key(city), ep)
            ]
        except ValueError as exc:
            return CityResult(city.slug, "error", detail=str(exc)), None
        if visibility_hash is not None:
            fingerprint = hashlib.sha256(
                json.dumps([fingerprint, visibility_hash], separators=(",", ":")).encode()
            ).hexdigest()
    calendar_records = sorted(
        filter_by_body(pipeline.calendar_records(city), body_filter, body_inclusions),
        key=lambda record: record.published,
        reverse=True,
    )
    calendar_records = [
        record
        for record in calendar_records
        if not record.video_guid or record.video_guid not in hidden_recording_guids
    ]
    raw_retained_eps = _project_publication_notes(city, raw_retained_eps)
    retained_eps = _project_publication_notes(city, retained_eps)
    feed_eps = retained_eps[: city.max_episodes]
    detail = f"{archived} archived"
    if archived > len(feed_eps):
        detail += f", {len(feed_eps)} after filter/cap"
    note = pipeline.note(city)
    if note:
        detail += f", {note}"

    has_audio = has_items(feed_eps, "audio")
    has_video = has_items(feed_eps, "video")

    # Enrich phase: the expensive stages already ran and persisted inside ``pipeline.enrich`` above;
    # we don't render or touch the render-cache. Return a result for logging / run history.
    if not render:
        return (
            CityResult(
                city.slug,
                "built",
                episode_count=len(feed_eps),
                detail=detail,
                has_audio=has_audio,
                has_video=has_video,
            ),
            None,
        )

    defaults = site_config.get("defaults", {}) if isinstance(site_config, dict) else {}
    meeting_pages_enabled = bool(defaults.get("meeting_pages", True))
    include_generated_chapters = bool(site_config.get("generated_chapters_enabled", False))
    include_reference_overlays = bool(site_config.get("reference_chapter_overlays_enabled", False))
    # review/62 §13.5: serving the chaptered MP3 (enclosure, chapters JSON, notes TOC) needs both
    # the renderer flag and the overlay serving flag.
    serve_embedded_chapters = include_reference_overlays and bool(
        site_config.get("embedded_chapter_overlays_enabled", False)
    )
    resource_links_on = resource_links_enabled(site_config)

    # feed_content_hash drives the re-render skip: hash the render-relevant fields + build
    # fingerprint. Unchanged + outputs present -> skip the (re-)render entirely. (Audio is a
    # separate concern, gated by audio_spec_hash inside materialize_audio.)
    content_hash = feed_content_hash(
        feed_eps,
        fingerprint,
        include_generated_chapters=include_generated_chapters,
        include_reference_overlays=include_reference_overlays,
        include_resource_links=resource_links_on,
        include_embedded_chapters=serve_embedded_chapters,
    )
    new_entry = {"content_hash": content_hash}
    cache_entry = cache.get(city.slug)
    feed_unchanged = (
        cache_entry is not None
        and cache_entry.get("content_hash") == content_hash
        and _city_outputs_exist(output_dir, city.slug)
    )
    meeting_outputs_changed = False

    if not dry_run:
        city_dir = output_dir / city.slug
        city_dir.mkdir(parents=True, exist_ok=True)
        if meeting_pages_enabled:
            page_cache = {}
            if isinstance(cache_entry, dict):
                page_cache = dict(cache_entry.get("meeting_pages") or {})
            rendered_page_cache = _write_meeting_pages(
                city_dir,
                city,
                raw_retained_eps,
                base_url,
                site_config,
                page_cache,
                include_generated_chapters=include_generated_chapters,
                include_reference_overlays=include_reference_overlays,
            )
            new_entry["meeting_pages"] = rendered_page_cache
            meeting_outputs_changed = rendered_page_cache != page_cache
            speaker_rows = speaker_page_rows(city, retained_eps, base_url)
            speakers_dir = city_dir / "speakers"
            wanted_speakers = {
                speaker_id for speaker_id in speaker_rows if valid_speaker_id(speaker_id)
            }
            for speaker_id, person in speaker_rows.items():
                if not valid_speaker_id(speaker_id):
                    continue
                target = speakers_dir / speaker_id
                target.mkdir(parents=True, exist_ok=True)
                (target / "index.html").write_text(render_speaker_page(city, person, base_url))
            if speakers_dir.exists():
                for child in speakers_dir.iterdir():
                    if child.is_dir() and child.name not in wanted_speakers:
                        import shutil

                        shutil.rmtree(child)
            archive_hash = _city_archive_hash(
                city,
                retained_eps,
                calendar_records,
                base_url,
                selection_hash=selection_hash,
                archive_hash=visibility_hash,
            )
            new_entry["archive_hash"] = archive_hash
            if cache_entry is None or cache_entry.get("archive_hash") != archive_hash:
                meeting_outputs_changed = True
                archive_dir = city_dir / "archive"
                archive_dir.mkdir(parents=True, exist_ok=True)
                (archive_dir / "index.html").write_text(
                    render_city_archive_page(
                        city,
                        base_url,
                        retained_eps,
                        calendar_records=calendar_records,
                        site_config=site_config,
                    )
                )
        if feed_unchanged and not meeting_outputs_changed:
            return (
                CityResult(
                    city.slug,
                    "skipped",
                    episode_count=len(feed_eps),
                    detail=detail + ", unchanged",
                    has_audio=has_audio,
                    has_video=has_video,
                ),
                new_entry,
            )

        _write_chapter_sidecars(
            city_dir,
            city,
            raw_retained_eps
            if selection_hash is not None or visibility_hash is not None
            else feed_eps,
            base_url,
            include_generated_chapters=include_generated_chapters,
            include_reference_overlays=include_reference_overlays,
            embedded_chapters=serve_embedded_chapters,
        )
        # A valid selection must replace stale alternate items even without playable audio.
        if has_audio or selection_hash is not None or visibility_hash is not None:
            (city_dir / "audio_feed.xml").write_text(
                build_rss(
                    city,
                    feed_eps,
                    "audio",
                    base_url,
                    meeting_pages=meeting_pages_enabled,
                    include_generated_chapters=include_generated_chapters,
                    resource_links=resource_links_on,
                    embedded_chapters=serve_embedded_chapters,
                )
            )
        if has_video:
            (city_dir / "video_feed.xml").write_text(
                build_rss(
                    city,
                    feed_eps,
                    "video",
                    base_url,
                    meeting_pages=meeting_pages_enabled,
                    include_generated_chapters=include_generated_chapters,
                    resource_links=resource_links_on,
                    embedded_chapters=serve_embedded_chapters,
                )
            )
        else:
            (city_dir / "video_feed.xml").unlink(missing_ok=True)
        # Cover art: never overwrite a hand-committed artwork.jpg. Wordmark = the
        # deployment's domain (config-driven, so forks brand their own covers).
        artwork = city_dir / "artwork.jpg"
        if not artwork.exists():
            wordmark = (site_config.get("custom_domain") or "").removeprefix("www.")
            render_cover(city, artwork, wordmark=wordmark)
        (city_dir / "index.html").write_text(
            render_city_page(
                city,
                base_url,
                feed_eps,
                site_config=site_config,
                has_audio=has_audio,
                has_video=has_video,
                meeting_pages=meeting_pages_enabled,
            )
        )
        (city_dir / "meta.json").write_text(
            json.dumps(
                {
                    "slug": city.slug,
                    "episodes": len(feed_eps),
                    "has_audio": has_audio,
                    "has_video": has_video,
                },
                indent=2,
            )
            + "\n"
        )

    return (
        CityResult(
            city.slug,
            "built",
            episode_count=len(feed_eps),
            detail=detail,
            has_audio=has_audio,
            has_video=has_video,
        ),
        new_entry,
    )


def _validate_publication_note_identities(city: City, episodes: list[Episode]) -> None:
    """Fail closed if a configured note UID is present with a different provider identity."""
    if not city.publication_notes:
        return
    configured = {entry["uid"]: entry["provider_guid"] for entry in city.publication_notes}
    for episode in episodes:
        expected = configured.get(episode.uid or "")
        if expected is not None and episode.guid != expected:
            raise ValueError(
                f"publication note identity mismatch for UID {episode.uid}: "
                f"expected provider GUID {expected!r}, got {episode.guid!r}"
            )


def _project_publication_notes(city: City, episodes: list[Episode]) -> list[Episode]:
    """Return feed-local shallow copies carrying approved presentation-only notes."""
    if not city.publication_notes:
        return episodes
    by_uid = {entry["uid"]: entry["note"] for entry in city.publication_notes}
    guid_by_uid = {entry["uid"]: entry["provider_guid"] for entry in city.publication_notes}
    return [
        replace(episode, publication_note=by_uid[episode.uid])
        if episode.uid in by_uid and episode.guid == guid_by_uid[episode.uid]
        else episode
        for episode in episodes
    ]


def _try_preload_asr_model(defaults: dict, *, lane: str | None = None) -> None:
    """Pre-load the Whisper model into the process-level cache before workers start.

    Loading the float16 model peaks at ~5.5 GB RAM (float16 → float32 intermediate
    → int8 quantisation).  Doing this before the ``ThreadPoolExecutor`` opens means
    that peak resolves to the int8 steady-state (~800 MB) before any ffmpeg subprocesses
    are spawned — preventing OOM when high audio-encode concurrency coincides with model
    loading.

    ``lane`` selects which single model to warm so the two never co-load on a sharded runner
    (H6b): ``"align"`` pre-loads the WhisperX known-text alignment model; ``"transcribe"`` /
    ``None`` (the
    combined enrich) pre-load the faster-whisper transcription model.
    """
    if not defaults.get("asr_enabled", True):
        return
    try:
        import math

        from citypods import asr as asr_mod

        model = str(defaults.get("asr_model", "large-v3-turbo"))
        compute_type = str(defaults.get("asr_compute_type", "int8"))
        asr_workers = int(defaults.get("asr_workers", 1))
        cpu_threads = max(1, math.ceil((os.cpu_count() or 4) / asr_workers))
        if lane == "align":
            align_model = str(defaults.get("asr_alignment_model", "WAV2VEC2_ASR_BASE_960H"))
            language = str(defaults.get("asr_language", "en"))
            print(
                f"[asr] pre-loading WhisperX align model {align_model} ({cpu_threads}t)…",
                flush=True,
            )
            asr_mod.load_alignment_model(align_model, language, cpu_threads)
        else:
            print(f"[asr] pre-loading {model} ({compute_type}, {cpu_threads} threads)…", flush=True)
            asr_mod.load_model(model, compute_type, cpu_threads)
        print("[asr] model ready — worker pool starting", flush=True)
    except Exception as exc:  # noqa: BLE001
        # Non-fatal: TranscriptStage will attempt load again per-source and record the error.
        print(f"[asr] pre-load failed (non-fatal): {exc}", flush=True)


def _resource_snapshot(root: Path) -> str:
    return snapshot_string(root)


def _heartbeat_interval_seconds() -> float:
    raw = os.environ.get("CITYPODS_HEARTBEAT_SECONDS")
    if raw is None:
        return 60.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 60.0


def _stall_dump_seconds() -> float:
    """No-progress threshold after which the heartbeat dumps thread stacks (0 disables)."""
    raw = os.environ.get("CITYPODS_STALL_DUMP_SECONDS")
    if raw is None:
        return 600.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 600.0


def _bool_default(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _resource_admission_from_defaults(defaults: dict, *, time_bounded: bool, dry_run: bool):
    enabled = _bool_default(
        defaults.get("resource_guard_enabled"),
        bool(os.environ.get("GITHUB_ACTIONS")),
    )
    if dry_run or not time_bounded or not enabled:
        return None
    min_available_mb = float(defaults.get("resource_guard_min_available_mb", 1536))
    max_load_per_cpu = float(defaults.get("resource_guard_max_load_per_cpu", 1.0))
    poll_seconds = float(defaults.get("resource_guard_poll_seconds", 10))
    return ResourceAdmission(
        min_available_bytes=int(min_available_mb * 1024 * 1024),
        max_load_per_cpu=max_load_per_cpu,
        poll_seconds=poll_seconds,
        log=lambda msg: print(msg, flush=True),
    )


_CITYPODS_PKG_DIR = str(Path(__file__).resolve().parent)


def _thread_activity_snapshot(max_rows: int = 6) -> str:
    """Where every live worker thread actually is, sampled from the interpreter's own frames.

    The heartbeat's ``active work:`` line reports :data:`PROGRESS`, which the tag lane registers
    around exactly one call (``llm_tag_suggestions``). Once that call became a
    ``BatchingDispatchBackend`` collection it returns immediately, so ``PROGRESS`` is almost always
    empty and the heartbeat reports "no tracked work active" for a run that is in fact busy --
    which is indistinguishable from a genuinely stalled run and made a 3-hour lane impossible to
    diagnose from its logs (2026-09-03: 172 of 180 ticks reported no tracked work, while only 53
    minutes of the 180 were accounted for by stage timings).

    Rather than hand-instrumenting every candidate hot spot, sample ``sys._current_frames()`` and
    attribute each thread to (a) the innermost frame inside this package, which says WHAT the
    thread is doing in our code, and (b) its true innermost frame, which says what it is BLOCKED
    ON (``ssl.read``, ``socket.recv_into``, ``lock.acquire``, ...). Aggregated by location so a
    pool of eight identical workers prints one row, not eight.

    Best-effort by construction: this runs on the heartbeat thread while others mutate their
    stacks, so it is a sample, not a consistent snapshot. Any failure degrades to a short note
    rather than taking the heartbeat down with it.
    """
    try:
        frames = sys._current_frames()
        by_thread = {t.ident: t.name for t in threading.enumerate()}
        rows: Counter[str] = Counter()
        sampled = 0
        for ident, frame in frames.items():
            name = by_thread.get(ident, f"tid-{ident}")
            # Skip the sampler's own thread; it is always inside this function.
            if name == "citypods-heartbeat":
                continue
            innermost = f"{Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}"
            ours = None
            probe = frame
            while probe is not None:
                if probe.f_code.co_filename.startswith(_CITYPODS_PKG_DIR):
                    ours = (
                        f"{Path(probe.f_code.co_filename).name}:"
                        f"{probe.f_lineno} {probe.f_code.co_name}"
                    )
                    break
                probe = probe.f_back
            sampled += 1
            rows[f"{ours or '<non-citypods>'} blocked_in={innermost}"] += 1
        if not sampled:
            return "no threads sampled"
        parts = [f"{count}x {loc}" for loc, count in rows.most_common(max_rows)]
        extra = len(rows) - max_rows
        if extra > 0:
            parts.append(f"(+{extra} more locations)")
        return f"threads={sampled} " + " | ".join(parts)
    except Exception as exc:  # noqa: BLE001 -- diagnostics must never break the heartbeat
        return f"unavailable ({type(exc).__name__})"


class _ResourceHeartbeat:
    # Once a stack dump has fired, wait at least this long before dumping again — the same stall
    # would otherwise re-dump every tick and flood the log without adding information.
    _STALL_DUMP_COOLDOWN_SECONDS = 1800.0

    def __init__(
        self,
        *,
        enabled: bool,
        label: str,
        root: Path,
        interval_seconds: float,
        stall_dump_seconds: float = 0.0,
        native_work_gate: NativeWorkGate | None = None,
        resource_admission: ResourceAdmission | None = None,
    ):
        self.enabled = enabled and interval_seconds > 0
        self.label = label
        self.root = root
        self.interval_seconds = interval_seconds
        self.stall_dump_seconds = stall_dump_seconds
        self.native_work_gate = native_work_gate
        self.resource_admission = resource_admission
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.peak_load_per_cpu: float | None = None
        self.min_mem_avail_bytes: int | None = None
        self._last_stall_dump: float | None = None

    def __enter__(self) -> _ResourceHeartbeat:
        if not self.enabled:
            return self
        print(f"[{self.label}] heartbeat start {_resource_snapshot(self.root)}", flush=True)
        self._thread = threading.Thread(
            target=self._run,
            name="citypods-heartbeat",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        if not self.enabled:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        print(f"[{self.label}] heartbeat stop {_resource_snapshot(self.root)}", flush=True)
        self._sample()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self._tick()

    def _tick(self) -> None:
        """One heartbeat print cycle — separately callable (CR2-TS-10) so a test can exercise it
        deterministically instead of racing the background thread's own timing."""
        print(f"[{self.label}] heartbeat {_resource_snapshot(self.root)}", flush=True)
        print(f"[{self.label}] active work: {format_snapshot(PROGRESS.snapshot())}", flush=True)
        # PROGRESS only covers explicitly instrumented calls; this covers everything else, so a
        # busy-but-uninstrumented run is distinguishable from a stalled one.
        print(f"[{self.label}] thread activity: {_thread_activity_snapshot()}", flush=True)
        self._print_gate_and_lease_state()
        self._sample()
        self._maybe_dump_stalled_threads()

    def _print_gate_and_lease_state(self) -> None:
        """Surface *live* gate/lease occupancy each tick — ``total_wait_seconds`` and
        ``telemetry()`` are cumulative-for-the-run and can't show why the current tick is
        blocked (#376)."""
        if self.native_work_gate is not None:
            counts = self.native_work_gate.current_counts()
            if any(
                (
                    counts["audio_active"],
                    counts["audio_finalize_waiting"],
                    counts["asr_active"],
                    counts["asr_waiting"],
                )
            ):
                print(
                    f"[{self.label}] gate: "
                    f"audio_active={counts['audio_active']}/{counts['max_audio_active']} "
                    f"audio_finalize_waiting={counts['audio_finalize_waiting']} "
                    f"asr_active={counts['asr_active']} asr_waiting={counts['asr_waiting']} "
                    f"total_wait={self.native_work_gate.total_wait_seconds:.1f}s",
                    flush=True,
                )

        if self.resource_admission is not None:
            guard_waiting = self.resource_admission.current_waiting_counts()
            if guard_waiting:
                summary = " ".join(f"{kind}={n}" for kind, n in sorted(guard_waiting.items()))
                print(f"[{self.label}] resource guard: waiting {summary}", flush=True)

        waiting = DISTRIBUTED_PROVIDER_LEASES.current_waiting_counts()
        if waiting:
            telemetry = DISTRIBUTED_PROVIDER_LEASES.telemetry()
            for domain, waiting_count in sorted(waiting.items()):
                cum = telemetry.get(domain, {})
                print(
                    f"[{self.label}] leases: {domain} waiting={waiting_count} "
                    f"cum_wait={cum.get('lease_wait_seconds', 0.0):.1f}s "
                    f"renewals={cum.get('lease_renewals', 0)}",
                    flush=True,
                )

    def _maybe_dump_stalled_threads(self) -> None:
        if self.stall_dump_seconds <= 0:
            return
        if PROGRESS.longest_elapsed() < self.stall_dump_seconds:
            return
        now = time.monotonic()
        if (
            self._last_stall_dump is not None
            and now - self._last_stall_dump < self._STALL_DUMP_COOLDOWN_SECONDS
        ):
            return
        self._last_stall_dump = now
        print(
            f"[{self.label}] no progress for >={self.stall_dump_seconds:.0f}s on at least one "
            "tracked operation — dumping all thread stacks",
            flush=True,
        )
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)

    def _sample(self) -> None:
        try:
            snap = current_snapshot(self.root)
            cpus = snap.cpus or 1
            with self._lock:
                if snap.load1 is not None:
                    load_per_cpu = snap.load1 / cpus
                    if self.peak_load_per_cpu is None or load_per_cpu > self.peak_load_per_cpu:
                        self.peak_load_per_cpu = load_per_cpu
                if snap.mem_available_bytes is not None:
                    if (
                        self.min_mem_avail_bytes is None
                        or snap.mem_available_bytes < self.min_mem_avail_bytes
                    ):
                        self.min_mem_avail_bytes = snap.mem_available_bytes
        except Exception:
            pass


def _retained_working_set(
    pipeline,
    city: City,
    episodes: list[Episode],
    persist_episodes: list[Episode],
    persisted: dict,
    dirty_uids: frozenset[str] | set[str] | None = None,
    *,
    filter_dirty: bool = True,
) -> list[Episode]:
    """Filter fresh observations to the UIDs that final persistence will actually retain.

    Keep ``persist_episodes`` intact for the authoritative append→prune write.  Only the list
    handed to enrichment stages is filtered. This makes the body-aware retention policy a planning
    boundary as well as a persistence boundary: a metadata-only/archive-overflow row can still be
    observed and counted cheaply, but cannot consume work outside its retained tier.

    ``getattr`` defaults keep small test/dry orchestration doubles compatible; production always
    supplies a real :class:`SourcePipeline` with the configured values.
    """
    full_artifact_episodes = int(
        getattr(pipeline, "full_artifact_episodes", city.full_artifact_episodes)
    )
    metadata_retention_episodes = int(
        getattr(pipeline, "metadata_retention_episodes", city.metadata_retention_episodes)
    )
    max_age_years = float(getattr(pipeline, "max_archive_age_years", DEFAULT_MAX_ARCHIVE_AGE_YEARS))
    fresh = {ep.uid: episode_to_record(ep) for ep in persist_episodes if ep.uid}
    retained = project_body_retained_archive(
        persisted,
        fresh,
        full_artifact_episodes=full_artifact_episodes,
        metadata_retention_episodes=metadata_retention_episodes,
        max_age_years=max_age_years,
        now=getattr(pipeline, "retention_now", None),
    )
    retained_uids = frozenset(retained)
    working = [ep for ep in episodes if not ep.uid or ep.uid in retained_uids]

    suppressed_rows = sum(1 for ep in persist_episodes if ep.uid and ep.uid not in retained_uids)
    if suppressed_rows:
        before = _materialize_set(episodes, city.full_artifact_episodes)
        after_uids = {
            ep.uid or ep.guid for ep in _materialize_set(working, city.full_artifact_episodes)
        }
        suppressed_candidates = sum(1 for ep in before if (ep.uid or ep.guid) not in after_uids)
        print(
            f"[enrich] retention plan slug={city.slug} provider={city.provider} "
            f"fetched={len(persist_episodes)} retained={len(retained)} "
            f"suppressed_rows={suppressed_rows} "
            f"suppressed_candidates={suppressed_candidates} "
            f"full_artifacts={full_artifact_episodes} metadata={metadata_retention_episodes}",
            flush=True,
        )
    if filter_dirty and dirty_uids is not None:
        wanted = set(dirty_uids)
        working = [ep for ep in working if (ep.uid or ep.guid) in wanted]
    return working


def _delisted_unfinished_episodes(
    pipeline,
    city: City,
    persisted: dict,
    listed: list[Episode],
) -> list[Episode]:
    """Stored meetings with unfinished audio work that the provider no longer lists.

    Stage planning is built from the current listing. Without this, a repair flag or a failed
    encode on a meeting that has left the listing is never acted on: the failure is never retried
    and never settles, so it stays in the ``deferred-audio`` count for good (#2781). Only the
    full-artifact tier is returned: an older row keeps no hosted audio to repair.
    """
    listed_uids = {ep.uid for ep in listed if ep.uid}
    unfinished = []
    for uid, record in persisted.items():
        if uid in listed_uids or not record.get("video_url"):
            continue
        integrity = record.get("integrity") or {}
        # An aggregate feed's suppressed row is a stale copy of a record another source owns.
        if integrity.get("aggregate_suppressed"):
            continue
        failed = open_audio_failure(record) is not None
        if not failed and not integrity:
            continue
        ep = record_to_episode(record)
        if (
            failed
            or needs_timeline_audio_repair(ep, REPAIR_TIMELINE_REPLAN)
            or needs_timeline_audio_repair(ep, REPAIR_AUDIO_REMATERIALIZE)
        ):
            unfinished.append(ep)
    if not unfinished:
        return []
    full_artifact_episodes = int(
        getattr(pipeline, "full_artifact_episodes", city.full_artifact_episodes)
    )
    full_tier = project_body_retained_archive(
        persisted,
        {ep.uid: episode_to_record(ep) for ep in listed if ep.uid},
        full_artifact_episodes=full_artifact_episodes,
        metadata_retention_episodes=full_artifact_episodes,
        max_age_years=float(
            getattr(pipeline, "max_archive_age_years", DEFAULT_MAX_ARCHIVE_AGE_YEARS)
        ),
        now=getattr(pipeline, "retention_now", None),
    )
    return [ep for ep in unfinished if ep.uid in full_tier]


def moments_family_priority(city: City) -> tuple[int, str]:
    """Sort priority for moments: Council first (0), Planning & Zoning second (1), others (2)."""
    fam = str(city.extra.get("meeting_family") or "")
    if fam == "council":
        return (0, city.slug)
    if fam == "planning_and_zoning":
        return (1, city.slug)
    return (2, city.slug)


def _order_global_candidates(
    prepared: dict,
    policy,
    *,
    family_priority: Callable[[City], tuple[int, str]] | None = None,
) -> list[tuple[str, Episode]]:
    """Build the global candidate queue — each prepared source's materialized set — ordered
    across sources by the backlog policy. Pure + unit-testable. ``prepared`` maps each
    ``source_key`` to a dict with at least ``{"city": City, "episodes": list[Episode]}``."""
    from citypods.ops.workqueue import sort_key_for, workitem_from_episode

    candidates: list[tuple[str, Episode]] = []
    for key, st in prepared.items():
        city = st["city"]
        for ep in _materialize_set(
            st.get("candidate_episodes", st.get("retained_episodes", st["episodes"])),
            city.full_artifact_episodes,
            feed_visible_per_body=city.max_episodes,
            policy=policy,
            city_slug=city.slug,
        ):
            candidates.append((key, ep))
    if policy is not None and policy.keys:
        keyfn = sort_key_for(policy)
        if family_priority is not None:
            candidates.sort(
                key=lambda ke: (
                    family_priority(prepared[ke[0]]["city"])[0],
                    keyfn(workitem_from_episode(ke[1], city_slug=prepared[ke[0]]["city"].slug)),
                )
            )
        else:
            candidates.sort(
                key=lambda ke: keyfn(
                    workitem_from_episode(ke[1], city_slug=prepared[ke[0]]["city"].slug)
                )
            )
    elif family_priority is not None:
        candidates.sort(key=lambda ke: family_priority(prepared[ke[0]]["city"]))
    return candidates


def _prioritize_slides_repairs(
    candidates: list[tuple[str, Episode]],
) -> list[tuple[str, Episode]]:
    """Put pending slide-art repairs first, keeping policy order inside each group."""
    return sorted(candidates, key=lambda item: 0 if slides_repair_pending(item[1]) else 1)


def _run_enrich_global_queue(
    pipeline: SourcePipeline,
    cities: list[City],
    *,
    source_cache,
    max_workers: int,
    policy,
    owned_uids: dict[str, frozenset[str]] | None = None,
    mid_run_checkpoint: Callable[[], None] | None = None,
) -> list[CityResult]:
    """H5 PR3 — global two-pass enrich for the time-bounded heavy phase.

    Instead of the per-source pool (each city runs its full pipeline; expensive work serializes in
    thread-arrival order), this enumerates the whole backlog up front and processes it
    **newest-everywhere-first across all sources**:

    1. **Prepare** every unique source in parallel (fetch + merge records; no expensive stages).
    2. **Audio pass** — the on-runner work (``chapters→timeline→remap→audio``) over all candidate
       episodes in policy order, gated by the existing ``native_work_gate``/``stop``.
    3. **Transcript pass** — decoupled and *dispatch-not-await ready*: over episodes that now have
       hosted audio, in policy order. Runs faster-whisper on-runner today, but is structurally
       separate so an external (over-the-wall) backend replaces only this pass — the audio queue and
       feed rendering never assume in-run completion (H6b/H9).

    Records persist after the passes; content-addressed audio means a graceful ``stop`` (or a kill)
    never loses an encode — the object stays in storage and is re-credited next run.

    ``mid_run_checkpoint``, if given, is called periodically (every ``_CHECKPOINT_INTERVAL_SECONDS``
    of wall clock) during the transcript/tags-only passes, right after a local ``_persist_all()`` --
    the caller's chance to also push those newly-persisted records to durable storage. It exists for
    a lane whose only pass is transcript/tags-shaped (no audio pass, so no free mid-run persist
    boundary): without it, a run killed mid-pass loses every item completed since the *previous*
    run's end-of-run push, not just the in-flight ones.
    """
    ctx = pipeline.ctx
    # H6b lanes: the sharded workflows run one work class per job so the two ASR models never
    # co-load and audio encodes never share a runner with ASR. ``LANE_STAGES`` (the single source of
    # truth, also enforced inside ``run_stages``) decides which stages a lane runs: ``audio`` → the
    # audio chain only; ``transcribe``/``align`` → ``transcript`` only (the per-episode model choice
    # is gated inside TranscriptStage by ``ctx.lane``). ``None`` (combined enrich) runs both passes.
    # When a new lane lands (e.g. diarization — review/12 §H5) it gains an entry there, not here.
    allowed = LANE_STAGES.get(ctx.lane) if ctx.lane is not None else None
    # Document stages need a source-wide episode list: agenda-derived minutes attach to the
    # preceding same-body meeting, which a one-episode global-queue invocation cannot see.
    source_stage_names = _SOURCE_STAGE_NAMES
    source_stages = [
        s
        for s in pipeline.stages
        if s.name in source_stage_names and (allowed is None or s.name in allowed)
    ]
    # Diarization consumes the minutes-derived roster as candidate vocabulary and the active
    # transcript, so it must run after the document stages *and* TranscriptStage's second pass.
    post_transcript = {"transcript", "native_diarize", "speaker_identity", "tags"}
    audio_stages = [
        s
        for s in pipeline.stages
        if s.name not in post_transcript | source_stage_names
        and (allowed is None or s.name in allowed)
    ]
    transcript_stages = [
        s
        for s in pipeline.stages
        if s.name in post_transcript and (allowed is None or s.name in allowed)
    ]
    # R7 owns three append-only private ledgers (turn evidence, registry, and review evaluation).
    # The normal transcript pass deliberately invokes one stage chain per episode concurrently;
    # running either R7 stage there would let simultaneous load/replace writes lose a sibling's
    # evidence.  Keep their expensive/model work scoped to the selected city/source set, but run
    # the two ledger writers once after every per-episode transcript stage has completed.
    r7_ledger_stages = [
        stage for stage in transcript_stages if stage.name in {"native_diarize", "speaker_identity"}
    ]
    transcript_stages = [stage for stage in transcript_stages if stage not in r7_ledger_stages]

    # 1) Prepare every unique source (board feeds share a source_key → dedup so episodes don't
    #    double-count). ProviderError is captured per source and surfaces as that city's result.
    skipped_policy_cities: list[City] = []
    if ctx.lane == "moments":
        rollout = (ctx.moment_evaluation_config or {}).get("rollout_meeting_families") or []
        if rollout:
            rollout_set = set(rollout)
            active_cities: list[City] = []
            for c in cities:
                fam = str(c.extra.get("meeting_family") or "default")
                if fam in rollout_set:
                    active_cities.append(c)
                else:
                    skipped_policy_cities.append(c)
            cities = active_cities

    rep_city: dict[str, City] = {}
    for c in cities:
        rep_city.setdefault(source_key(c), c)
    prepared: dict[str, dict] = {}
    errors: dict[str, str] = {}
    deferred: dict[str, str] = {}
    record_backed_lane = ctx.lane in _RECORD_BACKED_LANES
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        fut_key = {
            pool.submit(
                pipeline.fetch_merge_from_records if record_backed_lane else pipeline.fetch_merge,
                city,
                key,
            ): key
            for key, city in rep_city.items()
        }
        for fut in fut_key:
            key = fut_key[fut]
            try:
                provider, episodes, persisted, seeded = fut.result()
            except (ProviderError, SecurityError) as exc:
                if record_backed_lane:
                    errors[key] = str(exc)
                    continue
                if is_transient_provider_error(exc):
                    deferred[key] = str(exc)
                else:
                    errors[key] = str(exc)
                continue
            notes: list[str] = [f"{seeded} legacy"] if seeded else []
            if ctx.lane == "moments":
                matching_cities = [c for c in cities if source_key(c) == key]
                for feed_city in matching_cities:
                    body_filter = source_body_filter(feed_city.source)
                    body_inclusions = source_body_inclusions(feed_city.source)
                    feed_episodes = filter_by_body(episodes, body_filter, body_inclusions)
                    prepared[feed_city.slug] = {
                        "city": feed_city,
                        "provider": provider,
                        "episodes": feed_episodes,
                        "persisted": persisted,
                        "notes": notes,
                        "persist_episodes": getattr(pipeline, "_aggregate_persist", {}).get(
                            key, episodes
                        ),
                        "dirty_uids": (
                            pipeline.dirty_uids(key) if hasattr(pipeline, "dirty_uids") else None
                        ),
                        "source_key": key,
                    }
            else:
                prepared[key] = {
                    "city": rep_city[key],
                    "provider": provider,
                    "episodes": episodes,
                    "persisted": persisted,
                    "notes": notes,
                    "persist_episodes": getattr(pipeline, "_aggregate_persist", {}).pop(
                        key, episodes
                    ),
                    "dirty_uids": (
                        pipeline.dirty_uids(key) if hasattr(pipeline, "dirty_uids") else None
                    ),
                    "source_key": key,
                }
    # Aggregate archive feeds are projections over the dedicated feeds. Reconcile them before
    # candidate selection so an overlapping recording is never materialized or persisted twice.
    for key, state in prepared.items():
        if not state["city"].source.get("aggregate"):
            continue
        canonical = [
            other["episodes"]
            for other_key, other in prepared.items()
            if other_key != key
            and other["city"].city_entity == state["city"].city_entity
            and other["city"].provider == state["city"].provider
            and not other["city"].source.get("aggregate")
        ]
        state["episodes"], state["persist_episodes"], reconciled = reconcile_cross_feed_episodes(
            canonical, state["episodes"]
        )
        if reconciled:
            print(
                f"[enrich] cross-feed reconciled slug={state['city'].slug} duplicates={reconciled}",
                flush=True,
            )
    # The provider's full observation set remains available for final append→prune persistence,
    # but only rows that will survive that exact retention policy may enter stage planning.
    for state in prepared.values():
        state["retained_episodes"] = _retained_working_set(
            pipeline,
            state["city"],
            state["episodes"],
            state.get("persist_episodes", state["episodes"]),
            state["persisted"],
            None,
        )
        state["candidate_episodes"] = _retained_working_set(
            pipeline,
            state["city"],
            state["episodes"],
            state.get("persist_episodes", state["episodes"]),
            state["persisted"],
            state.get("dirty_uids"),
        )
    if ctx.lane in (None, "audio"):
        for state in prepared.values():
            # Listing and retention are per source: each keeps its own record of a meeting.
            listed = state.get("persist_episodes", state["episodes"])
            delisted = _delisted_unfinished_episodes(
                pipeline, state["city"], state["persisted"], listed
            )
            if not delisted:
                continue
            state["candidate_episodes"] = [*state["candidate_episodes"], *delisted]
            # Persisted too, so the results are written back.
            state["persist_episodes"] = [*listed, *delisted]
            print(
                f"[enrich] delisted unfinished slug={state['city'].slug} episodes={len(delisted)}",
                flush=True,
            )
    # For the dedicated `tag` lane, pre-filter candidate episodes in memory:
    # only episodes that require rule-tag computation, LLM suggestion dispatch, or chapter tagging
    # enter the global queue. Fully resolved/untouched episodes are omitted from the queue up front
    # (avoiding tens of thousands of idle worker tasks), while retained_episodes remains intact for
    # append-only persistence.
    if ctx.lane == "tag":
        from citypods.tags import (
            TAG_ADMISSION_POLICY,
            TAG_PROMPT_VERSION,
            episode_needs_tagging,
            load_taxonomy,
            tag_accepted_routes,
        )

        with ctx.tag_taxonomy_cache_lock:
            cache = ctx.tag_taxonomy_cache
            if "taxonomy" not in cache and "taxonomy_error" not in cache:
                try:
                    cache["taxonomy"] = load_taxonomy(ctx.taxonomy_path)
                except Exception as exc:  # noqa: BLE001
                    cache["taxonomy_error"] = str(exc)
            taxonomy = cache.get("taxonomy")
            admission_policy = TAG_ADMISSION_POLICY

        if taxonomy is not None:
            llm_route = (
                f"{getattr(ctx.tag_backend, 'name', 'litellm')}:"
                f"{getattr(getattr(ctx.tag_backend, 'config', None), 'model', '')}"
                if ctx.tag_backend is not None
                else ""
            )
            llm_enabled = ctx.tag_backend is not None
            accepted_routes = tag_accepted_routes(ctx.tag_backend)
            for state in prepared.values():
                state["candidate_episodes"] = [
                    ep
                    for ep in state["candidate_episodes"]
                    if episode_needs_tagging(
                        ep,
                        taxonomy,
                        llm_enabled=llm_enabled,
                        llm_route=llm_route,
                        prompt_version=TAG_PROMPT_VERSION,
                        admission_policy=admission_policy,
                        accepted_routes=accepted_routes,
                    )
                ]
    elif ctx.lane == "slides":
        from citypods.stages import slides_eligible

        for state in prepared.values():
            state["candidate_episodes"] = [
                ep for ep in state["candidate_episodes"] if slides_eligible(ep)
            ]
    elif ctx.lane == "chapter-agenda":
        from citypods.stages import episode_needs_chapter_agenda

        for state in prepared.values():
            state["candidate_episodes"] = [
                ep for ep in state["candidate_episodes"] if episode_needs_chapter_agenda(ep)
            ]
    elif ctx.lane == "chapter-locator":
        from citypods.stages import episode_needs_chapter_locator

        for state in prepared.values():
            state["candidate_episodes"] = [
                ep for ep in state["candidate_episodes"] if episode_needs_chapter_locator(ep)
            ]
    elif ctx.lane == "chapter-titles":
        from citypods.stages import episode_needs_chapter_titles

        for state in prepared.values():
            state["candidate_episodes"] = [
                ep
                for ep in state["candidate_episodes"]
                if episode_needs_chapter_titles(
                    ep, transcript_fallback=ctx.chapter_titles_transcript_fallback
                )
            ]
    elif ctx.lane == "chapter":
        from citypods.stages import (
            episode_needs_chapter_agenda,
            episode_needs_chapter_locator,
        )

        for state in prepared.values():
            state["candidate_episodes"] = [
                ep
                for ep in state["candidate_episodes"]
                if episode_needs_chapter_agenda(ep) or episode_needs_chapter_locator(ep)
            ]
    # Census retained work before queue filters, admission caps or stop gates can hide it.
    for stage in pipeline.stages:
        if (allowed is None or stage.name in allowed) and ctx.llm_work.is_producer(stage.name):
            if not callable(getattr(stage, "census", None)):
                raise ValueError(
                    f"Registered LLM stage {stage.name} requires an eligibility census"
                )
            for state in prepared.values():
                stage.census(state["city"], state["retained_episodes"], ctx)
    # Only TranscriptStage (the ASR stage) actually consumes served duration -- for ASR timeout
    # budgeting and local-vs-external dispatch eligibility (_episode_duration_hours). TagsStage
    # (works purely off agenda/transcript text) does not read it. Gating this on
    # `transcript_stages` rather than on membership of "transcript" specifically meant every
    # `tag`-lane run paid the full per-episode ffprobe/heal pass (a storage round trip via
    # probe_hosted_audio_duration_seconds) across the *entire* backlog before it could even build
    # its candidate queue -- for a lane with no audio dependency at all. A dedicated,
    # explicitly-bounded backfill already exists for stale durations
    # (`.github/workflows/duration-normalize.yml` / `scripts/normalize_durations.py`); this inline
    # pass only needs to run when the lane about to dispatch is the one that reads the result.
    if any(s.name == "transcript" for s in transcript_stages):

        def _normalize_prepared(item: tuple[str, dict]) -> None:
            key, st = item
            _normalize_episode_durations_for_dispatch(
                key,
                st.get("candidate_episodes", st["retained_episodes"]),
                storage=ctx.storage,
                ffmpeg_binary=getattr(ctx.ffmpeg, "binary", "ffmpeg"),
                allow_probe=not ctx.dry_run,
                stop=ctx.stop,
            )

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            list(pool.map(_normalize_prepared, prepared.items()))

    # 2) Global candidate queue: each source's materialized set, ordered across sources by policy.
    family_priority = moments_family_priority if ctx.lane == "moments" else None
    candidates = _order_global_candidates(prepared, policy, family_priority=family_priority)
    if ctx.lane == "slides":
        candidates = _prioritize_slides_repairs(candidates)
    if ctx.lane == "tag" and ctx.tag_backend is not None:
        tag_caps = [cap for cap in (ctx.tag_max_dispatches,) if cap is not None]
        if tag_caps and max(tag_caps) > 0:
            # Sizing the candidate queue to the larger purpose allowance plus a headroom factor
            # avoids scheduling thousands of older backlog items that would inevitably be deferred
            # once the quota caps fill.
            tag_candidate_limit = int(max(tag_caps) * 1.25)
            omitted = max(0, len(candidates) - tag_candidate_limit)
            if omitted:
                candidates = candidates[:tag_candidate_limit]
                print(
                    f"[enrich] tag candidate window: limit={tag_candidate_limit} "
                    f"deferred={omitted}",
                    flush=True,
                )
    # Register every alias before worker submission so new duplicate artifacts choose one
    # deterministic source prefix regardless of which candidate thread reaches AudioStage first.
    for key, ep in candidates:
        ctx.audio_artifact_cache.register(
            prepared[key]["city"].provider, prepared[key].get("source_key", key), ep.uid or ep.guid
        )
    print(
        f"[enrich] global queue: {len(prepared)} source(s), {len(candidates)} candidate episode(s)"
        f"{f', {len(errors)} fetch error(s)' if errors else ''}"
        f"{f', {len(deferred)} fetch deferred' if deferred else ''}",
        flush=True,
    )

    def _run_for(item: tuple[str, Episode], stages, *, accumulate: bool = True):
        key, ep = item
        st = prepared[key]
        try:
            # `quiet=True` (the audio/ASR default) is right for those lanes' much larger passes --
            # this is called once per *episode*, and thousands of "ran=0 reused=1" lines would
            # drown the log. The `tag` lane is the opposite problem: its GH Actions logs were
            # completely silent (quiet=True everywhere) while investigating why a run made almost
            # no live LLM calls, with no way to see per-episode ran/reused/deferred/error counts
            # without external evidence (the provider's own request log). Its own backlog is large
            # too, but visibility into what's actually happening matters more here than log size
            # while this lane's throughput is still being tuned.
            stats = run_stages(
                st["provider"], st["city"], [ep], stages, ctx, quiet=ctx.lane != "tag"
            )
            if accumulate:
                pipeline.accumulate_stats(stats)
            return stats
        except Exception as exc:  # noqa: BLE001 — one bad episode must not abort the pass
            print(f"[enrich] global queue item failed source={key} uid={ep.uid}: {exc}", flush=True)
            return []

    # Links/documents are source-scoped rather than materialization-scoped.  In addition to
    # avoiding repeated document downloads for shared source views, this provides AgendaTextStage
    # the complete source archive it needs for conservative prior-meeting minutes inheritance.
    judge_batcher = None
    original_judge_backend = ctx.judge_backend
    # Set up before the source-stage pass below, which is where the judge stage runs.
    if any(stage.name == "judge" for stage in source_stages):
        from citypods.compute.llm import BatchingDispatchBackend, LiteLLMBackend

        if (
            isinstance(ctx.judge_backend, LiteLLMBackend)
            and ctx.judge_backend.config.dispatch_v2_url
        ):
            judge_batcher = BatchingDispatchBackend(ctx.judge_backend)
            ctx.judge_backend = judge_batcher

    # 3) Passes. Submission order = global priority order; the native_work_gate still serializes
    #    the actual encodes. Audio uses a rolling submission window rather than eager whole-list
    #    map submission, and each item releases its source-cache files when its per-episode stage
    #    pipeline finishes.
    def _audio_task(item: tuple[str, Episode]):
        try:
            return _run_for(item, audio_stages)
        finally:
            if source_cache is not None:
                source_cache.release(str(item[1].uid or item[1].guid or ""))

    def _transcript_task(item: tuple[str, Episode]) -> None:
        _run_for(item, transcript_stages)

    def _persist_all() -> None:
        """Persist every prepared source's in-place-mutated episodes. Called after the audio pass
        (so audio-pass results survive a mid-run kill before the decoupled transcript pass even
        starts, GH#377) and again at the end (to capture transcripts). ``persist_source`` /
        ``merge_records`` are append-only and idempotent, so the repeat is safe."""
        persisted_sources = set()
        for key, st in prepared.items():
            s_key = st.get("source_key", key)
            if s_key in persisted_sources:
                continue
            persisted_sources.add(s_key)
            pipeline.persist_source(
                s_key,
                st.get("persist_episodes", st["episodes"]),
                st["persisted"],
                notes=st["notes"],
            )

    # The audio pass gets a free mid-run persist boundary (it always finishes before the
    # decoupled transcript pass even starts -- the `_persist_all()` call right above this
    # function). A lane whose only pass is transcript/tags-shaped (`tag`, `diarize`, or
    # `speaker-identity`) has no such boundary. A mid-run kill during a long pass loses completed
    # items back to whatever the previous run last persisted, not just the in-flight
    # ones -- exactly what happened to a scheduled `tag` run that was hard-cancelled by GitHub's
    # job timeout with nothing durably written despite processing real LLM candidates.
    # ``mid_run_checkpoint`` (local `_persist_all()` here, then the caller's durable remote push)
    # is opt-in per call site -- `None` for every other lane -- and runs from
    # `_run_bounded`'s own calling thread between drain cycles, never concurrently with itself.
    _CHECKPOINT_INTERVAL_SECONDS = 180.0
    # A checkpoint must not cost more than this share of the run. Measured on run #72
    # (2026-09-04), one checkpoint took 272s and the next 589s -- both far above the 180s floor --
    # so a fixed interval would spend most of a run checkpointing even with the re-anchor below.
    # Requiring the next interval to be at least `1/_MAX_CHECKPOINT_DUTY_CYCLE` times the last
    # checkpoint's own duration bounds that overhead at ~25% of wall clock while still
    # checkpointing as often as the push cost allows. The floor keeps the fast case unchanged.
    _MAX_CHECKPOINT_DUTY_CYCLE = 0.25
    _last_checkpoint = {"t": time.monotonic(), "interval": _CHECKPOINT_INTERVAL_SECONDS}
    # Cumulative cost of the mid-pass checkpoint, reported on every checkpoint. The per-stage
    # `seconds=` timings accounted for only 53 of a 180-minute tag run (2026-09-03) and nothing
    # measured the checkpoint path, which runs ~41-47 times in a run of that length -- so it was a
    # prime suspect for the unaccounted time with no number attached to it either way. It was: the
    # durable state push dominates (225s then 555s), not the local record persist (47s then 34s).
    _checkpoint_cost = {"persist": 0.0, "push": 0.0, "n": 0}

    # When the oldest still-unsubmitted tag job was first seen; None while nothing is waiting.
    _tag_wait_since: dict[str, float | None] = {"t": None}

    def _flush_tag_batch() -> None:
        """Durably submit the tag jobs accumulated since the prior flush."""
        if tag_batcher is None:
            return
        _tag_wait_since["t"] = None
        batch_outcomes = tag_batcher.flush()
        if not batch_outcomes:
            return
        from citypods.compute.base import JobHandle, JobResult

        pending = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, JobHandle))
        completed = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, JobResult))
        failed = _record_tag_batch_submission_failures(prepared, batch_outcomes)
        from citypods.events import emit_event

        emit_event(
            "tag_batch_flush",
            outcome="completed" if not failed else "errors",
            lane="tag",
            jobs=len(batch_outcomes),
            pending=pending,
            completed=completed,
            errors=failed,
        )
        print(
            f"[enrich] tag LLM batch flush: jobs={len(batch_outcomes)} pending={pending} "
            f"completed={completed} errors={failed}",
            flush=True,
        )
        if failed:
            llm_submission_failures.append(f"tags: {failed} job(s) failed to submit")

    def _flush_tag_batch_if_due() -> None:
        """Submit collected tag jobs once enough have gathered or the oldest has waited too long.

        Submission used to ride on the checkpoint alone. That checkpoint pushes durable state
        (225-589 s measured) and then backs off so it costs at most a quarter of the run, so a
        busy tag run handed the Worker its jobs once every half hour or so and sat on the
        rest in memory, where a runner that died took them with it. Submitting is a cheap bulk
        request and is idempotent per recipe hash (a replay of an already-admitted job is
        reconciled, not duplicated), so it needs none of the checkpoint's persistence.
        """
        if tag_batcher is None:
            return
        queued = tag_batcher.queued_count
        if queued <= 0:
            return
        now = time.monotonic()
        if _tag_wait_since["t"] is None:
            _tag_wait_since["t"] = now
        if queued < _TAG_EARLY_FLUSH_JOBS and now - _tag_wait_since["t"] < _TAG_EARLY_FLUSH_SECONDS:
            return
        _flush_tag_batch()

    def _on_tag_progress() -> None:
        _flush_tag_batch_if_due()
        _checkpoint_if_due()

    def _flush_judge_batch() -> None:
        """Durably submit the judge jobs accumulated since the prior checkpoint."""
        if judge_batcher is None:
            return
        from citypods.compute.base import JobHandle, JobResult

        batch_outcomes = judge_batcher.flush()
        if not batch_outcomes:
            return
        pending = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, JobHandle))
        completed = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, JobResult))
        failed = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, Exception))
        print(
            f"[enrich] judge LLM batch flush: jobs={len(batch_outcomes)} pending={pending} "
            f"completed={completed} errors={failed}",
            flush=True,
        )
        if failed:
            llm_submission_failures.append(f"judge: {failed} job(s) failed to submit")

    def _checkpoint_if_due() -> None:
        if mid_run_checkpoint is None:
            return
        now = time.monotonic()
        if now - _last_checkpoint["t"] < _last_checkpoint["interval"]:
            return
        # Never push provisional batch-pending handles to durable state.  Submit them first so
        # the checkpoint records a real Worker handle (or the submission error) for retry.
        checkpoint_start = time.monotonic()
        _flush_tag_batch()
        _flush_judge_batch()
        persist_start = time.monotonic()
        _persist_all()
        gc.collect()
        push_start = time.monotonic()
        mid_run_checkpoint()
        finished = time.monotonic()
        _checkpoint_cost["persist"] += push_start - persist_start
        _checkpoint_cost["push"] += finished - push_start
        _checkpoint_cost["n"] += 1
        elapsed = finished - checkpoint_start
        _last_checkpoint["interval"] = max(
            _CHECKPOINT_INTERVAL_SECONDS, elapsed / _MAX_CHECKPOINT_DUTY_CYCLE
        )
        print(
            f"[enrich] checkpoint #{_checkpoint_cost['n']}: "
            f"persist={push_start - persist_start:.1f}s push={finished - push_start:.1f}s "
            f"cumulative persist={_checkpoint_cost['persist']:.0f}s "
            f"push={_checkpoint_cost['push']:.0f}s "
            f"next_interval={_last_checkpoint['interval']:.0f}s",
            flush=True,
        )
        # Re-anchor AFTER the checkpoint so its own cost is not charged against the next
        # interval; otherwise a checkpoint slower than the interval would fire back-to-back
        # forever and the interval would silently stop meaning anything. That is exactly what
        # runs #70/#71 did: a 272-589s checkpoint against a 180s interval came due the instant it
        # returned, so the lane checkpointed continuously and completed one item per cycle.
        _last_checkpoint["t"] = time.monotonic()

    # R6's extraction and independent judge stages are invoked one episode/candidate at a time by
    # the global queue, but each creates an independent queue-only v2 job. Collect those new jobs
    # across the entire moments lane and submit one bounded ingress batch after the pass. Existing
    # deferred handles/results still flow through immediately, so their normal next-run finalizers
    # and calibration state remain unchanged.
    # Failed batch SUBMISSIONS across every enrichment batcher in this run. A submission failure is
    # categorically different from a deferral: a deferred job is queued and a later run finalizes
    # it, whereas a failed submission queued nothing at all. Both used to end the run at exit 0
    # with only a printed `errors=N` to distinguish them, so a lane that dispatched none of its
    # work still reported success. Collected here and turned into a real error result below.
    llm_submission_failures: list[str] = []

    moment_batcher = None
    original_moment_backend = ctx.moment_backend
    if any(stage.name == "moments" for stage in audio_stages):
        from citypods.compute.llm import BatchingDispatchBackend, LiteLLMBackend

        if (
            isinstance(ctx.moment_backend, LiteLLMBackend)
            and ctx.moment_backend.config.dispatch_v2_url
        ):
            moment_batcher = BatchingDispatchBackend(ctx.moment_backend)
            ctx.moment_backend = moment_batcher

    # Tags are normally processed one episode per global-queue worker so their cheap rule work
    # can keep the existing incremental stop/cap behavior.  The durable LLM submission itself is
    # independent, though: collect every newly created v2 queue-only job across both tag passes
    # below, then submit it in the client's bounded bulk call before persistence.  The adapter
    # returns a normal pending handle to TagsStage, so its existing per-episode finalization and
    # deferred-record contract remain unchanged.  Only a real LiteLLM v2 backend is wrapped;
    # tests, local/direct backends, and legacy v1 configuration keep their exact old path.
    tag_batcher = None
    original_tag_backend = ctx.tag_backend
    if any(stage.name == "tags" for stage in transcript_stages):
        from citypods.compute.llm import BatchingDispatchBackend, LiteLLMBackend

        if isinstance(ctx.tag_backend, LiteLLMBackend) and ctx.tag_backend.config.dispatch_v2_url:
            tag_batcher = BatchingDispatchBackend(ctx.tag_backend)
            ctx.tag_backend = tag_batcher

    # Source-scoped stages. Run once the checkpoint helpers and batchers exist. Document stages
    # run per source (each needs its source's whole archive); the judge stage runs once across
    # every source, so its run caps go to the newest dirty episodes anywhere rather than to
    # whichever sources sort first (the capped PR4 dry run gave one zoning board every sibling
    # packet), then checkpoints.
    document_stages = [s for s in source_stages if s.name != "judge"]
    judge_stage = next((s for s in source_stages if s.name == "judge"), None)
    if document_stages:
        # A source with thousands of meetings (chapter-titles) checkpoints between its own chunks
        # too, not only between sources. Source stages run on this thread, one at a time.
        ctx.progress = _checkpoint_if_due
        try:
            for st in prepared.values():
                stats = run_stages(
                    st["provider"],
                    st["city"],
                    st["retained_episodes"],
                    document_stages,
                    ctx,
                    quiet=True,
                )
                pipeline.accumulate_stats(stats)
                _checkpoint_if_due()
        finally:
            ctx.progress = None
    if judge_stage is not None:
        stat = run_judge_across_sources(
            judge_stage,
            [(st["city"], st["retained_episodes"]) for st in prepared.values()],
            ctx,
        )
        pipeline.accumulate_stats([stat])
        _checkpoint_if_due()

    # Chapter lanes use the same per-episode global queue as audio, but their stages already
    # know how to build/finalize a durable job independently.  Interpose the same collector used
    # for tags so their initial per-episode stage calls only prepare jobs; each stage is flushed
    # once across the run, then replayed against the real deferred records to retain its existing
    # finalizer and completion-marker behavior.  The chapter lane can contain both stages, so
    # process agenda before locator rather than collecting their dependent jobs together.
    chapter_batcher = None
    original_chapter_backend = getattr(ctx, "chapter_llm_backend", None)
    chapter_stages = [
        stage for stage in audio_stages if stage.name in {"chapter_agenda", "chapter_locator"}
    ]
    if chapter_stages:
        from citypods.compute.llm import BatchingDispatchBackend, LiteLLMBackend, LLMBackendConfig

        if original_chapter_backend is None:
            chapter_config = LLMBackendConfig.from_env()
            if chapter_config.dispatch_v2_url:
                original_chapter_backend = LiteLLMBackend(chapter_config, storage=ctx.storage)
                ctx.chapter_llm_backend = original_chapter_backend
        if (
            isinstance(original_chapter_backend, LiteLLMBackend)
            and original_chapter_backend.config.dispatch_v2_url
        ):
            chapter_batcher = BatchingDispatchBackend(original_chapter_backend)
            ctx.chapter_llm_backend = chapter_batcher

    with source_cache or _nullcontext():
        if chapter_batcher is not None:
            for chapter_stage in chapter_stages:
                print(
                    f"[enrich] {chapter_stage.name} batch-prepare pass: {len(candidates)} item(s)",
                    flush=True,
                )
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    _run_bounded(
                        pool,
                        lambda item, stage=chapter_stage: _run_for(item, [stage]),
                        candidates,
                        max_pending=max_workers,
                    )

                batch_outcomes = chapter_batcher.flush()
                replay_items, submission_errors = _chapter_batch_replay_items(
                    candidates, chapter_stage.name, batch_outcomes
                )
                failed = len(submission_errors)
                if submission_errors:
                    pipeline.accumulate_stats(
                        [StageStats(chapter_stage.name, errors=submission_errors)]
                    )
                    llm_submission_failures.extend(
                        f"{chapter_stage.name}: {error}" for error in submission_errors[:5]
                    )
                if replay_items or submission_errors:
                    with pipeline._guard:
                        t = pipeline.stage_totals[chapter_stage.name]
                        deduct = len(replay_items) + len(submission_errors)
                        t["backlog"] = max(0, t["backlog"] - deduct)
                        if "llm-pending" in t["defer_reasons"]:
                            t["defer_reasons"]["llm-pending"] = max(
                                0, t["defer_reasons"]["llm-pending"] - deduct
                            )
                print(
                    f"[enrich] {chapter_stage.name} LLM batch flush: jobs={len(batch_outcomes)} "
                    f"replay={len(replay_items)} errors={failed}",
                    flush=True,
                )
                # The original backend reads the real handle/result that flush() persisted.  A
                # replay therefore performs no fresh ingress request, but lets the unchanged
                # stage replace its provisional batch-pending ref and finalize immediate results.
                ctx.chapter_llm_backend = original_chapter_backend
                if replay_items:
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        _run_bounded(
                            pool,
                            lambda item, stage=chapter_stage: _run_for(item, [stage]),
                            replay_items,
                            max_pending=max_workers,
                        )
                ctx.chapter_llm_backend = chapter_batcher
            ctx.chapter_llm_backend = original_chapter_backend
        elif audio_stages:
            from citypods.events import emit_event

            emit_event(
                "audio_pass_start",
                outcome="start",
                lane="audio",
                source_count=len(candidates),
            )
            print(f"[enrich] audio pass: {len(candidates)} item(s) (newest-first)", flush=True)
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                _run_bounded(
                    pool,
                    _audio_task,
                    candidates,
                    max_pending=max_workers + ctx.audio_queue_lookahead,
                )
            emit_event(
                "audio_pass_end",
                outcome="completed",
                lane="audio",
                source_count=len(candidates),
            )
            print("[enrich] audio pass done", flush=True)
            # Persist audio-pass results now, before the decoupled transcript pass — shrinks the
            # window in which a mid-run kill (SIGTERM/OOM/lost-comms) would lose every record update
            # for this run, not just killed ones (GH#377).
            _persist_all()
        if transcript_stages:
            # Decoupled from the audio pass: only episodes that now have hosted audio. Under a
            # per-episode transcribe plan (review/18 §3.3), also skip any uid this shard does not
            # own — its source is still loaded for render context, but a sibling shard handles it.
            owned = lambda item: (  # noqa: E731
                owned_uids is None or item[1].uid in owned_uids.get(item[0], frozenset())
            )
            tx = [item for item in candidates if item[1].hosted_audio_url and owned(item)]
            from citypods.events import emit_event

            emit_event(
                "transcript_pass_start",
                outcome="start",
                lane="transcript",
                source_count=len(tx),
            )
            print(
                f"[enrich] transcript pass: {len(tx)} item(s) with audio (newest-first)", flush=True
            )
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                _run_bounded(
                    pool,
                    _transcript_task,
                    tx,
                    max_pending=max_workers,
                    on_progress=_on_tag_progress,
                    stop=ctx.stop,
                )
            emit_event(
                "transcript_pass_end",
                outcome="completed",
                lane="transcript",
                source_count=len(tx),
            )
            print("[enrich] transcript pass done", flush=True)

            # Tagging has no audio dependency (it only reads agenda/transcript text), so an
            # episode that never gets hosted audio still needs its own, narrower pass — running
            # the full transcript_stages list on it would wrongly let TranscriptStage (which DOES
            # require hosted audio) execute too.
            tags_only_stages = [s for s in transcript_stages if s.name == "tags"]
            if tags_only_stages:
                tx_tags_only = [
                    item for item in candidates if not item[1].hosted_audio_url and owned(item)
                ]
                if tx_tags_only:
                    print(
                        f"[enrich] tags-only pass: {len(tx_tags_only)} item(s) without audio",
                        flush=True,
                    )

                    def _tags_only_task(item: tuple[str, Episode]) -> None:
                        _run_for(item, tags_only_stages)

                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        _run_bounded(
                            pool,
                            _tags_only_task,
                            tx_tags_only,
                            max_pending=max_workers,
                            on_progress=_on_tag_progress,
                            stop=ctx.stop,
                        )
                    print("[enrich] tags-only pass done", flush=True)

    if tag_batcher is not None:
        _flush_tag_batch()
        ctx.tag_backend = original_tag_backend

    if moment_batcher is not None:
        from citypods.compute.base import JobHandle, JobResult

        batch_outcomes = moment_batcher.flush()
        pending = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, JobHandle))
        completed = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, JobResult))
        failed = sum(1 for outcome in batch_outcomes if isinstance(outcome.result, Exception))
        print(
            f"[enrich] R6 LLM batch flush: jobs={len(batch_outcomes)} pending={pending} "
            f"completed={completed} errors={failed}",
            flush=True,
        )
        if failed:
            llm_submission_failures.append(f"moments: {failed} job(s) failed to submit")
        ctx.moment_backend = original_moment_backend

    if judge_batcher is not None:
        _flush_judge_batch()
        ctx.judge_backend = original_judge_backend

    if r7_ledger_stages:
        print(f"[enrich] R7 ledger pass: {len(prepared)} source(s) (serialized)", flush=True)
        for source in prepared.values():
            stats = run_stages(
                source["provider"],
                source["city"],
                source["retained_episodes"],
                r7_ledger_stages,
                ctx,
                quiet=ctx.lane != "tag",
            )
            pipeline.accumulate_stats(stats)
            _checkpoint_if_due()
        print("[enrich] R7 ledger pass done", flush=True)

    # 4) Persist each prepared source (episodes were mutated in place by the passes). Idempotent
    #    repeat of the post-audio-pass persist above; also captures the transcript-pass mutations.
    _persist_all()

    # 5) One CityResult per configured city, mirroring its source's outcome. Record-backed
    # enrichment lanes (ASR, tags, moments, chapter extraction/locator) are best-effort backfill
    # workers: a transient provider refresh failure for one source means that source simply has no
    # new candidates this run. Treat unrecoverable fetch errors as skipped/deferred so the worker
    # can persist sibling progress and scheduled enrichment lanes complete cleanly instead of
    # reddening on an upstream provider outage they cannot repair. Primary materialization lanes
    # (audio / full enrich) still report source-fetch errors as errors to surface provider drift.
    results: list[CityResult] = []
    for c in cities:
        key = source_key(c)
        if key in errors:
            if record_backed_lane:
                prefix = "transcript" if ctx.lane in {"transcribe", "align"} else str(ctx.lane)
                results.append(
                    CityResult(c.slug, "skipped", detail=f"{prefix} lane deferred: {errors[key]}")
                )
            else:
                results.append(CityResult(c.slug, "error", detail=errors[key]))
        elif key in deferred:
            results.append(
                CityResult(c.slug, "skipped", detail=f"provider fetch deferred: {deferred[key]}")
            )
        else:
            result_key = c.slug if ctx.lane == "moments" else key
            episodes = prepared.get(result_key, {}).get("episodes", [])
            results.append(CityResult(c.slug, "built", episode_count=len(episodes)))
    results.extend(
        CityResult(c.slug, "skipped", detail="policy_held: non-rollout family")
        for c in skipped_policy_cities
    )
    if llm_submission_failures:
        # Not attributable to one city -- a failed ingress batch spans sources -- so it gets its
        # own result row. This is what makes `cli.build` exit non-zero: a lane whose jobs never
        # reached the Worker must not report success, because nothing will retry them until the
        # next scheduled run and nobody would know to look.
        detail = "; ".join(llm_submission_failures[:5])
        if len(llm_submission_failures) > 5:
            detail += f" (+{len(llm_submission_failures) - 5} more)"
        results.append(CityResult("llm-dispatch", "error", detail=detail))
    return results


def _record_tag_batch_submission_failures(prepared: dict[str, dict], outcomes) -> int:
    """Turn failed bulk submissions from provisional tag deferrals into durable item errors."""
    failures = [outcome for outcome in outcomes if isinstance(outcome.result, Exception)]
    if not failures:
        return 0

    unmatched = {id(outcome): outcome for outcome in failures}
    seen_episodes: set[int] = set()
    for state in prepared.values():
        for episode in [*state["episodes"], *state.get("persist_episodes", [])]:
            if id(episode) in seen_episodes:
                continue
            seen_episodes.add(id(episode))
            for attempt in reversed(episode.tags_llm_call_attempts):
                if not isinstance(attempt, dict) or attempt.get("status") != "deferred":
                    continue
                recipe_hashes = attempt.get("job_recipe_hashes", [attempt.get("recipe_hash")])
                if not isinstance(recipe_hashes, list):
                    recipe_hashes = [attempt.get("recipe_hash")]
                matching = [
                    outcome
                    for outcome in unmatched.values()
                    if outcome.job.recipe_hash in recipe_hashes
                ]
                if not matching:
                    continue
                details = [
                    {
                        "recipe_hash": outcome.job.recipe_hash,
                        "reason": str(outcome.result)[:500],
                    }
                    for outcome in matching
                ]
                attempt["status"] = "error"
                attempt["reason"] = f"batch submission failed: {details[0]['reason']}"
                attempt["batch_submission_errors"] = details
                for outcome in matching:
                    unmatched.pop(id(outcome), None)
    unrecorded = len(unmatched)
    if unrecorded:
        print(f"[enrich] tag batch failures without a matching episode: {unrecorded}", flush=True)
    return len(failures)


def _chapter_batch_replay_items(
    candidates: list[tuple[str, Episode]], stage_name: str, outcomes
) -> tuple[list[tuple[str, Episode]], list[str]]:
    """Select queued chapter items for post-flush finalization and record failed submissions.

    Chapter stages intentionally keep their artifact-specific prepare/finalize logic.  During the
    collector pass they see a provisional ``batch-pending:`` handle; after flush we update
    deferred handles directly in memory, and replay only jobs that acquired an immediate result.
    A failed batch submission must not leave a misleading provisional ref in the persisted
    episode, and remains dirty for the next lane run.
    """
    from citypods.compute.base import JobHandle, JobResult

    failures = {
        outcome.job.recipe_hash: outcome.result
        for outcome in outcomes
        if isinstance(outcome.result, Exception)
    }
    handles = {
        outcome.job.recipe_hash: outcome.result
        for outcome in outcomes
        if isinstance(outcome.result, JobHandle)
    }
    completed_recipes = {
        outcome.job.recipe_hash: outcome.result
        for outcome in outcomes
        if isinstance(outcome.result, JobResult)
    }
    replay: list[tuple[str, Episode]] = []
    recorded_failures: set[str] = set()
    submission_errors: list[str] = []

    for item in candidates:
        _source_key, episode = item
        state = dict(episode.generated_agenda_candidates or {})
        recipe_key = "recipe" if stage_name == "chapter_agenda" else "locator_recipe"
        recipe = state.get(recipe_key)
        if not isinstance(recipe, str):
            continue
        if recipe in failures:
            reason = str(failures[recipe])[:500]
            if stage_name == "chapter_agenda":
                state.update({"status": "error", "error": f"batch submission failed: {reason}"})
                state.pop("job_ref", None)
                submission_errors.append(f"{episode.uid}: agenda chapter extraction: {reason}")
            else:
                state.update(
                    {
                        "locator_status": "error",
                        "locator_error": f"batch submission failed: {reason}",
                    }
                )
                state.pop("locator_job_ref", None)
                submission_errors.append(f"{episode.uid}: chapter locator: {reason}")
            episode.generated_agenda_candidates = state
            recorded_failures.add(recipe)
        elif recipe in handles:
            handle = handles[recipe]
            if stage_name == "chapter_agenda":
                state["status"] = "pending"
                state["job_ref"] = handle.ref
                if handle.model:
                    state["model"] = handle.model
            else:
                state["locator_status"] = "pending"
                state["locator_job_ref"] = handle.ref
            episode.generated_agenda_candidates = state
        elif recipe in completed_recipes:
            replay.append(item)

    unrecorded = len(failures) - len(recorded_failures)
    if unrecorded:
        print(
            f"[enrich] chapter batch failures without a matching episode: {unrecorded}",
            flush=True,
        )
    return replay, submission_errors


# A busy record-write lease means a sibling chapter lane (or a repair) is mid-commit; that window
# is minutes (state push), so wait for it briefly before giving up on this run's commit.
CHAPTER_RECORD_WRITE_LEASE_WAIT_SECONDS = 600.0
CHAPTER_RECORD_WRITE_LEASE_POLL_SECONDS = 10.0


@_contextmanager
def _chapter_record_write_lease(
    storage,
    *,
    lane: str | None,
    maintenance_lease: MaintenanceLease | CompositeMaintenanceLease | None,
):
    """Serialize chapter-lane read/merge/write commits without serializing their LLM work.

    Yields ``True`` when the commit may proceed (lease held, or no lease applies) and ``False``
    when another live run still owns the record-write lease after a bounded wait. A busy lease is
    a deferral, not a failure (deferred != failed): the caller skips its record commit and the
    next scheduled run redoes the work (accepted Worker jobs are durable and idempotent by recipe).
    Genuine lease errors (``MaintenanceLeaseUnavailable``, storage faults) still raise.
    """
    if lane not in {"chapter-agenda", "chapter-locator"} or maintenance_lease is None:
        yield True
        return
    deadline = time.monotonic() + CHAPTER_RECORD_WRITE_LEASE_WAIT_SECONDS
    write_lease = None
    while write_lease is None:
        try:
            write_lease = acquire_maintenance_lease(
                storage,
                owner=maintenance_lease.owner,
                key=CHAPTER_RECORD_WRITE_MAINTENANCE_LEASE_KEY,
            )
        except MaintenanceLeaseBusy as exc:
            if time.monotonic() >= deadline:
                print(
                    f"state: {lane} record-write lease busy ({exc}); skipping this run's "
                    "record commit as a clean deferral (not a failure)",
                    flush=True,
                )
                yield False
                return
            time.sleep(CHAPTER_RECORD_WRITE_LEASE_POLL_SECONDS)
    try:
        yield True
    finally:
        write_lease.release()


def _mark_record_write_skipped(state_dir: Path, run_event_path: str | None) -> None:
    """Stamp the already-written run event so a skipped commit is visible, not silent."""
    if not run_event_path:
        return
    path = state_dir / run_event_path
    try:
        event = json.loads(path.read_text())
        event["record_write"] = "skipped_lease_busy"
        path.write_text(json.dumps(event, indent=2) + "\n")
    except (OSError, ValueError) as exc:
        print(f"state: could not annotate run event {run_event_path}: {exc}", flush=True)


def _build_impl(
    *,
    site_config_path: str | Path = "config/site_config.yml",
    config_dir: str | Path = "config",
    output_dir: str | Path = "docs",
    base_url: str | None = None,
    only_slug: str | None = None,
    dry_run: bool = False,
    ffmpeg: FfmpegRunner | None = None,
    chapters_cap: int | None = None,
    phase: str = "all",
    shard: tuple[int, int] | None = None,
    source: str | None = None,
    lane: str | None = None,
    no_refresh: bool = False,
    shard_plan_path: str | Path | None = None,
    state_snapshot_restored: bool = False,
    skip_search: bool = False,
    search_context_output: str | Path | None = None,
    maintenance_lease: MaintenanceLease | CompositeMaintenanceLease | None = None,
    _compute_backend_holder: list[object] | None = None,
) -> list[CityResult]:
    """Build the site and/or backfill heavy enrichment, in one of three phases:

    * ``"all"`` (default) — run every stage and render: a one-shot build for local dev / the PR
      preview / tests. Time-bounded (graceful yield), as before.
    * ``"render"`` — the fast phase: cheap stages (links) + render ``docs/``, using audio/chapters
      already in the record store. NOT time-bounded (it always finishes in minutes); production
      deploys its output, then runs ``"enrich"``.
    * ``"enrich"`` — the heavy phase: expensive stages (chapters → audio, later transcripts) bounded
      by the wall-clock ``stop`` window. Does NOT render or touch ``docs/``; its output is picked up
      by the next run's ``"render"`` (graceful, like a not-yet-hosted episode).

    Splitting render from enrich is what lets a merge publish feeds/pages in ~minutes instead of
    waiting out the whole audio window (issue #63 follow-up).

    ``shard``/``source``/``lane`` drive the H6b sharded ``audio``/``asr`` workflows (enrich phase):
    ``shard=(k, n)`` keeps only the sources ``shard_assignment`` maps to shard ``k`` (a weighted,
    source-atomic partition over the sorted source_keys — disjoint, exhaustive, and never empty
    until ``#sources < n``); ``source`` keeps only that one ``source_key``; ``lane`` selects the
    work class (``audio`` / ``transcribe`` / ``align``). A sharded or source-scoped run pushes back
    **only** the records it owns (scoped ``push_state``) and does not reconcile (H11b hooks).
    ``shard_plan_path`` makes ownership come from one canonical pre-matrix snapshot instead of each
    shard recomputing it. ``state_snapshot_restored`` says that same snapshot is already present
    locally, so the shard skips the otherwise-redundant durable-state pull.

    ``no_refresh`` (render phase) renders each city purely from the record store and makes **no
    provider connections at all** — no ``detect_change``/``fetch_episodes``. Used by the PR preview:
    it verifies the render/build flow against the last-known state (restored from the build-state
    cache) without depending on live provider availability (which only timed out the preview, never
    added value — URL/contract validation lives in ``contracts.yml``). An empty store renders an
    empty feed, not an error."""
    if (skip_search or search_context_output is not None) and phase != "render":
        raise ValueError("search handoff options require render phase")
    if phase not in ("all", "render", "enrich"):
        raise ValueError(f"unknown build phase {phase!r}")
    # LANE_STAGES is the one lane registry: a second hand-kept allowlist here rejected `tag` and
    # later `judge` (review/53 PR4 dry run) after both were fully wired everywhere else.
    if lane is not None and lane not in LANE_STAGES:
        raise ValueError(f"unknown lane {lane!r}")
    if shard_plan_path is not None and shard is None:
        raise ValueError("shard_plan_path requires shard=(K, N)")
    if state_snapshot_restored and shard_plan_path is None:
        raise ValueError("state_snapshot_restored requires a canonical shard plan")
    site_config = load_site_config(site_config_path)
    # Per-host concurrency caps (issue #39). Configure the process-global limiter once, before any
    # fetching, so both make_session and the ffmpeg fetch paths (media.py) honor it — bounding the
    # sharded burst that triggered the Granicus 403 / truncated-fetch storm.
    HOST_LIMITER.configure(site_config.get("provider_rate_limits", {}))
    cities = load_city_configs(config_dir, site_config.get("defaults", {}))
    selection_index = load_selection_index(cities)
    if only_slug:
        cities = filter_city_configs(cities, only_slug)
        if not cities:
            raise ValueError(f"no feed or city entity with slug {only_slug!r}")
    # H6b source/shard selection (by source_key, so a city's combined + per-board feeds stay
    # together in one shard and one record store). ``scoped`` marks a partial run for statesync.
    # Scoped lanes only own specific artifact blocks, so they must always route through merged
    # persistence even when running without --source or --shard. ``audio`` is included for the
    # same reason as the others below (CodeRabbit review on #1716): production always shards it
    # (`audio.yml`), but a valid unsharded `--lane audio` invocation must still route through
    # `push_records_merged` — the plain whole-snapshot `push_state()` the *unscoped* branch uses
    # has no `agenda_link_baseline` (or any other foreign-block preservation) and would silently
    # resurrect a concurrent agenda/chapter maintenance reset's tombstone, defeating this lane's
    # own TOCTOU protection (`merge_preserving_foreign`'s docstring; ARCHITECTURE.md's
    # maintenance-lease section).
    scoped = bool(
        source
        or shard
        or lane
        in {
            "audio",
            "tag",
            "moments",
            "diarize",
            "speaker-identity",
            "chapter-agenda",
            "chapter-locator",
            "chapter",
            "chapter-titles",
            "judge",
            "slides",
        }
    )
    if source:
        cities = [c for c in cities if source_key(c) == source]
        if not cities:
            raise ValueError(f"no source with key {source!r}")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    base_url = _resolve_base_url(base_url, site_config)

    state_dir = resolve_state_dir(site_config, output_dir)
    fingerprint = build_fingerprint(base_url)
    request_delay = float(site_config.get("request_delay_seconds", 0.1))
    max_workers = int(site_config.get("max_workers", 20))
    max_encodes_per_source = int(site_config.get("max_encodes_per_source", 1))
    defaults = site_config.get("defaults", {})
    native_audio_max_active = int(defaults.get("native_audio_max_active", 1))
    max_kbps = int(defaults.get("audio_max_kbps", 96))
    loudness_profile = str(defaults.get("audio_loudness_profile", ""))
    audio_processing_profile = str(defaults.get("audio_processing_profile", ""))

    # Per-episode transcribe ownership (review/18 §3.2): for an episode-unit plan this maps each
    # owned source to the subset of uids this shard transcribes/writes; None means source-atomic
    # (own every uid), preserving audio/align and unsharded behavior exactly.
    shard_owned_uids: dict[str, frozenset[str]] | None = None
    if shard is not None:
        k, n = shard
        if not (0 <= k < n):
            raise ValueError(f"shard {k}/{n} out of range (need 0 <= k < n)")
        plan_lane = lane or "audio"
        if shard_plan_path is not None:
            plan = load_shard_plan(shard_plan_path)
            plan_source_desc = f"loaded {shard_plan_path}"
        else:
            # Legacy/local path: compute once inside this process. Production ASR supplies the
            # immutable planner artifact so all four matrix jobs share one ownership decision.
            plan = create_shard_plan(
                cities,
                state_dir,
                lane=plan_lane,
                num_shards=n,
                defaults=defaults,
                asr_pipeline_version=ASR_PIPELINE_VERSION,
            )
            plan_source_desc = "computed in-process"
        owned, shard_owned_uids = episodes_for_shard(
            plan,
            lane=plan_lane,
            shard_index=k,
            num_shards=n,
            expected_sources={source_key(city) for city in cities},
        )
        uid_note = (
            f" uids={sum(len(u) for u in shard_owned_uids.values())}"
            if shard_owned_uids is not None
            else ""
        )
        print(
            f"shard plan: {plan_source_desc} lane={plan_lane} unit={plan.unit} "
            f"shard={k}/{n} sources={len(owned)}{uid_note}"
        )
        cities = [city for city in cities if source_key(city) in owned]
    # Backlog prioritization policy (H5). Built once per run so any windowed-recency horizon is
    # evaluated against a single ``now``. Empty/absent ⇒ behavior-preserving identity order.
    backlog_policy = load_backlog_policy(site_config)
    storage = make_storage(site_config, base_url, output_dir)
    DISTRIBUTED_PROVIDER_LEASES.configure(
        storage if not dry_run else None,
        site_config.get("provider_distributed_leases", {}),
        log=lambda msg: print(msg, flush=True),
        shard=f"{shard[0]}/{shard[1]}" if shard is not None else None,
    )
    # GPU/ASR execution backend (H13). ``local`` (in-process) by default; ``auto`` (H14a) returns a
    # DispatchCoordinator filling external free-tier GPU budgets first, overflowing to ``local``.
    # A dry run must never reach the live CAS budget ledger: pass storage=None so ``auto`` uses the
    # local-file budget path and a stray dispatch can't mutate the production R2 ledger.
    compute_backend = make_compute(
        site_config, state_dir=state_dir, storage=None if dry_run else storage
    )
    tag_backend = None
    moment_backend = None
    tagging_config = site_config.get("tagging") or {}
    moments_config = site_config.get("moments") or {}
    speakers_config = site_config.get("speakers") or {}
    # Per-run dispatch caps come from the same lane entry as the models, so a lane's
    # throughput bound and its ingress write budget are set side by side rather than in two
    # files that can disagree.
    tag_max_dispatches = lane_for("topic-tags:tagger").max_dispatches_per_run
    chapter_agenda_max_dispatches = lane_for("chapter-agenda").max_dispatches_per_run
    chapter_locator_max_dispatches = lane_for("chapter-locator").max_dispatches_per_run
    chapter_titles_max_dispatches = lane_for("chapter-titles").max_dispatches_per_run
    provider_chapter_titles_enabled = bool(site_config.get("provider_chapter_titles_enabled"))
    moment_max_dispatches = lane_for("r6-moments").max_dispatches_per_run
    # Ingress preflight: a lane the dispatch Worker would refuse today (daily DO row budget,
    # pending-queue cap, daily job cap, or its own budget) gets a zero per-run cap, so the stages
    # skip building its prompts instead of doing the work only to have every job rejected. The
    # run itself still goes ahead: the same stages apply already-completed deferred results to
    # episodes, and a closed lane (a full queue can stay closed for days) must not stall that.
    # A failed preflight closes only the affected dispatch lanes; render, enrichment, and polling
    # of already-completed results continue. Same URL precedence as
    # LLMBackendConfig.from_env().
    v2_url = os.environ.get("CITYPODS_LLM_DISPATCH_V2_URL") or os.environ.get("LLM_DISPATCH_V2_URL")
    judge_closed_caps: dict[str, int] = {}
    judging_config_enabled = bool((site_config.get("judging") or {}).get("enabled"))
    if not dry_run and phase != "render" and v2_url:
        closed = _closed_llm_lanes(
            {
                "topic-tags:tagger": tagging_config.get("enabled"),
                "chapter-agenda": True,
                "chapter-locator": True,
                # review/62: only its own lane's run, and only once generation is switched on.
                "chapter-titles": lane == "chapter-titles" and provider_chapter_titles_enabled,
                "r6-moments": moments_config.get("enabled"),
                # The judge lanes are preflighted only for the judge lane's own run: a Worker that
                # is down or refusing ingress would otherwise cost a full planning pass (about 50
                # minutes) and end in a red run (2026-10-13: HTTP 500 on every enqueue).
                "judge:anchor": lane == "judge" and judging_config_enabled,
                "judge:sibling": lane == "judge" and judging_config_enabled,
                "judge:adjudicator": lane == "judge" and judging_config_enabled,
            }
        )
        for judge_purpose in ("judge:anchor", "judge:sibling", "judge:adjudicator"):
            if judge_purpose in closed:
                judge_closed_caps[judge_purpose] = 0
        if "topic-tags:tagger" in closed:
            tag_max_dispatches = 0
        if "chapter-agenda" in closed:
            chapter_agenda_max_dispatches = 0
        if "chapter-locator" in closed:
            chapter_locator_max_dispatches = 0
        if "chapter-titles" in closed:
            chapter_titles_max_dispatches = 0
        if "r6-moments" in closed:
            moment_max_dispatches = 0
    # Rendering is deliberately a no-LLM phase.  It restores already-persisted records and
    # projects them into feeds; it must not construct a dispatch backend (or require LLM secrets)
    # merely because tagging is enabled in site_config.yml.
    if tagging_config.get("enabled") and not dry_run and phase != "render":
        from dataclasses import replace as _dc_replace

        from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig

        try:
            # Routes come from `llm_lanes["topic-tags:tagger"]` (review/44 Phase 4), the same
            # block the ingress Worker's reservation map is compiled from, so a lane's models and
            # its write budget can never describe different things. `models[0]` is the stable
            # recipe/calibration route (see llm_tag_suggestions); the rest are extra routes the
            # scheduler may spill onto for throughput once the primary's own per-minute/daily
            # window fills, each an independent free-tier pool.
            tagger_lane = lane_for("topic-tags:tagger")
            primary_model = tagger_lane.primary_model
            additional_models = tagger_lane.additional_models
            # Start from LLMBackendConfig.from_env() -- the complete, single source of truth for
            # every dispatch-relevant environment variable (dispatch_v2_url/dispatch_v2_auth_token,
            # daily_ingest_cap) -- and override only the fields site_config.yml's tagging block
            # actually owns. LLMBackendConfig has no env-reading __post_init__, so a hand-copied
            # config silently leaves any omitted field None (the 2026-08-18 incident in
            # review/44); building from .from_env() means a future field can't miss this site.
            tag_backend = LiteLLMBackend(
                _dc_replace(
                    LLMBackendConfig.from_env(),
                    model=primary_model,
                    additional_models=additional_models,
                    mode=str(tagging_config.get("llm_mode", "direct")),
                    timeout_seconds=float(tagging_config.get("timeout_seconds", 30.0)),
                ),
                # R13's scheduler/budget ledger needs CAS-capable storage (state/llm_budget.json,
                # state/llm_deferred/); the same storage already used for the whole build. tags.py
                # only sets job.inputs["llm_policy"] when this is actually CAS-capable, so a local
                # LocalStorage backend (no R2 configured) keeps tagging on the pre-R13 static path
                # instead of failing for lack of scheduler storage.
                storage=storage,
            )
        except ValueError as exc:
            # A misconfigured LLM route (e.g. dispatch mode with no LLM_DISPATCH_V2_URL) must not
            # take down the whole build: fall back to rule-based tags only, same as any other
            # "LLM unavailable" outcome.
            print(
                f"tagging: LLM backend unavailable ({exc}); rule-based tags only", file=sys.stderr
            )
    if moments_config.get("enabled") and not dry_run and phase != "render":
        from dataclasses import replace as _dc_replace

        from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig

        try:
            moments_lane = lane_for("r6-moments")
            moment_models = list(moments_lane.models)
            moment_primary = moments_lane.primary_model
            moment_backend = LiteLLMBackend(
                _dc_replace(
                    LLMBackendConfig.from_env(),
                    model=moment_primary,
                    additional_models=tuple(
                        model for model in moment_models if model != moment_primary
                    ),
                    mode=str(moments_config.get("llm_mode", "dispatch")),
                    timeout_seconds=float(moments_config.get("timeout_seconds", 90.0)),
                ),
                storage=storage,
            )
        except ValueError as exc:
            print(f"moments: LLM backend unavailable ({exc}); moments deferred", file=sys.stderr)
    judge_backend = None
    judging_config = site_config.get("judging") or {}
    # review/53: the judge lane dispatches only through the Worker (the anchor, Gemini Decision 1,
    # is api_shape decisions and has no direct transport; review/58 WP9); nothing is built unless
    # judging is enabled for this lane.
    if lane == "judge" and judging_config.get("enabled") and not dry_run and phase != "render":
        from dataclasses import replace as _dc_replace

        from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig

        try:
            judge_backend = LiteLLMBackend(
                _dc_replace(
                    LLMBackendConfig.from_env(),
                    model=lane_for("judge:anchor").primary_model,
                    additional_models=(),
                    mode="dispatch",
                ),
                storage=storage,
            )
        except ValueError as exc:
            print(f"judge: LLM backend unavailable ({exc}); judging deferred", file=sys.stderr)
    if _compute_backend_holder is not None:
        _compute_backend_holder.append(compute_backend)

    # Wall-clock mark for the *heavy-phase start*, captured before the durable-state restore below.
    # The `tag` lane's graceful-yield deadline is anchored to this (not to a `monotonic()` read
    # taken after the restore) so that time spent restoring counts against its short job budget:
    # otherwise a slow restore pushes that deadline out past GitHub's hard job timeout and the run
    # is cancelled with nothing produced, instead of yielding and persisting first. See the `tag`
    # branch of the time-bounded budget setup below.
    enrich_phase_start = time.monotonic()

    # Only the two R7 ledger lanes (and a full local run) use the multi-gigabyte turn-evidence
    # file; every other run leaves it in the bucket.
    reads_turn_evidence = phase != "render" and lane in {None, "diarize", "speaker-identity"}

    # Restore the durable state snapshot from the bucket (canonical) before loading any state,
    # so a missing/evicted actions/cache self-heals instead of losing derived artifacts.
    if not dry_run and not state_snapshot_restored:
        if shard is not None or source:
            owned_sources = owned if shard is not None else {source}
            from citypods.statesync import shard_pull_prefixes

            restored = pull_state(
                storage, state_dir, only_prefixes=shard_pull_prefixes(owned_sources)
            )
        else:
            restored = pull_state(storage, state_dir, include_on_demand=reads_turn_evidence)
        if restored:
            from citypods.events import emit_event

            emit_event("state_restore", outcome="completed", source_count=restored)
            print(f"state: restored {restored} file(s) from durable storage")
    elif state_snapshot_restored:
        print("state: using canonical pre-matrix snapshot; durable restore already completed")
    if shard is not None and shard_plan_path is not None and plan.snapshot_fingerprint:
        snapshot_fingerprint = state_snapshot_fingerprint(state_dir)
        if plan.snapshot_fingerprint != snapshot_fingerprint:
            raise ValueError(
                "shard plan snapshot fingerprint does not match the local canonical snapshot"
            )
    # H14a: adopt the unexpired dispatch leases from the restored manifest, so a transcript a prior
    # run handed to an external worker (still in flight) isn't dispatched again this run.
    if isinstance(compute_backend, DispatchCoordinator):
        compute_backend.seed_leases(load_manifest(state_dir))
    cache = load_etag_cache(state_dir)
    refresh_state = load_refresh_state(state_dir)

    # Phase wiring: which stages run, whether we render docs/, and whether the run is time-bounded.
    # Only the heavy phases ("enrich"/"all", which encode) carry the wall-clock budget + graceful
    # yield; "render" is cheap and must always finish so the deploy isn't gated on a budget.
    do_render = phase in ("all", "render")
    time_bounded = phase in ("all", "enrich")
    # H11b: render writes ONLY docs/ — it persists no records and never pushes/reconciles durable
    # state. The audio/ASR enrich workflows are the sole record writers, so a stale render push can
    # no longer silently erase a transcript/hosted-audio they wrote (the record-write race that the
    # render-only deploy split would otherwise open — review/12 §H6/H11b).
    persist_records = phase != "render"
    stages = {"render": render_stages, "enrich": enrich_stages, "all": default_stages}[phase]()
    if (site_config.get("moments") or {}).get("enabled") and phase != "render":
        stages.extend(r6_stages())
    if resource_links_enabled(site_config) and phase != "render":
        stages.extend(resources_stages())
    if speakers_config.get("enabled") and phase != "render":
        stages.extend(r7_stages())
    # Generated chaptering is an explicitly separate asynchronous lane.  It is not included in
    # ordinary audio/enrich runs because agenda/transcript prerequisites may complete in different
    # workflows and the initial rollout is a served-time overlay, not an audio-affecting change.
    if lane == "judge":
        stages = judge_stages()
    elif lane == "chapter-agenda":
        stages = [AgendaChapterCandidatesStage()]
    elif lane == "chapter-locator":
        stages = [ChapterBoundaryLocatorStage()]
    elif lane == "chapter":
        stages = [AgendaChapterCandidatesStage(), ChapterBoundaryLocatorStage()]
    elif lane == "chapter-titles":
        # review/62: provider chapter display titles; never part of an audio or enrich run.
        stages = [ProviderChapterTitlesStage()]
    elif lane == "slides":
        # review/61: on by default; `slides.enabled: false` in site_config is the kill switch.
        slides_site = site_config.get("slides") or {}
        stages = slides_stages() if slides_site.get("enabled", True) is not False else []

    # A time-bounded phase processes recordings (encode, chapter scrape) until a shared ``stop``
    # predicate goes True: the wall-clock window is spent, or a newer Build & Deploy run is queued
    # behind this one (graceful yield — let the next run take over without hard-cancelling the
    # in-flight deploy). No count budget: with variable per-recording cost, wall-clock is the bound.
    stop: StopSignal | None = None
    deadline: float | None = None
    asr_start_deadline: float | None = None
    asr_backstop_deadline: float | None = None
    diarize_start_deadline: float | None = None
    diarize_backstop_deadline: float | None = None
    tag_llm_deadline: datetime | None = None
    ctx: StageContext | None = None
    if time_bounded:
        safety = float(defaults.get("budget_safety", 0.8))
        window_min = float(defaults.get("run_time_budget_minutes", 0))
        superseded = _superseded_for_lane(lane)
        if lane in {"transcribe", "align"}:
            start_cutoff_min = float(defaults.get("asr_start_cutoff_minutes", 285))
            backstop_min = float(defaults.get("asr_backstop_minutes", 350))
            now = time.monotonic()
            asr_start_deadline = now + start_cutoff_min * 60 if start_cutoff_min > 0 else None
            asr_backstop_deadline = now + backstop_min * 60 if backstop_min > 0 else None
            deadline = asr_start_deadline
            stop = StopSignal(deadline=deadline, superseded=superseded)
            print(
                f"budget: {lane} start cutoff {start_cutoff_min:.0f}m, "
                f"backstop {backstop_min:.0f}m (+ yield before new starts if superseded)"
            )
        elif lane == "diarize":
            start_cutoff_min = float(defaults.get("diarize_start_cutoff_minutes", 285))
            # Two tiers, mirroring ASR: the cutoff bounds what may *begin*, the backstop bounds
            # how long an already-running item may keep the job alive. With a worker pool this
            # matters more than it did serially -- without it a single estimate miss can hold
            # every worker's results hostage until the runner is killed (review/31 §A.4).
            backstop_min = float(defaults.get("diarize_backstop_minutes", 320))
            # Anchored to the start of the enrich phase, not to now: `pull_state()` restores a
            # snapshot of thousands of objects before this point, and any minutes it spends would
            # otherwise push the 320m backstop past the workflow's own 330m timeout -- so Actions
            # would kill the job before deferred records persist, which is the outcome the
            # backstop exists to prevent. The tag lane already subtracts this elapsed time.
            diarize_start_deadline = (
                enrich_phase_start + start_cutoff_min * 60 if start_cutoff_min > 0 else None
            )
            diarize_backstop_deadline = (
                enrich_phase_start + backstop_min * 60 if backstop_min > 0 else None
            )
            deadline = diarize_start_deadline
            stop = StopSignal(deadline=deadline, superseded=superseded)
            print(
                f"budget: diarize start cutoff {start_cutoff_min:.0f}m, "
                f"backstop {backstop_min:.0f}m "
                "(measured per-recipe admission + yield if superseded)"
            )
        elif lane == "tag":
            lane_window_key = f"{lane}_run_time_budget_minutes"
            lane_window_min = float(defaults.get(lane_window_key, 140))
            lane_deadline_secs = lane_window_min * 60 * safety
            remaining_secs = max(0.0, lane_deadline_secs - (time.monotonic() - enrich_phase_start))
            deadline = (time.monotonic() + remaining_secs) if lane_window_min > 0 else None

            # Active stop trigger: once the tagger quota is exhausted, stop.
            def _tag_quotas_exhausted() -> bool:
                return ctx is not None and ctx.tag_llm_dispatch_exhausted.is_set()

            stop = StopSignal(
                deadline=deadline,
                superseded=superseded,
                exhausted=_tag_quotas_exhausted,
                exhausted_reason="tagging quota achieved",
            )
            if lane_window_min > 0:
                print(
                    f"budget: {lane} window {lane_window_min:.0f}m × {safety} "
                    "(+ yield if quota exhausted or superseded)"
                )
            tag_llm_deadline = None
        elif lane == "judge":
            # The judge lane reads persisted candidates and enqueues queue-only v2 packets; its run
            # caps bound the work, and this window bounds a pass over a large backlog.
            judge_window_min = float(
                defaults.get("judge_run_time_budget_minutes", JUDGE_RUN_TIME_BUDGET_MINUTES)
            )
            judge_deadline_secs = judge_window_min * 60 * safety
            remaining_secs = max(0.0, judge_deadline_secs - (time.monotonic() - enrich_phase_start))
            deadline = (time.monotonic() + remaining_secs) if judge_window_min > 0 else None
            stop = StopSignal(deadline=deadline, superseded=superseded)
            print(
                f"budget: {lane} window {judge_window_min:.0f}m x {safety} (+ yield if superseded)"
            )
            tag_llm_deadline = None
        elif lane == "moments":
            # Moments lane only prepares queue-only v2 requests. It has no per-pass slot budget
            # (review/58 section 12.1): the dispatch Worker's admission gates bound what it takes.
            stop = StopSignal(superseded=superseded)
            print(f"budget: {lane} Worker-admission-bounded (+ yield if superseded)")
            tag_llm_deadline = None
        elif lane == "slides":
            # review/61: each episode streams its video once; the window bounds how many start.
            slides_window_min = float(defaults.get("slides_run_time_budget_minutes", 150))
            slides_deadline_secs = slides_window_min * 60 * safety
            slides_elapsed = time.monotonic() - enrich_phase_start
            remaining_secs = max(0.0, slides_deadline_secs - slides_elapsed)
            deadline = (time.monotonic() + remaining_secs) if slides_window_min > 0 else None
            stop = StopSignal(deadline=deadline, superseded=superseded)
            if slides_window_min > 0:
                print(
                    f"budget: {lane} window {slides_window_min:.0f}m × {safety} "
                    "(+ yield if superseded)"
                )
        elif lane in {"chapter-agenda", "chapter-locator", "chapter", "chapter-titles"}:
            # Chapter jobs are queued rather than held on a runner. The wall-clock stop bounds
            # this producer pass only; accepted Worker jobs remain durable and drain afterward.
            chapter_window_min = float(defaults.get("chapter_run_time_budget_minutes", 240))
            chapter_deadline_secs = chapter_window_min * 60 * safety
            remaining_secs = max(
                0.0, chapter_deadline_secs - (time.monotonic() - enrich_phase_start)
            )
            deadline = (time.monotonic() + remaining_secs) if chapter_window_min > 0 else None
            stop = StopSignal(deadline=deadline, superseded=superseded)
            if chapter_window_min > 0:
                print(
                    f"budget: {lane} window {chapter_window_min:.0f}m × {safety} "
                    "(+ yield if superseded)"
                )
        else:
            deadline = (time.monotonic() + window_min * 60 * safety) if window_min > 0 else None
            stop = StopSignal(deadline=deadline, superseded=superseded)
            if window_min > 0:
                print(
                    f"budget: wall-clock window {window_min:.0f}m × {safety} "
                    "(+ yield if superseded)"
                )
        # Loud, once-per-run signal if graceful yield can't work (token dropped, e.g. via repo
        # settings rather than the workflow YAML the contract test guards). Without it the run is
        # bounded only by the wall-clock window — easy to miss, since the check fails open silently.
        if os.environ.get("GITHUB_ACTIONS") and not os.environ.get("GITHUB_TOKEN"):
            print(
                "warning: GITHUB_TOKEN unset — graceful yield disabled; run bounded only by window"
            )

    # Hard per-encode wall-clock cap: ffmpeg/ffprobe read the (remote) source directly, so a source
    # that stalls would otherwise hang a worker indefinitely — and ``stop()`` can't preempt a thread
    # parked in subprocess.run, so it would pin the whole build until GitHub's 6h cap. 0 = no cap.
    # Recalibrated 2026-07-02 (issue #497) from 45min against a very conservative 12h longest-
    # meeting ceiling (see ``DEFAULT_SOURCE_MEDIA_MAX_BYTES`` in citypods/media.py for how that
    # figure was derived) and a conservative 20 Mbps floor for a legitimately slow-but-not-stalled
    # transfer of the new 54 GB size cap: 54e9 bytes * 8 / 20 Mbps = 21,600s ≈ 360min. The
    # independent ``-rw_timeout``/``_STALL_TIMEOUT_US`` (120s zero-progress) stall detector is the
    # first line of defense for a truly hung connection; this is the belt-and-suspenders backstop
    # for a degraded-but-still-progressing one.
    encode_timeout_min = float(defaults.get("audio_encode_timeout_minutes", 360))
    # Bounds the *local* multi-segment concat decode+re-encode separately from the network-fetch
    # timeout above (audio-workflow review, 2026-07-19): that step has no network I/O — every input
    # is already downloaded with a known duration — so real runs finish in seconds to a couple of
    # minutes even for a multi-hour meeting. Inheriting the full network-fetch budget let one
    # pathological concat (a corrupted upstream segment stalling ffmpeg's decoder) silently consume
    # an entire shard's job budget every run before GitHub's hard 6h ceiling force-killed it. See
    # ``DEFAULT_AUDIO_CONCAT_TIMEOUT_SECONDS`` in citypods/media.py for the calibration.
    concat_timeout_min = float(
        defaults.get("audio_concat_timeout_minutes", DEFAULT_AUDIO_CONCAT_TIMEOUT_SECONDS / 60)
    )
    # Media-specific size ceiling (issue #497) for direct ffmpeg source fetches — separate from any
    # HTTP response cap. 0/blank disables the preflight guard.
    media_max_bytes_raw = defaults.get("source_media_max_bytes", DEFAULT_SOURCE_MEDIA_MAX_BYTES)
    media_max_bytes = int(media_max_bytes_raw) if media_max_bytes_raw else None
    ffmpeg_threads_raw = defaults.get("audio_ffmpeg_threads")
    if ffmpeg_threads_raw is None:
        ffmpeg_threads = max(1, (os.cpu_count() or 1) // max(1, native_audio_max_active))
    else:
        ffmpeg_threads = max(1, int(ffmpeg_threads_raw))
    ffmpeg_memory_floor_mb = float(
        defaults.get(
            "audio_ffmpeg_memory_floor_mb",
            defaults.get("resource_guard_min_available_mb", 1536),
        )
    )
    ffmpeg_memory_floor_bytes = (
        int(ffmpeg_memory_floor_mb * 1024 * 1024) if ffmpeg_memory_floor_mb > 0 else None
    )
    _native_work_gate: NativeWorkGate | None = (
        NativeWorkGate(
            max_audio_active=native_audio_max_active,
            log=lambda msg: print(msg, flush=True),
        )
        if time_bounded and not dry_run
        else None
    )
    # Per-tenant Granicus transport telemetry (direct / Worker-fallback / truncation) for the H16
    # acceptance report. The rate-limit circuit breaker that previously lived here was removed in
    # GH#353 — it never tripped across audio runs #51–#56 (the runner 403s were egress IP
    # reputation, handled by the Worker), and the lease ceiling plus per-episode backoff bound load.
    _transport_telemetry: ProviderTransportTelemetry | None = ProviderTransportTelemetry(
        site_config.get("provider_transport_telemetry_domains", [])
    )
    if not _transport_telemetry.has_domains():
        _transport_telemetry = None
    owns_ffmpeg = ffmpeg is None
    ffmpeg = ffmpeg or CommandFfmpeg(
        max_kbps=max_kbps,
        timeout_seconds=(encode_timeout_min * 60) if encode_timeout_min > 0 else None,
        threads=ffmpeg_threads,
        memory_floor_bytes=ffmpeg_memory_floor_bytes,
        phase_gate=_native_work_gate,
        finalize_workers=int(defaults.get("audio_finalize_workers", 2)),
        transport_telemetry=_transport_telemetry,
        stop=stop,
        max_media_bytes=media_max_bytes,
    )
    source_cache = (
        SourceCache(
            ffmpeg_binary=getattr(ffmpeg, "binary", "ffmpeg"),
            timeout_seconds=getattr(ffmpeg, "timeout_seconds", None),
            memory_floor_bytes=getattr(ffmpeg, "memory_floor_bytes", None),
            transport_telemetry=_transport_telemetry,
            stop=stop,
            max_media_bytes=getattr(ffmpeg, "max_media_bytes", media_max_bytes),
            threads=getattr(ffmpeg, "threads", ffmpeg_threads),
            concat_timeout_seconds=(concat_timeout_min * 60) if concat_timeout_min > 0 else None,
        )
        if not dry_run
        else None
    )
    asr_abandoned_event = threading.Event() if time_bounded and not dry_run else None
    # Predicted-memory admission for audio encodes (H8): reserve each encode's estimated peak RSS
    # against a budget so a new encode begins only with real headroom — a leading signal the
    # instantaneous mem_available gate lacks (a long loudnorm encode grows for minutes before it
    # nears the floor). 0/blank budget disables it (falls back to the resource_admission gate).
    _memory_budget_mb = float(defaults.get("audio_memory_budget_mb", 0) or 0)
    _memory_reservation: MemoryReservation | None = (
        MemoryReservation(
            budget_bytes=int(_memory_budget_mb * 1024 * 1024),
            log=lambda msg: print(msg, flush=True),
        )
        if time_bounded and not dry_run and _memory_budget_mb > 0
        else None
    )
    # Same predicted-peak-RSS admission for the diarize worker pool (review/31 §A.4). Several
    # concurrent workers each grow with their own meeting's length (~350MB + ~950MB/hour,
    # measured), and the runner is OOM-killed as a whole, so concurrency has to be bounded by
    # predicted memory as well as by vCPU count. 0/blank disables it (a one-worker run has
    # nothing to contend with).
    #
    # `diarize_memory_ceiling_bytes` reduces the configured budget once by
    # `DIARIZE_RSS_SPIKE_MARGIN_BYTES` before it ever reaches `MemoryReservation` -- a fixed
    # amount of headroom the steady-state linear model can't see coming (a transient allocation
    # spike from an onnxruntime kernel failure, sized from real production evidence; see that
    # constant's own comment), kept spare regardless of how full the steady-state accounting
    # says the budget already is. Subtracted once from the *ceiling*, not once per worker: the
    # trigger is data-dependent and rare, not a certainty every concurrent worker hits at once.
    from citypods.diarize import diarize_memory_ceiling_bytes

    _diarize_memory_budget_mb = float((speakers_config or {}).get("memory_budget_mb", 0) or 0)
    _diarize_ceiling_bytes = diarize_memory_ceiling_bytes(_diarize_memory_budget_mb)
    _diarize_memory_reservation: MemoryReservation | None = (
        MemoryReservation(
            budget_bytes=_diarize_ceiling_bytes,
            log=lambda msg: print(msg, flush=True),
        )
        if not dry_run and _diarize_ceiling_bytes > 0
        else None
    )
    transcript_quality_routes = load_quality_routes(
        site_config, state_dir, storage=None if dry_run else storage
    )
    # Review/53 PR6: finalized weekly-audit answers, imported into the ledgers by the judge lane.
    judge_audit_rows: dict = {}
    if lane == "judge" and judging_config.get("enabled") and not dry_run:
        from citypods.judging.audit import AuditState, import_rows

        judge_audit_rows = import_rows(AuditState.load(state_dir))
    ctx = StageContext(
        storage=storage,
        ffmpeg=ffmpeg,
        max_kbps=max_kbps,
        dry_run=dry_run,
        reference_chapter_overlays_enabled=bool(
            site_config.get("reference_chapter_overlays_enabled", False)
        ),
        provider_chapter_titles_enabled=provider_chapter_titles_enabled,
        chapter_titles_transcript_fallback=bool(
            site_config.get("provider_chapter_titles_transcript_fallback_enabled", False)
        ),
        chapter_titles_bundle_meetings=bool(
            site_config.get("provider_chapter_titles_bundle_meetings", False)
        ),
        embedded_chapter_overlays_enabled=bool(
            site_config.get("embedded_chapter_overlays_enabled", False)
        ),
        embedded_chapters_flame_enabled=bool(
            site_config.get("embedded_chapters_flame_enabled", False)
        ),
        embedded_chapters_mp3_kbps=int(site_config.get("embedded_chapters_mp3_kbps", 96)),
        embedded_chapters_per_run=(
            int(site_config["embedded_chapters_per_run"])
            if site_config.get("embedded_chapters_per_run") is not None
            else None
        ),
        compute_backend=compute_backend,
        state_dir=state_dir,
        tag_backend=tag_backend,
        moment_backend=moment_backend,
        judge_backend=judge_backend,
        judging_config=judging_config,
        judge_audit_rows=judge_audit_rows,
        # A judge lane the Worker reports closed starts with no packets to send this run.
        judge_run_caps=judge_closed_caps,
        taxonomy_path=Path(tagging_config.get("taxonomy_path", "config/taxonomy.yml")),
        moment_evaluation_config=dict(moments_config),
        slides_config=dict(site_config.get("slides") or {}),
        resource_links_config=dict(site_config.get("resource_links") or {}),
        moment_max_dispatches=moment_max_dispatches,
        speaker_registry_path=state_dir
        / str(speakers_config.get("registry_path", "r7_speaker_registry.json")),
        speaker_evaluation_state_path=state_dir
        / str(speakers_config.get("evaluation_state_path", "r7_speaker_evaluation.json")),
        speaker_turn_evidence_path=state_dir
        / str(speakers_config.get("turn_evidence_path", "r7_speaker_turn_evidence.json")),
        diarize_runtime_log_path=state_dir
        / str(speakers_config.get("runtime_state_path", "r7_diarization_runtime.json")),
        speaker_config=speakers_config,
        diarize_start_deadline=diarize_start_deadline,
        diarize_backstop_deadline=diarize_backstop_deadline,
        diarize_start_reserve_seconds=float(defaults.get("diarize_start_reserve_seconds", 15 * 60)),
        diarize_memory_reservation=_diarize_memory_reservation,
        stop=stop,
        # Production leaves chapters bounded only by the wall-clock window (let the backlog
        # backfill fully over runs). ``--chapters-cap`` adds a small count bound *only* for the PR
        # preview, whose sanity-check should finish in seconds and starts with no cached chapters.
        chapters_per_source=chapters_cap if chapters_cap is not None else 10_000,
        # Loudness normalization config (#151).
        loudness_profile=loudness_profile,
        audio_processing_profile=audio_processing_profile,
        # Silence-trim planner config (#111).
        trim_silence=bool(defaults.get("trim_silence", False)),
        silence_noise_db=float(defaults.get("silence_noise_db", -40.0)),
        silence_lead_trail_min_s=float(defaults.get("silence_lead_trail_min_s", 1.0)),
        silence_mid_min_s=float(defaults.get("silence_mid_min_s", 10.0)),
        silence_min_served_seconds=float(defaults.get("silence_min_served_seconds", 5.0)),
        silence_min_served_fraction=float(defaults.get("silence_min_served_fraction", 0.02)),
        max_encodes_per_source=max_encodes_per_source,
        audio_queue_lookahead=max(0, int(defaults.get("audio_queue_lookahead", 4))),
        backlog_policy=backlog_policy,
        transcript_quality_routes=transcript_quality_routes,
        source_cache=source_cache,
        # One list_objects listing per source for this build, shared by every AudioStage call for
        # that source — the global queue (H5 PR3) invokes AudioStage once per episode, so without
        # this the same source's storage prefix would be re-listed once per episode (issue #344).
        hosted_keys_cache=HostedKeysCache(),
        resource_admission=_resource_admission_from_defaults(
            defaults,
            time_bounded=time_bounded,
            dry_run=dry_run,
        ),
        native_work_gate=_native_work_gate,
        memory_reservation=_memory_reservation,
        transport_telemetry=_transport_telemetry,
        # Global semaphore limiting concurrent ASR inference calls. ASR is CPU-bound;
        # N simultaneous inference calls each get 1/N of available CPU, making each
        # N× slower. asr_workers=1 (default) serialises all ASR, giving each call full
        # CPU and making runtime predictable. Raise only if you have spare memory for
        # multiple model instances (see asr_workers docs in site_config.yml).
        asr_semaphore=threading.Semaphore(int(defaults.get("asr_workers", 1)))
        if not dry_run and defaults.get("asr_enabled", True)
        else None,
        asr_timeout_base_seconds=float(defaults.get("asr_timeout_base_minutes", 15)) * 60,
        asr_timeout_per_hour_seconds=float(defaults.get("asr_timeout_per_audio_hour_minutes", 30))
        * 60,
        asr_timeout_safety_margin=float(defaults.get("asr_timeout_safety_margin", 1.2)),
        asr_start_deadline=asr_start_deadline if lane in {"transcribe", "align"} else deadline,
        asr_deadline=asr_backstop_deadline if lane in {"transcribe", "align"} else deadline,
        asr_timeout_budget_reserve_seconds=float(
            defaults.get("asr_timeout_budget_reserve_minutes", 0)
        )
        * 60,
        asr_runtime_log_path=state_dir / ASR_RUNTIME_LOG_NAME,
        transcript_quality_state_dir=None if dry_run else state_dir,
        transcript_quality_raw_log_cap=load_quality_config(site_config).raw_log_cap,
        asr_local_max_duration_hours=float(defaults.get("asr_local_max_duration_hours", 4)),
        asr_abort_event=threading.Event()
        if not dry_run and defaults.get("asr_enabled", True)
        else None,
        asr_abandoned_event=asr_abandoned_event,
        fast_yield_exit=(
            _fast_yield_exit
            if phase == "enrich"
            and lane not in {"transcribe", "align"}
            and os.environ.get("GITHUB_ACTIONS")
            else None
        ),
        lane=lane,
        tag_llm_deadline=tag_llm_deadline,
        tag_max_dispatches=tag_max_dispatches,
        chapter_agenda_max_dispatches=chapter_agenda_max_dispatches,
        chapter_locator_max_dispatches=chapter_locator_max_dispatches,
        chapter_titles_max_dispatches=chapter_titles_max_dispatches,
    )
    pipeline = SourcePipeline(
        state_dir=state_dir,
        stages=stages,
        ctx=ctx,
        full_artifact_episodes=int(
            defaults.get("full_artifact_episodes", DEFAULT_FULL_ARTIFACT_EPISODES)
        ),
        metadata_retention_episodes=int(
            defaults.get("metadata_retention_episodes", DEFAULT_METADATA_RETENTION_EPISODES)
        ),
        max_archive_age_years=float(
            defaults.get("max_archive_age_years", DEFAULT_MAX_ARCHIVE_AGE_YEARS)
        ),
        persist_records=persist_records,
        refresh_state=refresh_state,
        refresh_ttl_hours=float(defaults.get("source_refresh_ttl_hours", 0.0)),
        refresh_full_days=float(defaults.get("source_refresh_full_refresh_days", 7.0)),
    )

    # Pre-load the Whisper model BEFORE the parallel worker pool starts.
    #
    # Problem: loading the 1617 MB float16 model peaks at ~5.5 GB RAM (float16 → float32
    # intermediate → int8 conversion).  With max_workers=20 sources × max_encodes_per_source=4
    # workers = up to 80 concurrent ffmpeg processes (~150 MB each = 12 GB), the model load
    # coinciding with peak audio-encode concurrency totals ~18+ GB — over the 16 GB runner
    # limit, causing the Linux OOM killer to send SIGKILL (exit 137).
    #
    # Fix: load the model here, before the pool opens, so its 5.5 GB peak is resolved to the
    # ~800 MB int8 steady state before any ffmpeg processes spawn.  The process-level cache in
    # asr.py means every TranscriptStage worker reuses this single loaded instance.
    results: list[CityResult] = []
    heartbeat_interval = _heartbeat_interval_seconds()
    heartbeat_requested = "CITYPODS_HEARTBEAT_SECONDS" in os.environ
    heartbeat_enabled = (
        time_bounded
        and not dry_run
        and (bool(os.environ.get("GITHUB_ACTIONS")) or heartbeat_requested)
    )
    build_start = time.monotonic()
    try:
        with _ResourceHeartbeat(
            enabled=heartbeat_enabled,
            label="enrich" if phase == "enrich" else phase,
            root=output_dir,
            interval_seconds=heartbeat_interval,
            stall_dump_seconds=_stall_dump_seconds() if heartbeat_enabled else 0.0,
            native_work_gate=_native_work_gate,
            resource_admission=ctx.resource_admission,
        ) as _hb:
            # Pre-load only the ASR model the active lane will use, so a transcribe shard never
            # pulls in WhisperX and an align shard never pulls in faster-whisper (H6b). The audio
            # and tag lanes load nothing -- neither runs TranscriptStage (LANE_STAGES).
            # ``lane=None`` (combined enrich) keeps the faster-whisper preload as before.
            if (
                time_bounded
                and not dry_run
                and storage is not None
                and lane not in ("audio", "tag", "moments", "judge", "slides")
                and not getattr(compute_backend, "isolates_inference", False)
            ):
                _try_preload_asr_model(defaults, lane=lane)

            if phase == "enrich":
                # Lanes with no audio pass (`tag`, `diarize`, `speaker-identity`, `judge`,
                # `chapter-titles`) have no free mid-run persist boundary --
                # see `_run_enrich_global_queue`'s `mid_run_checkpoint` docstring. Always route
                # through the foreign-block-preserving merged push (records only; no calendar/
                # run_events/asr-runtime-log/reconcile -- those aren't what a mid-run checkpoint
                # protects and a periodic sweep of remote-only objects has no place running
                # mid-pass), regardless of `scoped`: `tag.yml` runs unsharded (no --source/--shard),
                # so `scoped` is always False here, and it is isolated from `audio.yml`/`asr.yml`
                # only by its own concurrency group -- those lanes' workflows are free to run at the
                # same wall-clock time. The plain whole-snapshot `push_state()` the *unscoped*
                # end-of-run push below uses would clobber whatever those concurrent runs wrote
                # since this run started. `push_records_merged` re-reads the freshest remote and
                # preserves the blocks this lane doesn't own either way, so it is never less safe
                # than `push_state()` even for a genuinely full/unsharded run -- just correct for
                # the common case where this "unscoped" run still shares state with sibling lanes.
                # A failed checkpoint push must not abort the run: the end-of-run push still gets a
                # chance, and losing one checkpoint only widens the loss window, it doesn't lose
                # more than today's all-or-nothing behavior would have anyway.
                def _lane_checkpoint_push() -> None:
                    try:
                        owned = sorted({source_key(c) for c in cities})
                        pushed = push_records_merged(
                            storage,
                            state_dir,
                            owned,
                            protected_blocks=protected_blocks_for_lane(lane),
                            lane=lane,
                            owned_uids=shard_owned_uids,
                            log=lambda msg: print(msg, flush=True),
                        )
                        if pushed:
                            print(
                                f"state: {lane} lane checkpoint pushed {pushed} file(s) to durable "
                                "storage",
                                flush=True,
                            )
                        if lane in {"diarize", "speaker-identity"}:
                            speaker_paths = [
                                str(
                                    speakers_config.get("registry_path", "r7_speaker_registry.json")
                                ),
                                str(
                                    speakers_config.get(
                                        "evaluation_state_path", "r7_speaker_evaluation.json"
                                    )
                                ),
                            ]
                            if lane == "diarize":
                                speaker_paths.extend(
                                    (
                                        str(
                                            speakers_config.get(
                                                "turn_evidence_path",
                                                "r7_speaker_turn_evidence.json",
                                            )
                                        ),
                                        str(
                                            speakers_config.get(
                                                "runtime_state_path",
                                                "r7_diarization_runtime.json",
                                            )
                                        ),
                                    )
                                )
                            pushed = push_state(
                                storage,
                                state_dir,
                                only_paths=speaker_paths,
                                log=lambda msg: print(msg, flush=True),
                            )
                            if pushed:
                                print(
                                    f"state: {lane} private checkpoint pushed {pushed} file(s)",
                                    flush=True,
                                )
                    except Exception as exc:  # noqa: BLE001 — see comment above
                        print(f"state: {lane} lane checkpoint push failed: {exc}", flush=True)

                # H5 PR3: the heavy production phase uses the global two-pass queue for true
                # newest-everywhere-first prioritization across all sources (the per-source pool
                # below can only order within a source). Renderless by definition.
                polling_cities = [c for c in cities if c.lifecycle.polls_provider()]
                retired_cities = [c for c in cities if not c.lifecycle.polls_provider()]
                if lane == "moments":
                    polling_cities.sort(key=moments_family_priority)
                results = _run_enrich_global_queue(
                    pipeline,
                    polling_cities,
                    source_cache=source_cache,
                    max_workers=max_workers,
                    policy=backlog_policy,
                    owned_uids=shard_owned_uids,
                    mid_run_checkpoint=(
                        _lane_checkpoint_push
                        if lane in {"tag", "diarize", "speaker-identity", "judge", "chapter-titles"}
                        and persist_records
                        and not dry_run
                        and storage is not None
                        else None
                    ),
                )
                results.extend(
                    CityResult(c.slug, "skipped", detail="retired lifecycle")
                    for c in retired_cities
                )
            else:
                # all/render: the per-city pool. Light cross-source ordering (H5 PR2) submits
                # cities in policy order so high-priority cities start first (coarse — a started
                # city drains its own within-source-ordered backlog). Identity (no records load)
                # without a policy.
                if backlog_policy.keys:
                    _recs_by_slug: dict[str, dict] = {}
                    _recs_by_source: dict[str, dict] = {}
                    for c in cities:
                        sk = source_key(c)
                        if sk not in _recs_by_source:
                            _recs_by_source[sk] = load_records(state_dir, sk)
                        _recs_by_slug[c.slug] = _recs_by_source[sk]
                    cities = order_cities_by_policy(cities, _recs_by_slug, backlog_policy)

                # Aggregate sources run after dedicated sources so their cross-feed reconciliation
                # sees the canonical records and can omit overlap before persisting/rendering.
                ordered_city_groups = (
                    [c for c in cities if not c.source.get("aggregate")],
                    [c for c in cities if c.source.get("aggregate")],
                )
                result_by_slug: dict[str, CityResult] = {}
                with source_cache or _nullcontext():
                    for city_group in ordered_city_groups:
                        if not city_group:
                            continue
                        with ThreadPoolExecutor(max_workers=max_workers) as pool:
                            futures = [
                                pool.submit(
                                    _process_city,
                                    c,
                                    base_url,
                                    output_dir,
                                    cache,
                                    request_delay,
                                    dry_run,
                                    pipeline,
                                    site_config,
                                    fingerprint,
                                    do_render,
                                    no_refresh,
                                    selection_index=selection_index,
                                )
                                for c in city_group
                            ]
                            for fut in futures:
                                result, entry = fut.result()
                                result_by_slug[result.slug] = result
                                if entry is not None:
                                    cache[result.slug] = entry
                    # Aggregate reconciliation enriches canonical dedicated records in place.
                    # Re-render those canonical feeds from their persisted archives so links
                    # discovered only through the aggregate view are visible in this run.
                    if (
                        do_render
                        and not dry_run
                        and any(c.source.get("aggregate") for c in city_group)
                    ):
                        aggregate_entities = {
                            c.city_entity for c in city_group if c.source.get("aggregate")
                        }
                        canonical_cities = [
                            c
                            for c in cities
                            if c.city_entity in aggregate_entities and not c.source.get("aggregate")
                        ]
                        with ThreadPoolExecutor(max_workers=max_workers) as pool:
                            futures = [
                                pool.submit(
                                    _process_city,
                                    c,
                                    base_url,
                                    output_dir,
                                    cache,
                                    request_delay,
                                    dry_run,
                                    pipeline,
                                    site_config,
                                    fingerprint,
                                    True,
                                    True,
                                    selection_index=selection_index,
                                )
                                for c in canonical_cities
                            ]
                            for fut in futures:
                                result, entry = fut.result()
                                result_by_slug[result.slug] = result
                                if entry is not None:
                                    cache[result.slug] = entry
                results = [result_by_slug[c.slug] for c in cities]
    finally:
        # M9/CR2-CP-37: close the owned ffmpeg process pool even if the block above raises, so a
        # _process_city future's exception can't leak it.
        if owns_ffmpeg and isinstance(ffmpeg, CommandFfmpeg):
            ffmpeg.close()

    # Tally source-fetch failures by provider for run_history.jsonl.  Used by
    # check_provider_error_rates in audit.py to surface provider drift before it turns deploys red.
    provider_errors: dict[str, int] = {}
    for _city, _res in zip(cities, results, strict=False):
        if _res.status == "error":
            provider_errors[_city.provider] = provider_errors.get(_city.provider, 0) + 1

    provider_rate_limit_telemetry = DISTRIBUTED_PROVIDER_LEASES.telemetry()
    if _transport_telemetry is not None:
        for domain, values in _transport_telemetry.telemetry().items():
            provider_rate_limit_telemetry.setdefault(domain, {}).update(values)

    # Render deploys deliberately use the canonical record store. Make the state age and refresh
    # coverage visible in the same build log so --no-refresh cannot be mistaken for "never refresh".
    _print_refresh_health(pipeline.refresh_state, phase=phase, no_refresh=no_refresh)

    # Per-stage activity for the run, to stdout (build logs). Makes "did audio actually
    # materialize?" answerable without the step-summary report: ``ran`` is newly produced this
    # run, ``reused`` already up to date, ``queued`` deferred by budget (remaining backlog), plus
    # error count and a few sample messages so a re-host that triggers but fails downstream is
    # visible rather than hiding behind the feed-level "0 errors" line.
    # flush=True throughout this block (and the finalization steps below it): unlike almost every
    # other print in this module, these previously omitted it. stdout is block-buffered (not
    # line-buffered) when redirected in CI, so unflushed output sits in memory until the buffer
    # fills or the process exits cleanly -- and is silently DISCARDED on a hard kill (a GitHub
    # Actions job timeout SIGKILLs, it doesn't wait for a clean exit). That's exactly what made a
    # real tag-lane run's finalization tail (this block through push_state/reconcile_state below)
    # look like a silent ~7.5-minute hang with no trailing output before the job was cancelled --
    # the work may well have been happening, just never made it to the log.
    # review/58 §12.3: the locator prefilter keeps zero-agenda episodes away from process(), so
    # their count comes from the work census (one per episode, never double-counted).
    fold_locator_work_outcomes(pipeline.stage_totals, ctx.llm_work.snapshot())
    record_producer_caps(ctx)
    for name, t in sorted(pipeline.stage_totals.items()):
        if not (t["ran"] or t["reused"] or t["backlog"] or t["errors"]):
            continue
        if name in {"tags", "chapter_agenda", "chapter_locator", "moments"}:
            record_stage_activity(
                lane=ctx.lane,
                stage=name,
                ran=t["ran"],
                reused=t["reused"],
                backlog=t["backlog"],
                errors=t["errors"],
                seconds=t["seconds"],
                defer_reasons=t.get("defer_reasons") or {},
                quality_counts=t.get("quality_counts") or {},
            )
        # Break ``ran`` into expensive encodes vs near-free storage re-credits when the stage
        # reports it (audio), so the per-episode time estimate's blend is visible at a glance.
        ran = f"{t['ran']} ran"
        if t["encoded"] or t["credited"]:
            ran += f" ({t['encoded']} encoded, {t['credited']} credited)"
        print(
            f"{name}: {ran}, {t['reused']} reused, {t['backlog']} queued, "
            f"{t['errors']} errors ({t['seconds']:.0f}s)",
            flush=True,
        )
        migration_total = (
            t.get("asr_migration_copied", 0)
            + t.get("asr_migration_already_present", 0)
            + t.get("asr_migration_missing", 0)
            + t.get("asr_migration_regenerated", 0)
        )
        if migration_total:
            print(
                "    asr migration: "
                f"{t['asr_migration_copied']} copied, "
                f"{t['asr_migration_already_present']} already-present, "
                f"{t['asr_migration_missing']} missing, "
                f"{t['asr_migration_regenerated']} regenerated",
                flush=True,
            )
        if t.get("error_reasons"):
            reasons = ", ".join(
                f"{reason}={count}"
                for reason, count in sorted(
                    t["error_reasons"].items(), key=lambda item: (-item[1], item[0])
                )
            )
            print(f"    errors: {reasons}", flush=True)
        for msg in t["error_samples"]:
            print(f"    ! {msg}", flush=True)
        if t.get("defer_reasons"):
            reasons = ", ".join(
                f"{reason}={count}"
                for reason, count in sorted(
                    t["defer_reasons"].items(), key=lambda item: (-item[1], item[0])
                )
            )
            print(f"    queued: {reasons}", flush=True)
        for msg in t.get("defer_samples", []):
            print(f"    queued sample: {msg}", flush=True)
        if t.get("quality_counts"):
            # These used to reach `run_summary.json` and nothing else -- no build-log line and no
            # dashboard panel renders them -- so a stage could report a silent-failure signal
            # every run with nobody in a position to notice. Print them where `queued:` already
            # prints, which is where someone looks when a lane behaves oddly.
            outcomes = ", ".join(
                f"{outcome}={count}"
                for outcome, count in sorted(
                    t["quality_counts"].items(), key=lambda item: (-item[1], item[0])
                )
            )
            print(f"    quality: {outcomes}", flush=True)
        if t.get("rate_limited"):
            print(f"    ! throttle: {t['rate_limited']} 403/429 errors (GH#300)", flush=True)
    for domain, values in sorted(provider_rate_limit_telemetry.items()):
        if values.get("lease_acquisitions"):
            print(
                f"provider {domain}: {values['lease_acquisitions']} lease acquisitions, "
                f"{values.get('lease_wait_seconds', 0):.1f}s wait "
                f"(max {values.get('lease_max_wait_seconds', 0):.1f}s), "
                f"{values.get('stale_leases_reaped', 0)} stale reaped, "
                f"{values.get('lease_renewals', 0)} renewals",
                flush=True,
            )
        # Granicus Worker fallback usage (GH#337): direct-403 → authenticated Cloudflare egress.
        # These per-tenant counts are the post-activation evaluation signal — successes ≈ attempts
        # and failures ≈ 0 over the three acceptance runs means the fallback is recovering blocks.
        if values.get("worker_fallback_attempts"):
            print(
                f"provider {domain} granicus worker fallback: "
                f"{values.get('worker_fallback_attempts', 0)} attempts, "
                f"{values.get('worker_fallback_successes', 0)} ok, "
                f"{values.get('worker_fallback_failures', 0)} failed",
                flush=True,
            )

    # Why the run ended (time-bounded phases only). "completed within the window" means all due
    # work finished; otherwise this names the trigger that wrapped it up (wall-clock vs a queued
    # build), so a regressed graceful yield is visible at a glance rather than silent (issue #63).
    if stop is not None:
        print(
            f"run end: {stop.fired_reason or 'completed within the window (no stop triggered)'}",
            flush=True,
        )

    if not dry_run:
        # Preserve the pre-search behavior: a later static-render error must not discard the
        # provider refresh validators already earned this run.  A second save below persists a
        # successful render's search cache.
        save_etag_cache(state_dir, cache)
        if persist_records:
            save_refresh_state(state_dir, pipeline.refresh_state)
        # Render-phase outputs (feeds/pages already written per-city above; here the site-wide
        # index/aliases/meta). The enrich phase skips all of this — it only backfills + persists.
        if do_render:
            all_cities = load_city_configs(config_dir, site_config.get("defaults", {}))
            feed_info = {
                r.slug: {"has_audio": r.has_audio, "has_video": r.has_video} for r in results
            }
            search_enabled = bool(site_config.get("defaults", {}).get("search", True))
            held_slugs = {result.slug for result in results if result.status == "held"}
            _write_aliases(output_dir, base_url, all_cities, feed_info, held_slugs=held_slugs)
            _write_cname(output_dir, site_config)
            _prune_stale_dirs(output_dir, all_cities, held_slugs=held_slugs)
            request_config = site_config.get("city_request_form") or {}
            request_form_enabled = bool(
                request_config.get("formspark_action") and request_config.get("turnstile_site_key")
            )
            request_dir = output_dir / "request-a-city"
            if request_form_enabled:
                request_dir.mkdir(parents=True, exist_ok=True)
                (request_dir / "index.html").write_text(
                    render_city_request_page(site_config, base_url)
                )
            else:
                shutil.rmtree(request_dir, ignore_errors=True)
            search_manifest = {"shards": []}
            search_available = False
            if search_context_output is not None:
                context_path = Path(search_context_output)
                context_path.parent.mkdir(parents=True, exist_ok=True)
                context_path.write_text(json.dumps({"feed_info": feed_info, "base_url": base_url}))
            if skip_search:
                manifest_path = output_dir / "data" / "search" / "manifest.json"
                page_path = output_dir / "search" / "index.html"
                if search_enabled and manifest_path.is_file() and page_path.is_file():
                    search_manifest = json.loads(manifest_path.read_text())
                    search_available = True
            elif search_enabled:
                search_cache = cache.setdefault("_static_search", {})
                search_stop = stop
                if search_stop is None:
                    search_budget_min = float(defaults.get("search_index_budget_minutes", 20))
                    search_deadline = (
                        time.monotonic() + search_budget_min * 60 if search_budget_min > 0 else None
                    )
                    search_stop = StopSignal(
                        deadline=search_deadline,
                        superseded=_newer_run_queued,
                    )
                    if search_deadline is not None:
                        print(f"search: index budget {search_budget_min:g}m")
                built_search_manifest = build_search_index(
                    state_dir,
                    all_cities,
                    output_dir,
                    base_url,
                    storage=storage,
                    cache=search_cache,
                    stop=search_stop,
                )
                if built_search_manifest is None:
                    # The source shards are restartable/cacheable, but a partial manifest would
                    # lie about catalog coverage. Preserve the last complete public index and do
                    # not add an entry point until a full first build completes.
                    print("search: index build deferred; retaining the last complete search output")
                else:
                    search_manifest = built_search_manifest
                    search_dir = output_dir / "search"
                    search_dir.mkdir(parents=True, exist_ok=True)
                    (search_dir / "index.html").write_text(
                        render_search_page(site_config, base_url)
                    )
                    search_available = True
            else:
                # A config opt-out must not leave the previously deployed public search behind.
                shutil.rmtree(output_dir / "search", ignore_errors=True)
                shutil.rmtree(output_dir / "data" / "search", ignore_errors=True)
                (output_dir / "assets" / "minisearch-7.1.2.js").unlink(missing_ok=True)
                (output_dir / "assets" / "LICENSES" / "minisearch-7.1.2.txt").unlink(
                    missing_ok=True
                )
            (output_dir / "index.html").write_text(
                render_index(
                    all_cities, site_config, base_url, feed_info, search_enabled=search_available
                )
            )
            (output_dir / "meta.json").write_text(
                json.dumps(
                    {
                        "cities": len(all_cities),
                        "built": sum(r.status == "built" for r in results),
                        "search_shards": len(search_manifest.get("shards", [])),
                    },
                    indent=2,
                )
                + "\n"
            )
        # Search shard hashes are part of this same render cache.  Save after successful rendering
        # so a failed render cannot record a cache hit for files it did not finish publishing.
        save_etag_cache(state_dir, cache)
        if persist_records:
            save_refresh_state(state_dir, pipeline.refresh_state)
        # Run history calibrates the cost projection from real encode time, so record it only for
        # the phase that does that work (enrich/all) — a near-zero-cost render run would dilute it.
        run_event_path = None
        if time_bounded:
            _elapsed = time.monotonic() - build_start
            _history_window_min = float(defaults.get("run_time_budget_minutes", 0))
            _history_safety = float(defaults.get("budget_safety", 0.8))
            if lane in {"transcribe", "align"}:
                _history_window_min = float(defaults.get("asr_backstop_minutes", 350))
                _history_safety = 1.0
            elif lane in {"tag", "moments", "judge"}:
                budget_key = f"{lane}_run_time_budget_minutes"
                _history_window_min = float(
                    defaults.get(
                        budget_key, JUDGE_RUN_TIME_BUDGET_MINUTES if lane == "judge" else 240
                    )
                )
            elif lane == "slides":
                _history_window_min = float(defaults.get("slides_run_time_budget_minutes", 150))
            elif lane in {"chapter-agenda", "chapter-locator", "chapter", "chapter-titles"}:
                _history_window_min = float(defaults.get("chapter_run_time_budget_minutes", 240))
            _window = _history_window_min * 60 * _history_safety
            print("finalize: recording run history", flush=True)
            if not interrupt_requested():
                pipeline.ctx.llm_work.finish()
            if provider_errors or any(result.status == "error" for result in results):
                for registered in pipeline.ctx.llm_work.lanes.values():
                    pipeline.ctx.llm_work.partial(registered.telemetry_producer)
            run_event_path = _record_run_history(
                state_dir,
                results,
                pipeline.stage_totals,
                peak_load_per_cpu=_hb.peak_load_per_cpu,
                min_mem_avail_mb=(
                    round(_hb.min_mem_avail_bytes / (1024 * 1024), 1)
                    if _hb.min_mem_avail_bytes is not None
                    else None
                ),
                window_used_pct=(round(100.0 * _elapsed / _window, 1) if _window > 0 else None),
                gate_wait_seconds=(
                    round(_native_work_gate.total_wait_seconds, 1)
                    if _native_work_gate is not None
                    else None
                ),
                provider_errors=provider_errors or None,
                rate_limit_telemetry=provider_rate_limit_telemetry or None,
                h16_identity=pipeline.h16_identity.summary(),
                h16_availability=pipeline.h16_availability_summary(),
                scope={
                    "phase": phase,
                    "lane": lane,
                    "shard": f"{shard[0]}/{shard[1]}" if shard is not None else None,
                    "source": source,
                    "city": only_slug,
                    "scoped": scoped,
                },
                interrupted=interrupt_requested(),
                llm_work=pipeline.ctx.llm_work.snapshot(),
            )
            # Reclaim hydrated source/calendar caches before loading finalize manifest records
            # or running foreign-preserving merge pushes on bounded-memory runners.
            pipeline.release_cached_records()
            gc.collect()
            # Persist the derived work manifest (H5) for the status surface + as the H6b lease
            # substrate. Derived fresh from the just-updated records (hybrid model); ordered by
            # the configured policy. statesync picks up state/work.json automatically.
            if not dry_run:
                print("finalize: rebuilding work manifest", flush=True)
                _city_by_source: dict[str, City] = {}
                for c in cities:
                    _city_by_source.setdefault(source_key(c), c)
                _manifest_sources = [
                    (sk, c, load_records(state_dir, sk)) for sk, c in _city_by_source.items()
                ]
                _manifest = build_manifest(
                    _manifest_sources,
                    policy=backlog_policy,
                    transcript_quality_routes=transcript_quality_routes,
                )
                del _manifest_sources
                # H14a: keep in-flight dispatch leases across the rebuild (build_manifest would
                # reset them to ``queued``), and flush the budget ledger as the run's final write.
                if isinstance(compute_backend, DispatchCoordinator):
                    _manifest = overlay_leases(_manifest, compute_backend.live_leases())
                    print("finalize: flushing compute budget ledger", flush=True)
                    compute_backend.flush()
                save_manifest(state_dir, _manifest)
                del _manifest
                gc.collect()
        # Persist the updated record store + cache back to durable storage. The bucket — not
        # actions/cache — is the source of truth for derived artifacts. Render is gated out
        # (persist_records is False): it produced no new records, and pushing its stale view would
        # clobber what the concurrent enrich workflow wrote (review/12 §H6/H11b).
        if persist_records:
            # H6b: a sharded/source-scoped run owns only a subset of sources. It pulled the whole
            # prefix for context but must push back ONLY its own ``sources/<key>/`` records, or it
            # would re-upload its now-stale copy of a sibling shard's record (cross-shard clobber).
            # It also must NOT reconcile — that reaps every remote object without a local
            # counterpart, which from a partial run means a sibling's records. The full unsharded
            # run does the sweep.
            if scoped:
                owned = sorted({source_key(c) for c in cities})
                # Foreign-block-preserving push: a scoped run owns only its lane's artifact block,
                # so it re-reads the freshest remote and preserves the blocks it does NOT own (audio
                # vs transcript) — closing the cross-LANE lost update that the cross-shard scope
                # alone does not (an ASR run finishing after an audio run would otherwise erase
                # freshly hosted audio — review/12 §H6). run_events are append-only per-run files
                # (no shared-field clobber), so a plain scoped push is correct for them.
                push_kwargs = {
                    "protected_blocks": protected_blocks_for_lane(lane),
                    "lane": lane,
                    "owned_uids": shard_owned_uids,
                    "log": lambda msg: print(msg, flush=True),
                }
                if lane == "audio":
                    # Closes the audio-lane vs agenda/chapter-reset TOCTOU: without it, a scoped
                    # audio push always trusts its own (possibly stale) `links` snapshot for the
                    # keys it owns, silently resurrecting a reset tool's just-written tombstone.
                    # See ARCHITECTURE.md's maintenance-lease section and
                    # merge_preserving_foreign's docstring.
                    push_kwargs["agenda_link_baseline"] = pipeline.agenda_link_baseline
                if maintenance_lease is not None:
                    push_kwargs["maintenance_lease"] = maintenance_lease
                # The per-lane leases let extraction and locator work overlap, but their source
                # records live on the non-CAS B2 plane. Serialize the complete re-read/merge/upload
                # critical section so a second lane cannot upload a merge based on an older read.
                pushed = 0
                with _chapter_record_write_lease(
                    storage,
                    lane=lane,
                    maintenance_lease=maintenance_lease,
                ) as record_write_held:
                    if record_write_held:
                        pushed = push_records_merged(storage, state_dir, owned, **push_kwargs)
                    else:
                        _mark_record_write_skipped(state_dir, run_event_path)
                pushed += push_calendar_records_merged(
                    storage,
                    state_dir,
                    owned,
                    log=lambda msg: print(msg, flush=True),
                )
                pushed += push_refresh_state_merged(
                    storage,
                    state_dir,
                    owned_source_keys=owned,
                    log=lambda msg: print(msg, flush=True),
                )
                pushed += push_membership_merged(
                    storage, state_dir, log=lambda msg: print(msg, flush=True)
                )
                pushed += push_state(
                    storage,
                    state_dir,
                    only_paths=[run_event_path] if run_event_path else [],
                    log=lambda msg: print(msg, flush=True),
                )
                pushed += push_asr_runtime_log_merged(
                    storage,
                    state_dir,
                    rel_path=ASR_RUNTIME_LOG_NAME,
                    log=lambda msg: print(msg, flush=True),
                )
                pushed += push_transcript_quality_log_merged(
                    storage,
                    state_dir,
                    max_events=load_quality_config(site_config).raw_log_cap,
                    log=lambda msg: print(msg, flush=True),
                )
                if lane in {"diarize", "speaker-identity"}:
                    speaker_state_paths = [
                        str(speakers_config.get("registry_path", "r7_speaker_registry.json")),
                        str(
                            speakers_config.get(
                                "evaluation_state_path", "r7_speaker_evaluation.json"
                            )
                        ),
                    ]
                    if lane == "diarize":
                        speaker_state_paths.append(
                            str(
                                speakers_config.get(
                                    "turn_evidence_path", "r7_speaker_turn_evidence.json"
                                )
                            )
                        )
                        speaker_state_paths.append(
                            str(
                                speakers_config.get(
                                    "runtime_state_path", "r7_diarization_runtime.json"
                                )
                            )
                        )
                    pushed += push_state(
                        storage,
                        state_dir,
                        only_paths=speaker_state_paths,
                        log=lambda msg: print(msg, flush=True),
                    )
            else:
                if maintenance_lease is not None:
                    maintenance_lease.assert_held()
                pushed = push_membership_merged(
                    storage, state_dir, log=lambda msg: print(msg, flush=True)
                )
                pushed += push_state(
                    storage,
                    state_dir,
                    exclude_prefixes=["membership/"],
                    include_on_demand=reads_turn_evidence,
                    log=lambda msg: print(msg, flush=True),
                )
            if pushed:
                print(f"state: pushed {pushed} file(s) to durable storage", flush=True)
            # Reap remote state objects with no local counterpart (e.g. records orphaned by a
            # source edit that changed source_key) so they don't leak or pin orphaned audio.
            reclaimed = reconcile_state(
                storage, state_dir, full_run=not scoped, log=lambda msg: print(msg, flush=True)
            )
            if reclaimed:
                print(f"state: reclaimed {reclaimed} stale remote file(s)", flush=True)
        if (
            asr_abandoned_event is not None
            and asr_abandoned_event.is_set()
            and os.environ.get("GITHUB_ACTIONS")
        ):
            _abandoned_asr_exit()

    return results


def _closed_llm_lanes(purposes: dict[str, object]) -> set[str]:
    """The enabled lanes whose ingress the dispatch Worker reports closed right now."""
    from citypods.compute.llm import dispatch_v2_ingress_open

    closed: set[str] = set()
    for purpose, enabled in purposes.items():
        if not enabled:
            continue
        is_open, status = dispatch_v2_ingress_open(purpose)
        if not is_open:
            closed.add(purpose)
            reasons = ", ".join((status or {}).get("reasons") or []) or "closed"
            print(
                f"llm ingress: {purpose} closed today ({reasons}); skipping its dispatch",
                flush=True,
            )
    return closed


def build(
    *,
    site_config_path: str | Path = "config/site_config.yml",
    config_dir: str | Path = "config",
    output_dir: str | Path = "docs",
    base_url: str | None = None,
    only_slug: str | None = None,
    dry_run: bool = False,
    ffmpeg: FfmpegRunner | None = None,
    chapters_cap: int | None = None,
    phase: str = "all",
    shard: tuple[int, int] | None = None,
    source: str | None = None,
    lane: str | None = None,
    no_refresh: bool = False,
    shard_plan_path: str | Path | None = None,
    state_snapshot_restored: bool = False,
    skip_search: bool = False,
    search_context_output: str | Path | None = None,
) -> list[CityResult]:
    """Run a build and always close a subprocess-backed compute backend."""
    compute_backend_holder: list[object] = []
    # One CLI process is one run; start its pacing accounting clean so a reused process cannot
    # carry a previous run's budget (and its summary) into this one.
    from citypods.compute.llm import reset_pacing_stats

    reset_pacing_stats()
    maintenance_lease: MaintenanceLease | CompositeMaintenanceLease | None = None
    if lane in {"chapter-agenda", "chapter-locator", "chapter"} and not dry_run:
        raw_lease_key = os.environ.get("CITYPODS_MAINTENANCE_LEASE_KEY")
        if raw_lease_key:
            lease_site_config = load_site_config(site_config_path)
            lease_storage = make_storage(lease_site_config, base_url or "", Path(output_dir))
            if lease_storage is None:
                raise RuntimeError(
                    "chapter lane requires configured storage for the maintenance lease"
                )
            lease_owner = os.environ.get("CITYPODS_MAINTENANCE_LEASE_OWNER") or (
                f"github-actions:{os.environ.get('GITHUB_WORKFLOW', 'local')}"
                f":{os.environ.get('GITHUB_RUN_ID', 'unknown')}"
            )
            target_key: str | tuple[str, ...]
            if "," in raw_lease_key:
                target_key = tuple(k.strip() for k in raw_lease_key.split(",") if k.strip())
            else:
                target_key = raw_lease_key.strip()
            maintenance_lease = acquire_maintenance_lease(
                lease_storage,
                owner=lease_owner,
                key=target_key,
            )
    try:
        return _build_impl(
            site_config_path=site_config_path,
            config_dir=config_dir,
            output_dir=output_dir,
            base_url=base_url,
            only_slug=only_slug,
            dry_run=dry_run,
            ffmpeg=ffmpeg,
            chapters_cap=chapters_cap,
            phase=phase,
            shard=shard,
            source=source,
            lane=lane,
            no_refresh=no_refresh,
            shard_plan_path=shard_plan_path,
            state_snapshot_restored=state_snapshot_restored,
            skip_search=skip_search,
            search_context_output=search_context_output,
            maintenance_lease=maintenance_lease,
            _compute_backend_holder=compute_backend_holder,
        )
    finally:
        if maintenance_lease is not None:
            maintenance_lease.release()
        if compute_backend_holder:
            # Cheap run-level verification of the producer pacing budget (2026-11-28): one line of
            # per-purpose wait time and deferrals, so a producer run's log shows whether it paced
            # and deferred instead of dying silently at 52 minutes. Read from the module registry,
            # not a backend: each lane builds its own backend in a combined enrich run.
            from citypods.compute.llm import pacing_summary

            print(pacing_summary(), flush=True)
        for compute_backend in reversed(compute_backend_holder):
            close_compute = getattr(compute_backend, "close", None)
            if callable(close_compute):
                close_compute()


def _prune_stale_dirs(
    output_dir: Path, cities: list[City], *, held_slugs: set[str] | None = None
) -> None:
    """Remove ``docs/<slug>`` directories left over from a deleted city or a renamed slug.
    ``docs/`` is restored from actions/cache between runs, so without this a removed feed (or
    the old slug after a rename) would keep serving forever. Only directories that look like a
    feed/alias slug and aren't in the current set are removed; reserved names (audio, etc.) and
    files are left alone."""
    import shutil

    live = {c.slug for c in cities} | (held_slugs or set())
    for c in cities:
        live.update(c.aliases)
    for child in output_dir.iterdir():
        if not child.is_dir() or child.name in _RESERVED_DOC_NAMES or child.name in live:
            continue
        # A feed/alias dir is identifiable by its audio_feed.xml or redirect index.html.
        if (child / "audio_feed.xml").exists() or (child / "index.html").exists():
            shutil.rmtree(child)


def _write_aliases(
    output_dir: Path,
    base_url: str,
    cities: list[City],
    feed_info: dict,
    *,
    held_slugs: set[str] | None = None,
) -> None:
    """For every former slug (``aliases``), emit a permanent redirect: an itunes:new-feed-url
    stub feed (so podcast clients migrate the subscription) and an HTML redirect page. Also
    write ``redirects.json`` — a from->to map a CDN (Cloudflare) can turn into real 301s,
    since GitHub Pages can't redirect on its own. Slugs should rarely move; this is the safety
    net so subscribers never have to manually re-subscribe when they do."""
    site = base_url.rstrip("/")
    redirects: list[dict] = []
    held_aliases = {
        alias for city in cities if city.slug in (held_slugs or set()) for alias in city.aliases
    }
    prior_redirects = output_dir / "redirects.json"
    if held_aliases and prior_redirects.exists():
        try:
            prior = json.loads(prior_redirects.read_text())
        except ValueError:
            prior = []
        redirects.extend(
            row
            for row in (prior if isinstance(prior, list) else [])
            if isinstance(row, dict)
            and isinstance(row.get("from"), str)
            and row["from"].startswith("/")
            and row["from"].split("/")[1] in held_aliases
        )
    for city in cities:
        if not city.aliases or city.slug in (held_slugs or set()):
            continue
        info = feed_info.get(city.slug, {})
        new_page = f"{site}/{city.slug}/"
        kinds = ["audio"] + (["video"] if info.get("has_video") else [])
        for alias in city.aliases:
            adir = output_dir / alias
            adir.mkdir(parents=True, exist_ok=True)
            (adir / "index.html").write_text(render_redirect_page(new_page))
            redirects.append({"from": f"/{alias}/", "to": new_page})
            for kind in kinds:
                new_feed = f"{new_page}{kind}_feed.xml"
                (adir / f"{kind}_feed.xml").write_text(
                    render_redirect_feed(city.podcast_title, new_feed, new_page)
                )
                redirects.append({"from": f"/{alias}/{kind}_feed.xml", "to": new_feed})
    (output_dir / "redirects.json").write_text(
        json.dumps(sorted(redirects, key=lambda r: r["from"]), indent=2) + "\n"
    )


def _write_chapter_sidecars(
    city_dir: Path,
    city: City,
    episodes: list[Episode],
    base_url: str,
    *,
    include_generated_chapters: bool = False,
    include_reference_overlays: bool = False,
    embedded_chapters: bool = False,
) -> None:
    """Write each chaptered episode's Podcasting 2.0 chapters JSON to
    ``<slug>/chapters/<uid>.json`` (referenced by ``<podcast:chapters>``), and prune sidecars
    for episodes that no longer have chapters. Hosted from Pages, so chapters surface even for
    direct enclosures we don't re-host."""
    chap_dir = city_dir / "chapters"
    wanted: set[str] = set()
    for ep in episodes:
        if chapters_url(
            city,
            ep,
            base_url,
            include_generated=include_generated_chapters,
            embedded_chapters=embedded_chapters,
        ):
            wanted.add(f"{ep.uid}.json")
            chap_dir.mkdir(parents=True, exist_ok=True)
            (chap_dir / f"{ep.uid}.json").write_text(
                chapters_json(
                    ep,
                    include_generated=include_generated_chapters,
                    include_reference_overlays=include_reference_overlays,
                    embedded_chapters=embedded_chapters,
                )
            )
    if chap_dir.exists():
        for stale in chap_dir.glob("*.json"):
            if stale.name not in wanted:
                stale.unlink()


def _city_archive_hash(
    city: City,
    episodes: list[Episode],
    calendar_records: list[AgendaRecord],
    base_url: str,
    *,
    selection_hash: str | None = None,
    archive_hash: str | None = None,
) -> str:
    """Hash the city archive page's render inputs for incremental publication."""
    payload = [
        city.slug,
        city.podcast_title,
        city.podcast_author,
        city.meetings_url,
        city.city_website,
        [
            [
                ep.uid,
                ep.title,
                ep.published.isoformat(),
                ep.media_availability.effective_state() if ep.media_availability else None,
            ]
            for ep in sorted(episodes, key=lambda e: (e.published, e.uid or ""), reverse=True)
        ],
        [
            [
                record.uid,
                record.title,
                record.body,
                record.published.isoformat(),
                sorted((record.links or {}).items()),
                record.video_guid,
            ]
            for record in sorted(
                calendar_records,
                key=lambda record: (record.published, record.uid or ""),
                reverse=True,
            )
        ],
        base_url.rstrip("/"),
    ]
    if selection_hash is not None:
        payload.append([selection_hash, [ep.uid for ep in episodes]])
    if archive_hash is not None:
        payload.append(archive_hash)
    blob = json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def _write_meeting_pages(
    city_dir: Path,
    city: City,
    episodes: list[Episode],
    base_url: str,
    site_config: dict,
    page_cache: dict,
    *,
    include_generated_chapters: bool = False,
    include_reference_overlays: bool = False,
) -> dict:
    """Render retained meeting pages whose per-episode hashes or outputs changed."""
    pages_cache = dict(page_cache or {})
    wanted: set[str] = set()
    current_uids = {ep.uid for ep in episodes if ep.uid}
    for uid in list(pages_cache):
        if uid not in current_uids:
            pages_cache.pop(uid, None)
    for ep in episodes:
        if not ep.uid:
            continue
        wanted.add(ep.uid)
        # The page also carries city-level labels, provider deep-link behavior, and a configured
        # bug-report destination; include that small context so an operator edit re-renders it.
        page_context = [
            city.provider,
            city.podcast_title,
            city.podcast_author,
            city.meetings_url,
            city.city_website,
            base_url.rstrip("/"),
            site_config.get("github_repo"),
            include_generated_chapters,
            *(
                [ep.reference_chapter_overlays, current_state(ep).get("titles") or {}]
                if include_reference_overlays
                else []
            ),
        ]
        page_hash = hashlib.sha256(
            json.dumps(
                [
                    meeting_page_hash(
                        ep, include_resource_links=resource_links_enabled(site_config)
                    ),
                    page_context,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if pages_cache.get(ep.uid) == page_hash and (city_dir / ep.uid / "index.html").exists():
            continue
        page_dir = city_dir / ep.uid
        page_dir.mkdir(parents=True, exist_ok=True)
        (page_dir / "index.html").write_text(
            render_meeting_page(
                city,
                ep,
                base_url,
                site_config=site_config,
                include_generated_chapters=include_generated_chapters,
                include_reference_overlays=include_reference_overlays,
            )
        )
        pages_cache[ep.uid] = page_hash
    for child in city_dir.iterdir():
        if not child.is_dir():
            continue
        if child.name in {"chapters", "archive", "speakers"}:
            continue
        if child.name not in wanted and (child / "index.html").exists():
            import shutil

            shutil.rmtree(child)
    return pages_cache


RUN_HISTORY_NAME = "run_history.jsonl"
RUN_SUMMARY_NAME = "run_summary.json"
RUN_EVENTS_DIR_NAME = "run_events"
ASR_RUNTIME_LOG_NAME = "asr_runtime_log.json"
_RUN_HISTORY_KEEP = 1000  # cap the rolling log so the synced state stays small


def _refresh_health_summary(refresh_state: dict[str, dict], *, now: datetime | None = None) -> dict:
    """Summarize canonical-state freshness for build logs without contacting providers.

    ``last_success`` is the age of the source's canonical record observation, not the age of the
    current workflow. The newest success is the canonical-state age; the oldest success is the
    source-refresh age that bounds how stale part of the catalog may be.
    """
    now = now or datetime.now(UTC)
    successes: list[datetime] = []
    errors = 0
    due = 0
    for metadata in refresh_state.values():
        if metadata.get("last_error"):
            errors += 1
        raw_next_poll = metadata.get("next_poll_at")
        if raw_next_poll:
            try:
                next_poll = datetime.fromisoformat(str(raw_next_poll))
                if next_poll.tzinfo is None:
                    next_poll = next_poll.replace(tzinfo=UTC)
                if next_poll <= now:
                    due += 1
            except (TypeError, ValueError):
                pass
        raw = metadata.get("last_success")
        if not raw:
            continue
        try:
            timestamp = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            continue
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        successes.append(timestamp.astimezone(UTC))

    ages = [max(0.0, (now - timestamp).total_seconds()) for timestamp in successes]
    return {
        "sources": len(refresh_state),
        "sources_with_success": len(successes),
        "sources_with_errors": errors,
        "sources_due": due,
        "canonical_state_age_seconds": round(min(ages), 1) if ages else None,
        "oldest_source_refresh_age_seconds": round(max(ages), 1) if ages else None,
    }


def _print_refresh_health(refresh_state: dict[str, dict], *, phase: str, no_refresh: bool) -> None:
    health = _refresh_health_summary(refresh_state)

    def _age(value: float | None) -> str:
        return "unknown" if value is None else f"{value / 3600:.1f}h"

    print(
        "canonical state: "
        f"phase={phase} mode={'no-refresh' if no_refresh else 'refresh'} "
        f"sources={health['sources']} successful={health['sources_with_success']} "
        f"canonical_age={_age(health['canonical_state_age_seconds'])} "
        f"oldest_source_refresh_age={_age(health['oldest_source_refresh_age_seconds'])} "
        f"due={health['sources_due']} errors={health['sources_with_errors']}",
        flush=True,
    )


def _record_run_history(
    state_dir: Path,
    results: list,
    stage_totals: dict,
    *,
    peak_load_per_cpu: float | None = None,
    min_mem_avail_mb: float | None = None,
    window_used_pct: float | None = None,
    gate_wait_seconds: float | None = None,
    provider_errors: dict[str, int] | None = None,
    rate_limit_telemetry: dict[str, dict[str, int | float]] | None = None,
    h16_identity: dict | None = None,
    h16_availability: dict | None = None,
    scope: dict | None = None,
    interrupted: bool = False,
    llm_work: dict | None = None,
) -> str | None:
    """Append one line to ``run_history.jsonl`` (rolling, capped) and write ``run_summary.json``
    (latest only). This is the data spine for the resource projection: it lets the model use a
    *measured* seconds/episode and per-stage backlog instead of defaults. Lives in the durable
    state (synced to the bucket), so trends survive cache eviction."""
    from datetime import UTC, datetime

    import citypods.records as _records  # avoid import cycle at module load

    scope = dict(scope or {})
    github_run_id = os.environ.get("GITHUB_RUN_ID")
    github_repository = os.environ.get("GITHUB_REPOSITORY")
    github_run_url = (
        f"https://github.com/{github_repository}/actions/runs/{github_run_id}"
        if github_run_id and github_repository
        else None
    )
    logical_run_id = (
        f"github:{github_run_id}:{scope.get('phase') or 'phase'}:{scope.get('lane') or 'lane'}"
        if github_run_id and scope.get("scoped")
        else None
    )

    stages = {
        name: {
            "ran": t["ran"],
            "encoded": t["encoded"],
            "credited": t["credited"],
            "aligned": t["aligned"],
            "transcribed": t["transcribed"],
            "reused": t["reused"],
            "backlog": t["backlog"],
            "seconds": round(t["seconds"], 1),
            "bytes": t["bytes"],
            "errors": t["errors"],
            "rate_limited": t.get("rate_limited", 0),
            "asr_migration": {
                "copied": t.get("asr_migration_copied", 0),
                "already_present": t.get("asr_migration_already_present", 0),
                "missing": t.get("asr_migration_missing", 0),
                "regenerated": t.get("asr_migration_regenerated", 0),
            },
            "defer_reasons": dict(sorted((t.get("defer_reasons") or {}).items())),
            "defer_samples": list(t.get("defer_samples") or [])[:5],
            "quality_counts": dict(sorted((t.get("quality_counts") or {}).items())),
        }
        for name, t in stage_totals.items()
    }
    audio = stages.get("audio", {})
    # Provider media can first be touched by TimelineStage planners (notably SilencePlanner's
    # SourceCache prefetch). The legacy key name says "audio", but its value must reconcile every
    # direct media throttle/deferral in the audio work-class chain, not only AudioStage.
    media_rate_limited = sum(stage.get("rate_limited", 0) for stage in stages.values())
    summary = {
        "ts": datetime.now(UTC).isoformat(),
        "schema_version": _records.SCHEMA_VERSION,
        "phase": scope.get("phase"),
        "lane": scope.get("lane"),
        "shard": scope.get("shard"),
        "source": scope.get("source"),
        "city": scope.get("city"),
        "scoped": bool(scope.get("scoped", False)),
        # GH#377: was this run cut short by a termination signal (SIGTERM/cancel)? Lets the
        # projection/audit tell a deliberately-completed run from one that was killed mid-queue
        # rather than inferring it from a missing trailing entry.
        "interrupted": bool(interrupted),
        "outcome": "interrupted" if interrupted else "completed",
        "cities": len(results),
        "built": sum(r.status == "built" for r in results),
        "skipped": sum(r.status == "skipped" for r in results),
        "errors": sum(r.status == "error" for r in results),
        # convenience keys the projection's measured_inputs() reads to calibrate sec/ep. Note
        # ``materialized`` still counts all hosts (encoded + credited); ``materialize_encoded`` is
        # the expensive-only count, exposed so sec/ep can later be based on encodes alone.
        "materialized": audio.get("ran", 0),
        "materialize_encoded": audio.get("encoded", 0),
        "materialize_seconds": audio.get("seconds", 0.0),
        "stages": stages,
        "llm_work": llm_work or {"schema_version": 1, "purposes": {}},
        "github_run_id": github_run_id,
        "github_run_url": github_run_url,
        "logical_run_id": logical_run_id,
        "peak_load_per_cpu": round(peak_load_per_cpu, 3) if peak_load_per_cpu is not None else None,
        "min_mem_avail_mb": min_mem_avail_mb,
        "window_used_pct": window_used_pct,
        "gate_wait_seconds": gate_wait_seconds,
        "provider_errors": provider_errors or {},
        # Per-provider throttle telemetry (GH#300). The legacy convenience key name says 403, but
        # the counter covers HTTP 403/429 media attempts that fell through to per-episode backoff.
        "audio_rate_limited_403s": media_rate_limited,
        "provider_rate_limit_telemetry": rate_limit_telemetry or {},
        "h16_identity": h16_identity or {},
        "h16_availability": h16_availability or {},
    }
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / RUN_SUMMARY_NAME).write_text(json.dumps(summary, indent=2) + "\n")

    path = state_dir / RUN_HISTORY_NAME
    lines = path.read_text().splitlines() if path.exists() else []
    lines.append(json.dumps(summary))
    path.write_text("\n".join(lines[-_RUN_HISTORY_KEEP:]) + "\n")

    if summary["scoped"]:
        event_dir = state_dir / RUN_EVENTS_DIR_NAME
        event_dir.mkdir(parents=True, exist_ok=True)
        ts_token = (
            summary["ts"].replace("-", "").replace(":", "").replace(".", "").replace("+", "p")
        )
        scope_parts = [
            str(summary.get("phase") or "phase"),
            str(summary.get("lane") or "lane"),
            str(summary.get("shard") or summary.get("source") or "scope"),
        ]
        scope_token = "-".join(
            "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in part)
            for part in scope_parts
        )
        run_token = "".join(
            ch if ch.isalnum() or ch in "._-" else "_" for ch in str(github_run_id or "local")
        )
        event_path = event_dir / f"{ts_token}-{run_token}-{scope_token}.json"
        event_path.write_text(json.dumps(summary, indent=2) + "\n")
        return event_path.relative_to(state_dir).as_posix()
    return None


# Process-wide interrupt latch (GH#377). Set by the SIGTERM handler installed at the CLI entry
# point (``install_signal_handlers``); read by ``StopSignal`` so in-flight workers start deferring
# immediately instead of waiting for the next wall-clock poll, and by ``_build_impl`` to mark the
# run cut-short in ``run_history.jsonl``. Module-level (not per-``StopSignal``) so the async signal
# handler has a stable target regardless of which ``StopSignal`` instance — if any — is live.
_INTERRUPT = threading.Event()


def request_stop() -> None:
    """Latch the process-wide interrupt (idempotent). Safe to call from a signal handler."""
    _INTERRUPT.set()


def interrupt_requested() -> bool:
    """True once a termination signal has flipped the interrupt latch this process."""
    return _INTERRUPT.is_set()


def _signal_stop_handler(signum, _frame) -> None:
    """SIGTERM handler: latch the interrupt and log once. Deliberately minimal — the graceful path
    (in-flight workers deferring, then per-source persist + run-history) runs on the normal threads
    once they observe the flipped ``stop`` predicate, not from inside this async handler."""
    request_stop()
    try:
        print(
            f"stop: signal {signum} received — finishing in-flight work, then persisting",
            flush=True,
        )
    except Exception:  # noqa: BLE001 - a handler must never raise back into arbitrary code
        pass


def install_signal_handlers() -> None:
    """Register SIGTERM → graceful stop. Call once from the CLI entry point; never from library
    code that tests import, so the test process's signal disposition is left untouched. Fails open
    (e.g. when not on the main thread, where ``signal.signal`` raises)."""
    import signal

    try:
        signal.signal(signal.SIGTERM, _signal_stop_handler)
    except (ValueError, OSError):
        pass


class StopSignal:
    """Shared, thread-safe predicate telling expensive stages when to stop starting new work.

    Triggers, all meaning "wrap up this run and deploy":
      * **wall-clock** — ``deadline`` (a ``time.monotonic()`` value) has passed; the run has used
        its time window.
      * **superseded** — a newer Build & Deploy run is queued behind this one. We yield gracefully
        so it can take over, rather than relying on a hard ``cancel-in-progress`` that could abort
        the in-flight Pages deploy.
      * **exhausted** — dedicated producer lane quotas have been achieved; stop starting new work.

    Callable so stages just do ``if ctx.stop and ctx.stop(): ...``. The (network) superseded check
    is polled at most every ``poll_interval`` seconds and latches once true, so calling it per
    episode across parallel sources stays cheap."""

    def __init__(
        self,
        *,
        deadline: float | None = None,
        superseded: Callable[[], str | None] | None = None,
        poll_interval: float = 60.0,
        exhausted: Callable[[], bool] | None = None,
        exhausted_reason: str = "producer quota exhausted",
    ):
        self._deadline = deadline
        self._superseded = superseded
        self._poll_interval = poll_interval
        self._exhausted = exhausted
        self._exhausted_reason = exhausted_reason
        self._last_poll = 0.0
        self._latched = False
        self._latched_event: str | None = None
        self._lock = threading.Lock()
        # Which trigger first fired (None until then). Drives the once-only announce below and the
        # end-of-run summary in build(), so a log reader can tell "ran the full window" from
        # "yielded to a queued build" — the visibility this feature lacked (issue #63).
        self.fired_reason: str | None = None

    def __call__(self) -> bool:
        if _INTERRUPT.is_set():
            self._announce("termination signal received")
            return True
        if self._deadline is not None and time.monotonic() >= self._deadline:
            self._announce("wall-clock window spent")
            return True
        if self._exhausted is not None and self._exhausted():
            self._announce(self._exhausted_reason)
            return True
        if self._superseded is None:
            return False
        with self._lock:
            if not self._latched:
                now = time.monotonic()
                if now - self._last_poll >= self._poll_interval:
                    self._last_poll = now
                    try:
                        superseded = self._superseded()
                        self._latched = bool(superseded)
                        self._latched_event = str(superseded) if superseded else None
                    except Exception:
                        self._latched = False  # never let a flaky API check stop a run
            latched = self._latched
        if latched:
            self._announce("newer build queued behind this run")
        return latched

    def _announce(self, reason: str) -> None:
        """Record + print the stop trigger exactly once (first thread to fire wins)."""
        with self._lock:
            if self.fired_reason is not None:
                return
            self.fired_reason = reason
        print(f"stop: {reason} — finishing in-flight work, then deploying", flush=True)

    def should_exit_immediately(self) -> bool:
        """True only for code/human-triggered supersession, not cron or wall-clock stops."""
        return self.fired_reason == "newer build queued behind this run" and (
            self._latched_event in _FAST_EXIT_RUN_EVENTS
        )


def _fast_yield_exit() -> None:
    """End post-deploy enrich promptly after a push/manual supersession.

    The ASR inference thread is daemonized, but native CTranslate2/BLAS work and executor
    shutdown can still keep the process alive long enough to hold the workflow concurrency lock.
    For a code-change build waiting behind us, the correct product behavior is to discard this
    partial enrich attempt and let the newer run render/deploy immediately.
    """
    import os as _os

    print("fast-yield: exiting enrich immediately for queued code-change build", flush=True)
    _os._exit(0)


def _abandoned_asr_exit() -> None:
    """Exit cleanly after state persistence when abandoned native ASR is still running."""
    import os as _os

    print(
        "asr-yield: exiting after state push to avoid native ASR teardown while inference "
        "continues in background",
        flush=True,
    )
    _os._exit(0)


def _newer_run_queued(ignored_events: frozenset[str] = frozenset()) -> str | None:
    """Event name if a newer run is queued behind this run (GitHub Actions).

    Reads the standard ``GITHUB_*`` env + ``GITHUB_TOKEN``; a run waiting on the ``pages``
    concurrency group shows up with status ``queued``/``waiting``/``pending``. Any newer run should
    make expensive work stop starting new items so GitHub does not externally terminate a long ASR
    job while the next run waits. Only push/manual runs trigger the immediate fast-exit path; cron
    runs use normal graceful stop/persist behavior. Runs whose event name is in ``ignored_events``
    are skipped. Returns None outside CI or on any error (fail-open — never block a run on this)."""
    import os
    import urllib.request

    repo = os.environ.get("GITHUB_REPOSITORY")
    token = os.environ.get("GITHUB_TOKEN")
    run_id = os.environ.get("GITHUB_RUN_ID")
    run_number = os.environ.get("GITHUB_RUN_NUMBER")
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")  # .../.github/workflows/deploy.yml@ref
    if not (repo and token and run_id and run_number):
        return None
    # GITHUB_WORKFLOW_REF is ``owner/repo/.github/workflows/deploy.yml@refs/heads/main``. The
    # ``@ref`` suffix contains slashes, so the filename is the basename *after dropping the ref* —
    # split on ``@`` BEFORE ``/`` (the reverse silently yields the branch name, "main", which the
    # API rejects with a 404 → graceful yield never fires; this was issue #63's actual cause).
    workflow_file = workflow_ref.split("@")[0].split("/")[-1] or "deploy.yml"
    # Don't filter by ``status=queued`` in the query: a run held by the ``pages`` concurrency group
    # surfaces as queued/pending/waiting depending on timing, so fetch the recent runs and treat
    # any newer, not-yet-completed run as "a build is waiting behind me".
    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/runs?per_page=30"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
        # Fail open (never block a run on a flaky API check) — but say so ONCE. Silent fail-open is
        # exactly what hid the 404 above through three "fix the yield" attempts; a single visible
        # line turns the next regression into a grep instead of a multi-hour mystery.
        if not getattr(_newer_run_queued, "_warned", False):
            _newer_run_queued._warned = True  # type: ignore[attr-defined]
            print(
                f"warning: graceful-yield check failed ({exc!r}); "
                "run bounded by the wall-clock window only",
                flush=True,
            )
        return None
    me = int(run_number)
    for run in data.get("workflow_runs", []):
        event = str(run.get("event") or "")
        if (
            str(run.get("id")) != run_id
            and run.get("status") != "completed"
            and int(run.get("run_number", 0)) > me
            and event not in ignored_events
        ):
            print(
                f"yield: {event} run #{run.get('run_number')} is queued behind this run (#{me}) — "
                "will wrap up and deploy",
                flush=True,
            )
            return event
    return None


def _schedule_fallback_newer_run_queued() -> str | None:
    """Ignore a queued GitHub schedule fallback as a superseding run.

    For Worker-triggered producer workflows, the schedule is the fallback for the Worker's
    repository_dispatch. A queued fallback must wait behind the dispatched run and skip itself via
    ``producer_schedule_guard.sh``; treating it as superseding makes the dispatched run yield
    early, after which the guard sees that yielded run as a recent success and skips the fallback
    too. A newer push or manual run still supersedes.
    """
    return _newer_run_queued(ignored_events=frozenset({"schedule"}))


def _superseded_for_lane(lane: str | None) -> Callable[[], str | None]:
    """Pick the graceful-yield predicate for ``lane``.

    Worker-triggered lanes with a guarded schedule fallback ignore queued schedule runs; every
    other lane keeps the standard behavior (a newer scheduled run supersedes it).
    """
    if lane in _SCHEDULE_FALLBACK_LANES:
        return _schedule_fallback_newer_run_queued
    return _newer_run_queued


def _resolve_base_url(base_url: str | None, site_config: dict) -> str:
    import os
    from urllib.parse import urlsplit

    url = base_url or os.environ.get("PAGES_BASE_URL")
    if not url:
        domain = site_config.get("custom_domain")
        return f"https://{domain}" if domain else "http://localhost:8000"

    parsed = urlsplit(url)
    domain = site_config.get("custom_domain")
    if parsed.scheme == "http" and domain and parsed.hostname in {domain, f"www.{domain}"}:
        return f"https://{parsed.netloc}{parsed.path}"
    return url


def _write_cname(output_dir: Path, site_config: dict) -> None:
    domain = site_config.get("custom_domain")
    cname = output_dir / "CNAME"
    if domain:
        cname.write_text(domain + "\n")
    elif cname.exists():
        cname.unlink()
