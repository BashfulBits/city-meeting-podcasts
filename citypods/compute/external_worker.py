"""Pull-based external ASR worker core (H14b/H14c).

Modal and Beam workers are *pullers*: read the policy-ordered ``work.json`` discovery index,
claim one ``work-leases/<source>/<uid>.json`` item with R2 CAS, run inference, write the
content-addressed artifact, and commit only the owned UID's transcript block. Provider-specific
files own scheduling/image/secrets; artifact semantics stay here.

Override contract
-----------------
The shared worker configuration is intentionally overridable via environment variables. The
precedence is:

1. Values present in the worker process environment.
2. Values loaded from ``config/site_config.yml`` via ``backend_policy(...)``.
3. Hard-coded fallback defaults in this module.

Production deploys should normally rely on YAML. One-off canaries/manual runs may override knobs
by prefixing the deploy/run command with env vars; the provider-specific wrappers document their
wrapper-level env vars separately.

The canonical worker env vars parsed here are:

- Dispatch/ownership: ``CITYPODS_WORKER_OWNER``, ``CITYPODS_WORKER_MAX_CLAIMS``,
  ``CITYPODS_WORKER_MAX_SCAN``, ``CITYPODS_WORKER_LEASE_TTL_SECONDS``,
  ``CITYPODS_WORKER_WORK_CLASS``, ``CITYPODS_WORKER_PREFERRED_DAYS``.
- Runtime estimation/admission: ``CITYPODS_WORKER_ESTIMATED_RUNTIME_SECONDS_PER_AUDIO_SECOND``,
  ``CITYPODS_WORKER_MIN_RUNTIME_SECONDS``, ``CITYPODS_WORKER_FIXED_RUNTIME_SECONDS_PER_RUN``,
  ``CITYPODS_WORKER_FIXED_RUNTIME_SECONDS_PER_CLAIM``,
  ``CITYPODS_WORKER_PREFER_MIN_DURATION_HOURS``, ``CITYPODS_WORKER_FRESH_WITHIN_DAYS``.
- Execution details/telemetry identity: ``CITYPODS_WORKER_ASR_DEVICE``,
  ``CITYPODS_WORKER_CPU_THREADS``, ``CITYPODS_PROVIDER_RUN_ID``, ``CITYPODS_BEAM_TASK_ID``,
  ``CITYPODS_MODAL_FUNCTION_CALL_ID``, ``CITYPODS_MODAL_INPUT_ID``, ``CITYPODS_WORKER_GPU_TYPE``,
  ``CITYPODS_ASR_BATCH_SIZE``, ``ASR_MODEL_PATH``.
- Back-compat aliases still honored while H14d naming settles:
  ``CITYPODS_WORKER_BUDGET_UNITS_PER_AUDIO_SECOND``,
  ``CITYPODS_WORKER_GPU_SECONDS_PER_AUDIO_SECOND``, ``CITYPODS_WORKER_MIN_BUDGET_UNITS``,
  ``CITYPODS_WORKER_MIN_GPU_SECONDS``, ``CITYPODS_WORKER_FIXED_BUDGET_UNITS_PER_RUN``,
  ``CITYPODS_WORKER_FIXED_BUDGET_UNITS_PER_CLAIM``.
"""

from __future__ import annotations

import ctypes
import gc
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from citypods.asr import AlignmentQualityError, transcribe
from citypods.availability import SILENT as AVAILABILITY_SILENT
from citypods.availability import source_fingerprint as availability_source_fingerprint
from citypods.compute.base import InferenceJob
from citypods.compute.budget import (
    load_budget_cas,
    observe_runtime_estimate,
    policy_cycle_key,
    reserve_if_available,
    settle_reservation,
)
from citypods.compute.local_process import (
    InferenceProcessTerminated,
    LocalInferenceWorkerError,
    ProcessLocalBackend,
)
from citypods.compute.policy import backend_policy
from citypods.compute.worker_telemetry import (
    ResourceTracker,
    append_worker_telemetry,
    load_worker_telemetry,
)
from citypods.config import load_city_configs, load_site_config
from citypods.diarize import has_valid_timed_words, is_valid_empty_word_sidecar
from citypods.durations import episode_duration_hours
from citypods.http import make_session
from citypods.models import City, Episode
from citypods.ops import work_leases
from citypods.ops.workqueue import (
    BUCKET_FEED_VISIBLE,
    BUCKET_RECENT_ARCHIVE,
    WorkItem,
    rebuild_manifest_from_state,
)
from citypods.records import (
    episode_to_record,
    load_records,
    protected_blocks_for_lane,
    record_to_episode,
    save_records,
    source_key,
    transcript_invalid_words_backoff_until,
    transcript_timeout_backoff_until,
)
from citypods.security import redact_subprocess_text, validate_source_url
from citypods.stages import (
    ASR_PIPELINE_VERSION,
    DIARIZE_PIPELINE_VERSION,
    PROVIDER_ALIGN_PIPELINE_VERSION,
    PROVIDER_NATIVE_PIPELINE_VERSION,
    TRANSCRIPT_MIME,
    _adopt_asr_keys,
    _alignment_input_hash,
    _asr_object_key,
    _asr_recipe_hash,
    _asr_words_object_key,
    _detect_format,
    _download_audio_file,
    _has_word_timing_vtt,
    _provider_align_object_key,
    _provider_align_spec_hash,
    _provider_align_words_object_key,
    _provider_alignment_inputs,
    _provider_native_words_object_key,
    _provider_transcript_artifact,
    _provider_transcript_object_key,
    _provider_transcript_promote_candidate,
    _provider_transcript_set_known_good,
    _provider_transcript_spec_hash,
    _provider_vtt_words_json,
    _record_asr_timeout,
    _reset_asr_timeout_backoff,
    asr_vocabulary,
    source_roster_rows,
)
from citypods.state import resolve_state_dir
from citypods.statesync import (
    TransientStateSyncError,
    pull_state,
    push_records_merged,
    unsaved_record_sources,
)
from citypods.storage import CASConflict, StorageReadUnavailable, make_storage
from citypods.timeline import timeline_digest

SUPPORTED_WORK_CLASSES = frozenset(
    {
        "transcript-asr",
        "transcript-asr-comparison",
        "transcript-align",
        "provider-transcript-align",
    }
)
RESERVED_WORK_CLASSES = frozenset({"transcript-diarize"})

# Additional lease probes beyond max_claims when max_scan is unset, including denied claims
# and already-done (adopted) items. Productive work and idle scans share this bounded allowance.
_DEFAULT_ADOPT_HEADROOM = 50
# Internal workers are deadline-bounded, not claim-count-bounded. Keep their lease-probe budget
# independent of the unlimited transcription count so an idle run cannot scan the entire backlog.
_DEFAULT_INTERNAL_MAX_SCAN = 256
# Internal workers spend the claim budget on *acquired* claims only. A cheap lease refusal --
# terminal ``done``/``failed`` at the current recipe, or a still-held lease -- is telemetry, not
# work, and retiring the budget on one means a window dense with terminal leases leaves the run
# unable to claim anything at all: on 2026-12-03 all three transcribe workers logged
# `scan budget exhausted: attempted=256 candidates=8813 claimed=0 skipped=256` and exited after ~4
# minutes of a 290-minute admission window. Refusals keep a bounded allowance instead of becoming
# free, because review/r2-class-b-usage-audit-2026-10-18.md's R2B-01 finding is that unbounded
# refusal probing (one Class-B GET each) is a real cost. The factor is relative to the claim budget
# so a smaller configured ``max_scan`` scales the read envelope down with it.
_INTERNAL_SKIP_ALLOWANCE_FACTOR = 4

# GH#1019: successful transcript commits are coalesced into a bounded batch instead of one
# push_records_merged() fetch+merge+put of the whole source episodes.json per episode. A batch
# flushes on whichever bound is hit first, so one slow item can't stall visibility indefinitely.
# The age bound is a backstop against a sparse/slow source leaving a partial batch open, not the
# thing meant to drive typical batching — every backend's own ``min_runtime_seconds`` floor
# (config/site_config.yml: 180-240s) already exceeds a short age bound, so an age bound picked
# without checking that floor (an earlier value here was 120s) fires after the *second* item every
# time, capping real-world batches at ~2 regardless of _TRANSCRIPT_BATCH_MAX_ITEMS. Set well above
# that floor so a source with a real backlog can actually reach the item-count bound; a lone item on
# a quiet source still lands via this backstop or the unconditional end-of-run flush. Both bounds
# stay small relative to lease_ttl_seconds (hours), so the lease held for an item added to the batch
# has ample headroom to survive the wait for the next flush without an extra renew.
_TRANSCRIPT_BATCH_MAX_ITEMS = 5
_TRANSCRIPT_BATCH_MAX_SECONDS = 1800.0
# Large record fields never read when inspecting candidates for admission/duration/backoff.
_SELECTION_UNUSED_FIELDS = frozenset(
    {
        "judging",
        "generated_agenda_candidates",
        "llm_tag_candidates",
        "tags_llm_call_attempts",
        "tags",
        "generated_chapters",
    }
)


def _lease_pipeline_version(work_class: str) -> str:
    """Version terminal leases by the artifact recipe that their work class produces.

    A provider-align bump deliberately requeues existing provider text while leaving full-ASR
    artifacts valid. Its terminal lease must therefore carry the provider-align recipe, not the
    unrelated full-ASR pipeline version, so ``work_leases.claim`` can reopen only stale provider
    leases on the next scheduled worker run.
    """
    if work_class == "provider-transcript-align":
        return f"provider-align:{PROVIDER_ALIGN_PIPELINE_VERSION}"
    if work_class == "transcript-diarize":
        return f"diarize:{DIARIZE_PIPELINE_VERSION}"
    return ASR_PIPELINE_VERSION


@dataclass(frozen=True)
class ExternalWorkerConfig:
    backend: str
    owner: str
    # ``max_claims`` caps NEW transcriptions performed in one run. Already-transcribed items that
    # this run merely *adopts* (artifacts already in storage — a stale manifest, or a prior owner
    # that uploaded then crashed before recording) do NOT consume a slot; the loop scans past them.
    max_claims: int = 1
    # Hard bound on attempted claims, including denied reads of held or terminal leases.
    # None -> max_claims + adopt-headroom externally; a fixed 256 probes for internal workers.
    max_scan: int | None = None
    lease_ttl_seconds: float = 6 * 3600
    work_class: str = "transcript-asr"
    min_claims_per_run: int = 1
    preferred_days: str = "all"
    estimated_runtime_seconds_per_audio_second: float = 0.25
    min_runtime_seconds: float = 60.0
    fixed_runtime_seconds_per_run: float = 0.0
    fixed_runtime_seconds_per_claim: float = 0.0
    prefer_min_duration_hours: float = 0.0
    fresh_within_days: float = 7.0
    device: str = "cuda"
    cpu_threads: int = 4
    provider_run_id: str | None = None
    provider_input_id: str | None = None

    def __post_init__(self) -> None:
        if self.max_scan is not None and (
            isinstance(self.max_scan, bool)
            or not isinstance(self.max_scan, int)
            or self.max_scan < 0
        ):
            raise ValueError(
                "max_scan/CITYPODS_WORKER_MAX_SCAN must be a non-negative integer "
                "(0 disables lease probes)"
            )

    # faster-whisper batch size for fresh ASR; 0 decodes sequentially.
    batch_size: int = 0


@dataclass(frozen=True)
class InternalJobTiming:
    start_deadline: float | None
    backstop_deadline: float | None
    timeout_base_seconds: float
    timeout_per_audio_hour_seconds: float
    timeout_safety_margin: float
    timeout_budget_reserve_seconds: float
    # The next scheduled handoff is an admission boundary, not a cancellation boundary.  Once a
    # claim starts, the hard backstop remains the only normal time-based termination trigger.
    handoff_deadline: float | None = None
    handoff_reserve_seconds: float = 0.0

    def remaining_backstop_seconds(self) -> float | None:
        if self.backstop_deadline is None:
            return None
        return self.backstop_deadline - time.monotonic() - self.timeout_budget_reserve_seconds

    def estimated_fits_backstop(
        self, estimated_runtime_seconds: float
    ) -> tuple[bool, float | None]:
        remaining = self.remaining_admission_seconds()
        if remaining is None:
            return True, None
        return remaining > 0 and estimated_runtime_seconds <= remaining, remaining

    def remaining_admission_seconds(self) -> float | None:
        """Return the earliest remaining safe admission window.

        A scheduled successor gets first claim on the queue at ``handoff_deadline``; the hard
        backstop is still retained as a second safety boundary.  Existing callers that do not
        provide a handoff deadline keep the prior backstop-only behavior.
        """
        boundaries = []
        if self.backstop_deadline is not None:
            boundaries.append(self.backstop_deadline - time.monotonic())
        if self.handoff_deadline is not None:
            boundaries.append(
                self.handoff_deadline - time.monotonic() - self.handoff_reserve_seconds
            )
        if not boundaries:
            return None
        return min(boundaries) - self.timeout_budget_reserve_seconds

    def per_item_timeout_seconds(self, duration_hours: float) -> float | None:
        configured = self.timeout_base_seconds + max(0.0, duration_hours) * (
            self.timeout_per_audio_hour_seconds
        )
        if configured <= 0:
            configured = None
        else:
            configured *= max(1.0, self.timeout_safety_margin)
        remaining = self.remaining_backstop_seconds()
        if remaining is None:
            return configured
        if remaining <= 0:
            return 0.0
        return min(configured, remaining) if configured is not None else remaining


@dataclass
class ExternalWorkerSummary:
    backend: str
    owner: str
    scanned: int = 0
    claimed: int = 0
    completed: int = 0
    adopted: int = 0
    failed: int = 0
    deferred: int = 0
    budget_declined: int = 0
    unsupported: int = 0
    skipped: int = 0
    suppressed: int = 0
    # Of ``completed``, the older-version transcripts replaced after the backlog drained.
    refreshed: int = 0
    gpu_seconds: float = 0.0
    peak_rss_bytes: int | None = None
    peak_gpu_vram_used_bytes: int | None = None
    gpu_vram_total_bytes: int | None = None
    actual_spend_dollars: float | None = None
    actual_runtime_seconds: float | None = None
    budget_cycle_key: str | None = None
    budget_unit_label: str | None = None
    spend_source: str | None = None
    # Set when the run stopped claiming because storage kept failing (see ClaimLoopSummary).
    aborted: str = ""

    def update_resource_peaks(self, tracker: ResourceTracker) -> None:
        if tracker.peak_rss_bytes is not None:
            self.peak_rss_bytes = (
                tracker.peak_rss_bytes
                if self.peak_rss_bytes is None
                else max(self.peak_rss_bytes, tracker.peak_rss_bytes)
            )
        if tracker.peak_gpu_vram_used_bytes is not None:
            self.peak_gpu_vram_used_bytes = (
                tracker.peak_gpu_vram_used_bytes
                if self.peak_gpu_vram_used_bytes is None
                else max(self.peak_gpu_vram_used_bytes, tracker.peak_gpu_vram_used_bytes)
            )
        if tracker.gpu_vram_total_bytes is not None:
            self.gpu_vram_total_bytes = (
                tracker.gpu_vram_total_bytes
                if self.gpu_vram_total_bytes is None
                else max(self.gpu_vram_total_bytes, tracker.gpu_vram_total_bytes)
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "owner": self.owner,
            "scanned": self.scanned,
            "claimed": self.claimed,
            "completed": self.completed,
            "adopted": self.adopted,
            "failed": self.failed,
            "deferred": self.deferred,
            "aborted": self.aborted,
            "budget_declined": self.budget_declined,
            "unsupported": self.unsupported,
            "skipped": self.skipped,
            "suppressed": self.suppressed,
            "refreshed": self.refreshed,
            "gpu_seconds": round(self.gpu_seconds, 3),
            "peak_rss_bytes": self.peak_rss_bytes,
            "peak_gpu_vram_used_bytes": self.peak_gpu_vram_used_bytes,
            "gpu_vram_total_bytes": self.gpu_vram_total_bytes,
            "actual_spend_dollars": (
                round(self.actual_spend_dollars, 6)
                if isinstance(self.actual_spend_dollars, (int, float))
                else None
            ),
            "actual_runtime_seconds": (
                round(self.actual_runtime_seconds, 3)
                if isinstance(self.actual_runtime_seconds, (int, float))
                else None
            ),
            "budget_cycle_key": self.budget_cycle_key,
            "budget_unit_label": self.budget_unit_label,
            "spend_source": self.spend_source,
        }


@dataclass
class ClaimLoopSummary:
    scanned: int = 0
    claimed: int = 0
    completed: int = 0
    adopted: int = 0
    failed: int = 0
    deferred: int = 0
    budget_declined: int = 0
    skipped: int = 0
    # Discovered items dropped before scanning because their lease already settled `done`/`failed`
    # at this recipe (R2B-02). Not a probe: they never reach the scan budget at all.
    suppressed: int = 0
    # The pass offered every candidate a claim, with no cap, scan or time limit cutting it short.
    exhausted: bool = False
    # Why the pass stopped early on a systemic failure (empty when it did not).
    aborted: str = ""

    def add(self, other: ClaimLoopSummary) -> None:
        for name in (
            "scanned",
            "claimed",
            "completed",
            "adopted",
            "failed",
            "deferred",
            "budget_declined",
            "skipped",
            "suppressed",
        ):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.aborted = self.aborted or other.aborted


@dataclass
class CompletedClaim:
    owner: str
    item: WorkItem
    metadata: dict[str, Any]
    outcome: str
    adopted: bool
    actual_runtime_seconds: float
    estimated_runtime_seconds: float
    peak_rss_bytes: int | None = None
    peak_gpu_vram_used_bytes: int | None = None
    gpu_vram_total_bytes: int | None = None


class ClaimDeferred(RuntimeError):
    """A claimed item should return to the queue/backoff path, not settle terminally failed."""


# A run that meets this many storage failures in a row has a broken credential, endpoint or
# network, not a run of bad episodes: stop claiming instead of working through the queue.
MAX_CONSECUTIVE_STORAGE_FAILURES = 3
# One small object per backend, overwritten each run: outside every garbage-collected prefix.
PREFLIGHT_PREFIX = "worker-preflight"


def _is_storage_infrastructure_error(exc: BaseException) -> bool:
    """True when *exc* (or anything it was raised from) is a storage service, credential or
    network failure rather than something wrong with the episode.

    An upload that fails because the key cannot write, or the connection drops, says nothing
    about the recording, so it must not settle the episode terminally failed (and keep it out of
    every later run). A missing object (404) is not one: that is about the episode."""
    try:
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:  # pragma: no cover - storage extras absent
        return False
    seen: set[int] = set()
    err: BaseException | None = exc
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        if isinstance(err, BotoCoreError):
            return True
        if isinstance(err, ClientError):
            status = (err.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
            if isinstance(status, int) and (status in (403, 408, 429) or status >= 500):
                return True
        err = err.__cause__ or err.__context__
    return False


def _unparseable_refusal_hint(exc: BaseException) -> str:
    """Backblaze answers a refused PUT (403 "not entitled") with a response Python's HTTP client
    cannot parse, so botocore reports ``ConnectionClosedError``/``BadStatusLine`` instead of
    ``AccessDenied``. Name the likely cause rather than leaving a transport error."""
    seen: set[int] = set()
    err: BaseException | None = exc
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        if type(err).__name__ in {"ConnectionClosedError", "BadStatusLine"}:
            return (
                " (Backblaze sends a refused PUT as an unparseable response: the application key "
                "most likely lacks write access to this bucket; confirm with a presigned PUT via "
                "curl, which shows the real 403)"
            )
        err = err.__cause__ or err.__context__
    return ""


def preflight_storage_write(storage, backend: str) -> None:
    """Prove this worker can write to transcript storage before it claims anything.

    A worker that cannot write would otherwise transcribe an episode, fail to save it, and repeat
    for every claim, which the first Cloud Batch pilot did with a read-only key. Raises
    ``RuntimeError`` so the run stops with nothing claimed."""
    key = f"{PREFLIGHT_PREFIX}/{backend}.txt"
    try:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "preflight.txt"
            path.write_text(f"{backend} {datetime.now(UTC).isoformat()}\n")
            storage.put_file(key, path, "text/plain")
        if not storage.exists(key):
            raise RuntimeError("the object just written is not readable")
    except Exception as exc:  # noqa: BLE001 - any failure means the worker cannot save work
        raise RuntimeError(
            f"storage write preflight failed for {backend}: {type(exc).__name__}: "
            f"{redact_subprocess_text(str(exc))}{_unparseable_refusal_hint(exc)}"
        ) from exc


def _valid_storage_word_sidecar(storage, key: str | None) -> bool:
    """Check sidecar bytes, not just the existence of the object pointer."""
    if not key or not storage.exists(key):
        return False
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "words.json"
        if not storage.get_file(key, path):
            return False
        return has_valid_timed_words(path.read_bytes())


def _mark_provider_align_ineligible(ep: Episode, recipe: str, reason: str) -> None:
    """Record a provider-align rejection so manifest rebuild routes the item to full ASR."""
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


def _note_oversized_alignment_section(backend: str, exc: BaseException) -> None:
    """Emit an Actions annotation for the memory guard without affecting other backends."""
    message = str(exc)
    if backend != "github-actions" or "alignment section is too long" not in message:
        return
    encoded = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::notice title=Provider-align section too long::{encoded}", flush=True)


def _is_deterministic_media_decode_error(exc: BaseException) -> bool:
    """Identify decoder failures that should be quarantined until audio changes.

    The killable local-subprocess backend (``local_process.ProcessLocalBackend``) can't propagate
    the worker's original exception object across the process boundary — it re-raises a
    ``LocalInferenceWorkerError`` in the parent — so check that wrapper's preserved
    name/message instead of the wrapping exception's own type when present.
    """
    if isinstance(exc, LocalInferenceWorkerError):
        name = exc.worker_exception_name
        message = exc.worker_exception_message.lower()
    else:
        name = type(exc).__name__
        message = str(exc).lower()
    return (name == "IndexError" and message == "tuple index out of range") or name in {
        "DecoderNotFoundError",
        "InvalidDataError",
        "StreamNotFoundError",
    }


def _is_audio_unavailable_error(exc: BaseException) -> bool:
    """True when the audio server failed or could not be reached. That says nothing about the
    recording, so it must not settle the episode terminally failed."""
    import requests

    if isinstance(exc, requests.exceptions.HTTPError):
        status = getattr(exc.response, "status_code", None)
        return isinstance(status, int) and status >= 500
    return isinstance(
        exc,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    )


def _is_rate_limited_error(exc: BaseException) -> bool:
    """True when a provider returned HTTP 429 through direct or child-process execution."""
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) == 429:
        return True
    if isinstance(exc, LocalInferenceWorkerError):
        message = exc.worker_exception_message.lower()
        return exc.worker_exception_name == "HTTPError" and (
            "429" in message or "too many requests" in message
        )
    return False


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer; got {raw!r}") from exc


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def config_from_env(backend: str, *, site_config: dict | None = None) -> ExternalWorkerConfig:
    site_config = site_config or {}
    work_class = os.environ.get("CITYPODS_WORKER_WORK_CLASS", "transcript-asr")
    policy = backend_policy(site_config, backend, work_class=work_class)
    owner = os.environ.get("CITYPODS_WORKER_OWNER") or f"{backend}:{uuid.uuid4().hex}"
    if not owner.startswith(f"{backend}:"):
        owner = f"{backend}:{owner}"
    max_scan_env = os.environ.get("CITYPODS_WORKER_MAX_SCAN")
    max_scan_setting = policy.dispatch.max_scan
    if max_scan_env not in (None, ""):
        max_scan: int | None = _int_env("CITYPODS_WORKER_MAX_SCAN", 0)
    elif max_scan_setting is not None:
        max_scan = max_scan_setting
    else:
        max_scan = None
    return ExternalWorkerConfig(
        backend=backend,
        owner=owner,
        min_claims_per_run=max(0, policy.dispatch.min_claims_per_run),
        max_claims=_int_env("CITYPODS_WORKER_MAX_CLAIMS", policy.dispatch.max_claims_per_run),
        max_scan=max_scan,
        lease_ttl_seconds=_float_env("CITYPODS_WORKER_LEASE_TTL_SECONDS", 20 * 3600),
        work_class=work_class,
        preferred_days=os.environ.get(
            "CITYPODS_WORKER_PREFERRED_DAYS",
            policy.dispatch.preferred_days,
        ),
        estimated_runtime_seconds_per_audio_second=_float_env(
            "CITYPODS_WORKER_ESTIMATED_RUNTIME_SECONDS_PER_AUDIO_SECOND",
            _float_env(
                "CITYPODS_WORKER_BUDGET_UNITS_PER_AUDIO_SECOND",
                _float_env(
                    "CITYPODS_WORKER_GPU_SECONDS_PER_AUDIO_SECOND",
                    policy.task.estimated_runtime_seconds_per_audio_second,
                ),
            ),
        ),
        min_runtime_seconds=_float_env(
            "CITYPODS_WORKER_MIN_RUNTIME_SECONDS",
            _float_env(
                "CITYPODS_WORKER_MIN_BUDGET_UNITS",
                _float_env("CITYPODS_WORKER_MIN_GPU_SECONDS", policy.task.min_runtime_seconds),
            ),
        ),
        fixed_runtime_seconds_per_run=_float_env(
            "CITYPODS_WORKER_FIXED_RUNTIME_SECONDS_PER_RUN",
            _float_env(
                "CITYPODS_WORKER_FIXED_BUDGET_UNITS_PER_RUN",
                policy.task.fixed_runtime_seconds_per_run,
            ),
        ),
        fixed_runtime_seconds_per_claim=_float_env(
            "CITYPODS_WORKER_FIXED_RUNTIME_SECONDS_PER_CLAIM",
            _float_env(
                "CITYPODS_WORKER_FIXED_BUDGET_UNITS_PER_CLAIM",
                policy.task.fixed_runtime_seconds_per_claim,
            ),
        ),
        prefer_min_duration_hours=_float_env(
            "CITYPODS_WORKER_PREFER_MIN_DURATION_HOURS",
            policy.task.prefer_min_duration_hours,
        ),
        fresh_within_days=_float_env(
            "CITYPODS_WORKER_FRESH_WITHIN_DAYS",
            policy.task.fresh_within_days,
        ),
        device=os.environ.get("CITYPODS_WORKER_ASR_DEVICE", "cuda"),
        cpu_threads=_int_env("CITYPODS_WORKER_CPU_THREADS", 4),
        provider_run_id=(
            os.environ.get("CITYPODS_PROVIDER_RUN_ID")
            or os.environ.get("CITYPODS_BEAM_TASK_ID")
            or os.environ.get("CITYPODS_MODAL_FUNCTION_CALL_ID")
        ),
        provider_input_id=os.environ.get("CITYPODS_MODAL_INPUT_ID"),
        batch_size=_int_env("CITYPODS_ASR_BATCH_SIZE", policy.task.batch_size),
    )


class ExternalTranscribeWorker:
    # Hooks a work-class subclass overrides (review/76 §6.2). The defaults are the transcript
    # behaviour, so nothing changes for the transcribe, align and comparison classes.
    _supported_work_classes = SUPPORTED_WORK_CLASSES
    _reserved_work_classes = RESERVED_WORK_CLASSES
    _record_lane = "transcribe"

    def _lease_sk(self, source_key: str) -> str:
        """The ledger ``source_key`` this worker's class claims under (bare for transcript classes,
        a ``<source>@diarize`` namespace for diarization; see ``work_leases.lease_source_key``)."""
        return work_leases.lease_source_key(source_key, self.config.work_class)

    def _run_item(self, item: WorkItem, tracker: ResourceTracker) -> bool:
        if item.work_class in {"transcript-align", "provider-transcript-align"}:
            return self._run_align_item(item, tracker)
        return self._run_transcribe_item(item, tracker)

    def __init__(
        self,
        *,
        config: ExternalWorkerConfig,
        site_config: dict,
        cities: list[City],
        state_dir: Path,
        storage,
    ) -> None:
        self.config = config
        self.site_config = site_config
        self.cities = cities
        self.state_dir = state_dir
        self.storage = storage
        self.defaults = site_config.get("defaults", {})
        self._city_by_source: dict[str, City] = {}
        self._city_by_slug = {c.slug: c for c in cities}
        self._models: dict[tuple[str, str], object] = {}
        self._models_lock = threading.Lock()
        for city in cities:
            self._city_by_source.setdefault(source_key(city), city)
        # GH#1019 commit batch: source_key -> {uid: record}, plus the monotonic time the oldest
        # unflushed record was queued. `_run_claim_loop` claims one item at a time (no concurrency
        # in this loop), so a plain dict is safe without locking.
        self._pending_transcript_records: dict[str, dict[str, dict]] = {}
        self._pending_transcript_since: float | None = None
        # (source_key, uid) -> the claim owner that is holding it, for items claimed in this run. A
        # successful inference only *queues* its record; the lease settles `done` when the batch
        # flush proves the record push landed (see ``_settle_claim_lease``), so `done` can never
        # again mean "artifact written, record lost".
        self._claim_owner_by_uid: dict[tuple[str, str], str] = {}
        # Claims whose transcript record push has landed, awaiting their `done` settle. Drained
        # after the run's budget settlement (see ``_settle_claims_done``).
        self._pending_lease_settles: list[tuple[str, str]] = []
        # Read-only per-source cache of trimmed records used during candidate selection/admission
        # so multi-hundred-MB episodes.json files are not re-parsed on every skipped item. Cleared
        # on save and at the end of run(); never returned to writers.
        self._selection_records_cache: dict[str, dict[str, dict]] = {}

    def _budget_policy(self, work_class: str | None = None):
        return backend_policy(
            self.site_config,
            self.config.backend,
            work_class=work_class or self.config.work_class,
        )

    def _budget_cycle_key(self, policy=None, *, now: datetime | None = None) -> str:
        policy = policy or self._budget_policy()
        return policy_cycle_key(policy.budget, now)

    def _estimated_dollars_per_runtime_second(self, policy=None) -> float:
        policy = policy or self._budget_policy()
        return max(0.0, policy.budget.estimated_dollars_per_runtime_second)

    def _audio_seconds(self, item: WorkItem, metadata: dict[str, Any] | None = None) -> float:
        hours = metadata.get("duration_hours") if isinstance(metadata, dict) else None
        if not isinstance(hours, (int, float)) or hours <= 0:
            hours = item.duration_hours
        if not isinstance(hours, (int, float)) or hours <= 0:
            try:
                _city, ep = self._selection_episode_for(item)
            except KeyError:
                return 0.0
            hours, _source = episode_duration_hours(ep)
        return max(0.0, float(hours) * 3600.0)

    def _runtime_estimate_key(self, item: WorkItem, metadata: dict[str, Any] | None = None) -> str:
        metadata = metadata or self._telemetry_metadata(item)
        gpu_type = os.environ.get("CITYPODS_WORKER_GPU_TYPE") or "unknown"
        model = str(metadata.get("model") or "unknown")
        compute_type = str(metadata.get("compute_type") or "unknown")
        return (
            f"{self.config.backend}:{self.config.work_class}:{gpu_type}:"
            f"{model}:{compute_type}:{self.config.device}"
        )

    def _runtime_seconds_per_audio_second(
        self,
        item: WorkItem,
        metadata: dict[str, Any] | None = None,
    ) -> float:
        metadata = metadata or self._telemetry_metadata(item)
        default = max(0.0, self.config.estimated_runtime_seconds_per_audio_second)
        if not getattr(self.storage, "cas_capable", False):
            return default
        budget, _etag = load_budget_cas(self.storage)
        return budget.runtime_seconds_per_audio_second(
            self._runtime_estimate_key(item, metadata), default
        )

    def _estimate_runtime_seconds(
        self,
        item: WorkItem,
        *,
        planned_claim_count: int = 1,
        metadata: dict[str, Any] | None = None,
    ) -> float:
        metadata = metadata or self._telemetry_metadata(item)
        audio_seconds = self._audio_seconds(item, metadata)
        estimated = (
            audio_seconds * self._runtime_seconds_per_audio_second(item, metadata)
            + self.config.fixed_runtime_seconds_per_claim
        )
        if planned_claim_count > 0 and self.config.fixed_runtime_seconds_per_run > 0:
            estimated += self.config.fixed_runtime_seconds_per_run / planned_claim_count
        return max(self.config.min_runtime_seconds, estimated)

    def _estimate_reservation_dollars(
        self,
        item: WorkItem,
        *,
        planned_claim_count: int = 1,
        metadata: dict[str, Any] | None = None,
        policy=None,
    ) -> tuple[float, float]:
        policy = policy or self._budget_policy(work_class=item.work_class)
        estimated_runtime_seconds = self._estimate_runtime_seconds(
            item,
            planned_claim_count=planned_claim_count,
            metadata=metadata,
        )
        return (
            estimated_runtime_seconds * self._estimated_dollars_per_runtime_second(policy),
            estimated_runtime_seconds,
        )

    def _beam_actual_spend(self, *, run_elapsed_seconds: float, policy) -> tuple[float | None, str]:
        rate = self._estimated_dollars_per_runtime_second(policy)
        if rate <= 0:
            return None, "beam-missing-rate"
        return max(0.0, run_elapsed_seconds) * rate, "beam-runtime-rate"

    def _modal_actual_spend(
        self,
        *,
        started_at: datetime,
        finished_at: datetime,
        fallback_run_elapsed_seconds: float,
        policy,
    ) -> tuple[float | None, str]:
        function_call_id = self.config.provider_run_id
        if function_call_id:
            try:
                import modal

                report = modal.Workspace.from_context().billing.report(
                    start=started_at - timedelta(minutes=5),
                    end=finished_at + timedelta(minutes=5),
                    resolution="h",
                )
                total = 0.0
                matched = False
                for row in report:
                    if getattr(row, "object_id", None) != function_call_id:
                        continue
                    matched = True
                    total += float(row.cost)
                if matched:
                    return total, "modal-billing-report"
                print(
                    f"[external-worker] modal billing report had no row for {function_call_id}; "
                    "using runtime fallback",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[external-worker] modal billing lookup warning: {exc}", flush=True)
        rate = self._estimated_dollars_per_runtime_second(policy)
        if rate <= 0:
            return None, "modal-missing-rate"
        return max(0.0, fallback_run_elapsed_seconds) * rate, "modal-runtime-fallback"

    def _provider_actual_spend(
        self,
        *,
        run_started_at: datetime,
        run_finished_at: datetime,
        run_elapsed_seconds: float,
    ) -> tuple[float | None, float | None, str]:
        policy = self._budget_policy()
        if self.config.backend == "modal":
            dollars, source = self._modal_actual_spend(
                started_at=run_started_at,
                finished_at=run_finished_at,
                fallback_run_elapsed_seconds=run_elapsed_seconds,
                policy=policy,
            )
            return dollars, run_elapsed_seconds, source
        if self.config.backend == "beam":
            dollars, source = self._beam_actual_spend(
                run_elapsed_seconds=run_elapsed_seconds,
                policy=policy,
            )
            return dollars, run_elapsed_seconds, source
        rate = self._estimated_dollars_per_runtime_second(policy)
        if rate <= 0:
            return None, run_elapsed_seconds, "runtime-unpriced"
        return max(0.0, run_elapsed_seconds) * rate, run_elapsed_seconds, "runtime-rate"

    def run(self) -> ExternalWorkerSummary:
        summary = ExternalWorkerSummary(backend=self.config.backend, owner=self.config.owner)
        worker_tracker = self._resource_tracker()
        worker_tracker.record("worker-start")
        run_started_at = datetime.now(UTC)
        run_started = time.monotonic()
        settled_claims: list[CompletedClaim] = []
        try:
            if self.config.work_class in self._reserved_work_classes:
                summary.unsupported = 1
                return summary
            if self.config.work_class not in self._supported_work_classes:
                raise ValueError(f"unsupported external worker class: {self.config.work_class!r}")

            base_candidates = self._base_candidates()
            backlog_present = False
            if self._is_preferred_day():
                candidates = base_candidates
            else:
                candidates = [wi for wi in base_candidates if self._is_fresh_candidate(wi)]
                backlog_present = any(not self._is_fresh_candidate(wi) for wi in base_candidates)
            effective_claims = self._effective_max_claims(
                candidates,
                backlog_present=backlog_present,
            )
            policy = self._budget_policy()
            budget_cycle = self._budget_cycle_key(policy)
            summary.budget_cycle_key = budget_cycle
            summary.budget_unit_label = policy.budget.unit_label
            claim_summary, claims = self._run_claim_loop(
                candidates,
                max_worked=effective_claims,
                should_stop=None,
                budget_policy=policy,
                budget_cycle=budget_cycle,
            )
            # The later passes run only while each earlier one ran out of work: the pass above
            # offered every candidate and none was declined for budget. In order: untranscribed
            # episodes outside the preferred duration, then (gcp-tpu only) archive episodes and
            # comparisons, then older-version transcripts.
            drained = not candidates or (
                claim_summary.exhausted and claim_summary.budget_declined == 0
            )
            allowance = effective_claims
            for name, later in (
                ("other-duration", self._other_duration_candidates),
                ("archive", self._archive_candidates),
                ("comparison", self._comparison_candidates),
                ("refresh", self._refresh_candidates),
            ):
                if not (drained and self._is_preferred_day()):
                    break
                items = later()
                if not items:
                    continue
                allowance = allowance or self._effective_max_claims(items)
                # Refused and adopted claims spend scan budget, not the transcription allowance.
                attempted = claim_summary.completed - claim_summary.adopted + claim_summary.failed
                later_summary, later_claims = self._run_claim_loop(
                    items,
                    max_worked=allowance - attempted,
                    should_stop=None,
                    budget_policy=policy,
                    budget_cycle=budget_cycle,
                    claim_offset=claim_summary.claimed,
                    scanned_before=claim_summary.scanned,
                )
                drained = later_summary.exhausted and later_summary.budget_declined == 0
                if name == "refresh":
                    summary.refreshed = later_summary.completed
                claim_summary.add(later_summary)
                claims += later_claims
            summary.scanned = claim_summary.scanned
            summary.claimed = claim_summary.claimed
            summary.completed = claim_summary.completed
            summary.adopted = claim_summary.adopted
            summary.failed = claim_summary.failed
            summary.deferred = claim_summary.deferred
            summary.aborted = claim_summary.aborted
            summary.budget_declined = claim_summary.budget_declined
            summary.skipped = claim_summary.skipped
            summary.suppressed = claim_summary.suppressed
            summary.gpu_seconds = sum(claim.actual_runtime_seconds for claim in claims)
            for claim in claims:
                summary.update_resource_peaks(
                    ResourceTracker(
                        peak_rss_bytes=claim.peak_rss_bytes,
                        peak_gpu_vram_used_bytes=claim.peak_gpu_vram_used_bytes,
                        gpu_vram_total_bytes=claim.gpu_vram_total_bytes,
                    )
                )
            settled_claims.extend(claims)
            return summary
        finally:
            # GH#1019: drain whatever the batch didn't reach its own size/age bound to flush yet.
            # Best-effort — a failure here leaves the records un-pushed but the artifacts already
            # durable on canonical storage and the leases still held, so a later run's adoption
            # path re-queues (and flushes) the same records rather than losing the work.
            try:
                self._flush_pending_transcripts(raise_on_transient=False)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[{self.config.backend}-worker] warning: end-of-run transcript batch "
                    f"flush failed: {exc}",
                    flush=True,
                )
            try:
                if settled_claims:
                    run_finished_at = datetime.now(UTC)
                    run_elapsed_seconds = max(0.0, time.monotonic() - run_started)
                    actual_spend_dollars, actual_runtime_seconds, spend_source = (
                        self._provider_actual_spend(
                            run_started_at=run_started_at,
                            run_finished_at=run_finished_at,
                            run_elapsed_seconds=run_elapsed_seconds,
                        )
                    )
                    total_claim_runtime = sum(
                        claim.actual_runtime_seconds
                        for claim in settled_claims
                        if claim.actual_runtime_seconds > 0
                    )
                    settlements: list[dict[str, Any]] = []
                    for claim in settled_claims:
                        actual_dollars = None
                        if (
                            isinstance(actual_spend_dollars, (int, float))
                            and actual_spend_dollars >= 0
                            and total_claim_runtime > 0
                        ):
                            actual_dollars = actual_spend_dollars * (
                                claim.actual_runtime_seconds / total_claim_runtime
                            )
                        else:
                            actual_dollars = (
                                claim.actual_runtime_seconds
                                * self._estimated_dollars_per_runtime_second()
                            )
                        settlements.append(
                            {
                                "owner": claim.owner,
                                "actual": actual_dollars,
                                "cycle": summary.budget_cycle_key,
                                "estimate_key": self._runtime_estimate_key(
                                    claim.item, claim.metadata
                                ),
                                "audio_seconds": self._audio_seconds(claim.item, claim.metadata),
                                "actual_runtime_seconds": claim.actual_runtime_seconds,
                                "estimated_runtime_seconds": claim.estimated_runtime_seconds,
                            }
                        )
                    self._settle_reservations(settlements)
                    summary.actual_spend_dollars = actual_spend_dollars
                    summary.actual_runtime_seconds = actual_runtime_seconds
                    summary.spend_source = spend_source
                # Last: records are durable and the budget is settled, so the lease can carry `done`
                # without stranding a reservation the reaper can no longer see (above).
                self._settle_claims_done()
                worker_tracker.record("worker-finish")
                summary.update_resource_peaks(worker_tracker)
            finally:
                # Clear after settlement so _audio_seconds() cannot repopulate a stale cache.
                self._clear_selection_cache()

    def _run_with_retry(self, item: WorkItem, tracker: ResourceTracker, *, owner: str) -> bool:
        """Returns True if the item was *adopted* (artifacts already present) rather than
        freshly transcribed."""
        last: Exception | None = None
        for _attempt in range(2):
            try:
                return self._run_with_renewal(item, tracker, owner=owner)
            except ClaimDeferred:
                raise
            except StorageReadUnavailable as exc:
                print(
                    f"[{self.config.backend}-worker] deferred "
                    f"{item.source_key}/{item.episode_uid}: transient storage read: {exc}",
                    flush=True,
                )
                raise ClaimDeferred("transient-storage-read") from exc
            except TransientStateSyncError as exc:
                print(
                    f"[{self.config.backend}-worker] deferred "
                    f"{item.source_key}/{item.episode_uid}: transient state sync: {exc}",
                    flush=True,
                )
                raise ClaimDeferred("transient-state-sync") from exc
            except Exception as exc:
                if _is_storage_infrastructure_error(exc):
                    print(
                        f"[{self.config.backend}-worker] deferred "
                        f"{item.source_key}/{item.episode_uid}: storage failure: "
                        f"{type(exc).__name__}: {redact_subprocess_text(str(exc))}",
                        flush=True,
                    )
                    raise ClaimDeferred("storage-infrastructure") from exc
                if _is_rate_limited_error(exc):
                    raise ClaimDeferred("rate-limited") from exc
                if _is_audio_unavailable_error(exc):
                    print(
                        f"[{self.config.backend}-worker] deferred "
                        f"{item.source_key}/{item.episode_uid}: audio unavailable: "
                        f"{type(exc).__name__}: {redact_subprocess_text(str(exc))}",
                        flush=True,
                    )
                    raise ClaimDeferred("audio-unavailable") from exc
                if _is_deterministic_media_decode_error(exc):
                    self._quarantine_media_decode(item, exc)
                    raise ClaimDeferred("media-decode") from exc
                last = exc
                continue
        assert last is not None
        raise last

    def _quarantine_media_decode(
        self,
        item: WorkItem,
        exc: BaseException,
        *,
        error: str = "decode",
        strict: bool = False,
    ) -> None:
        """Persist a media quarantine (decode or no-speech), keyed to current audio identity."""
        try:
            _city, ep, records = self._episode_for(item)
            identity = ep.audio_key or ep.hosted_audio_url
            if not identity:
                return
            ep.transcript_media_error = error
            ep.transcript_media_error_last_attempt = datetime.now(UTC).isoformat()
            ep.transcript_media_error_audio_identity = identity
            self._push_owned_transcript_record(item, ep, records, ref_uid=ep.uid or ep.guid)
            reason = "no-speech" if error == "no-speech" else "media-decode"
            print(
                f"[{self.config.backend}-worker] quarantined "
                f"{item.source_key}/{item.episode_uid} reason={reason} "
                f"error={type(exc).__name__}: {redact_subprocess_text(str(exc))}",
                flush=True,
            )
        except Exception as persist_exc:  # noqa: BLE001 - preserve the original item outcome
            if strict:
                raise
            print(
                f"[{self.config.backend}-worker] warning: failed to persist media quarantine "
                f"for {item.source_key}/{item.episode_uid}: {persist_exc}",
                flush=True,
            )

    @staticmethod
    def _clear_media_decode_quarantine(ep: Episode) -> None:
        ep.transcript_media_error = None
        ep.transcript_media_error_last_attempt = None
        ep.transcript_media_error_audio_identity = None

    def _admit_claim(
        self,
        item: WorkItem,
        *,
        metadata: dict[str, Any],
        estimated_runtime_seconds: float,
    ) -> tuple[bool, str | None]:
        # A recording that has already timed out locally is exponentially backing off
        # (``transcript_timeout_backoff_until``, records.py) — without this check that state was
        # written but never read back, so ``abandon()``'s instant no-TTL requeue (below) let any
        # worker re-claim and re-time-out the same poisoned item every run. Base-class check (not
        # ``InternalTranscribeWorker``-only) so Modal/Beam also respect a known-bad item's cooldown
        # instead of spending provider budget re-attempting it while it backs off. Reads the
        # deadline off ``metadata`` (``_telemetry_metadata`` already looked the episode up for this
        # same item) rather than re-fetching it.
        now = datetime.now(UTC)
        for reason, backoff_until in (
            ("timeout-backoff", metadata.get("timeout_backoff_until")),
            ("invalid-word-sidecar-backoff", metadata.get("invalid_words_backoff_until")),
        ):
            if backoff_until is not None and now < backoff_until:
                return False, f"{reason} until={backoff_until.isoformat()}"
        if metadata.get("media_availability_state") == AVAILABILITY_SILENT:
            return False, "media-availability-silent"
        media_error = metadata.get("transcript_media_error")
        media_identity = metadata.get("transcript_media_error_audio_identity")
        if media_error and media_identity and media_identity == metadata.get("audio_identity"):
            if media_error == "no-speech":
                return False, "media-no-speech-quarantine"
            return False, f"media-decode-quarantine error={media_error}"
        return True, None

    def _admission_estimate(
        self, item: WorkItem, *, planned_claim_count: int, metadata: dict[str, Any]
    ) -> float | None:
        """The runtime estimate admission needs, or ``None`` when it refuses on the record alone.

        An estimate reads the budget ledger, so it waits for a held lease unless it decides
        admission.
        """
        return None

    def _after_claim(self, claim: CompletedClaim) -> None:
        return None

    def _scan_limit(self) -> int:
        if self.config.max_scan is not None:
            return self.config.max_scan
        return max(0, self.config.max_claims + _DEFAULT_ADOPT_HEADROOM)

    def _skip_limit(self) -> int | None:
        """Probe allowance for refusals that does *not* consume the scan budget.

        ``None`` (this base class's behavior, i.e. every external worker) keeps R2B-01's accounting:
        an attempt spends one unit whether or not it acquires the lease, so a stale or terminal
        head cannot walk the queue. ``InternalTranscribeWorker`` returns a bounded allowance so a
        dense refusal block cannot retire a deadline-bounded run's ability to claim anything.
        """
        return None

    def _run_claim_loop(
        self,
        candidates: list[WorkItem],
        *,
        max_worked: int | None,
        should_stop,
        budget_policy=None,
        budget_cycle: str | None = None,
        claim_offset: int = 0,
        scanned_before: int = 0,
    ) -> tuple[ClaimLoopSummary, list[CompletedClaim]]:
        candidates, suppressed = self._without_suppressed(candidates)
        summary = ClaimLoopSummary(suppressed=suppressed)
        settled_claims: list[CompletedClaim] = []
        ordered = self._ordered(candidates)
        worked = 0
        storage_failures = 0  # consecutive claims that ended in a storage failure
        if max_worked is not None and max_worked <= 0:
            return summary, settled_claims
        scan_cap = self._scan_limit()
        skip_cap = self._skip_limit()
        for item in ordered:
            if should_stop is not None and should_stop():
                break
            if max_worked is not None and worked >= max_worked:
                break
            if scanned_before + summary.scanned >= scan_cap:
                if skip_cap is None:
                    # External accounting: the budget is spent by attempts, so say attempts.
                    print(
                        f"[{self.config.backend}-worker] scan budget exhausted: "
                        f"attempted={summary.scanned} candidates={len(candidates)} "
                        f"claimed={summary.claimed} skipped={summary.skipped}",
                        flush=True,
                    )
                else:
                    # Internal accounting: the budget is spent by acquired claims only.
                    print(
                        f"[{self.config.backend}-worker] claim budget exhausted: "
                        f"claimed={summary.scanned} limit={scan_cap} "
                        f"candidates={len(candidates)} refused={summary.skipped}",
                        flush=True,
                    )
                break
            if skip_cap is not None and summary.skipped >= skip_cap:
                print(
                    f"[{self.config.backend}-worker] refusal allowance exhausted: "
                    f"refused={summary.skipped} limit={skip_cap} "
                    f"candidates={len(candidates)} claimed={summary.claimed}",
                    flush=True,
                )
                break
            if skip_cap is None:
                # External accounting: the attempt itself spends the probe, refusal or not.
                summary.scanned += 1
            # Admission first: a claim this worker then hands back costs four R2 Class-A writes
            # (lease and active index, twice), and a refusal that cannot clear (a quarantine, a
            # spent backstop) would pay them again on every run while the item stays queued.
            metadata = self._telemetry_metadata(item)
            planned = max(1, max_worked or 1)
            admission_estimate = self._admission_estimate(
                item, planned_claim_count=planned, metadata=metadata
            )
            admitted, admit_reason = self._admit_claim(
                item,
                metadata=metadata,
                estimated_runtime_seconds=admission_estimate or 0.0,
            )
            if not admitted:
                summary.skipped += 1
                if admit_reason:
                    print(
                        f"[{self.config.backend}-worker] skipped "
                        f"{item.source_key}/{item.episode_uid} "
                        f"reason={admit_reason}",
                        flush=True,
                    )
                continue
            claim_owner = f"{self.config.owner}:{claim_offset + summary.claimed}"
            held = work_leases.claim(
                self.storage,
                self._lease_sk(item.source_key),
                item.episode_uid,
                owner=claim_owner,
                ttl_seconds=self.config.lease_ttl_seconds,
                pipeline_version=_lease_pipeline_version(item.work_class),
                update_index=True,
                # A refused terminal lease is authoritative evidence the item is finished at this
                # recipe: record it so later scans skip the probe instead of repeating it every
                # run (R2B-02). This is also how the pre-existing terminal backlog gets suppressed.
                suppress_refusals=True,
                # Every candidate here is queued by the *records*, so a terminal `done` lease is
                # stale evidence rather than a refusal: re-claim it and let the adoption path
                # re-push the record that never landed. Without this, a finished episode stayed
                # queued forever and only the operator requeue path could move it.
                adopt_terminal=True,
            )
            if held is None:
                summary.skipped += 1
                continue
            if skip_cap is not None:
                # Internal accounting: only an acquired claim spends the claim budget (external
                # workers already charged the attempt to it above).
                summary.scanned += 1
            summary.claimed += 1
            self._claim_owner_by_uid[(item.source_key, item.episode_uid)] = claim_owner
            estimated_runtime_seconds = (
                self._estimate_runtime_seconds(item, planned_claim_count=planned, metadata=metadata)
                if admission_estimate is None
                else admission_estimate
            )
            # Again, now the lease is held: a slow claim can use up what was left of the window.
            admitted, admit_reason = self._admit_claim(
                item,
                metadata=metadata,
                estimated_runtime_seconds=estimated_runtime_seconds,
            )
            if not admitted:
                # Nothing ran, so drop the settle hook along with the claim.
                self._claim_owner_by_uid.pop((item.source_key, item.episode_uid), None)
                work_leases.abandon(
                    self.storage,
                    self._lease_sk(item.source_key),
                    item.episode_uid,
                    owner=claim_owner,
                    update_index=True,
                )
                summary.skipped += 1
                print(
                    f"[{self.config.backend}-worker] skipped "
                    f"{item.source_key}/{item.episode_uid} reason={admit_reason}",
                    flush=True,
                )
                continue
            print(
                f"[{self.config.backend}-worker] claim-start "
                f"{item.source_key}/{item.episode_uid} "
                f"duration_h={float(metadata.get('duration_hours') or 0.0):.3f} "
                f"estimate_s={estimated_runtime_seconds:.1f}",
                flush=True,
            )
            if budget_policy is not None:
                estimate = estimated_runtime_seconds * self._estimated_dollars_per_runtime_second(
                    budget_policy
                )
                cap = budget_policy.budget.spendable_dollars
                max_inflight = budget_policy.dispatch.max_inflight
                if (
                    cap <= 0
                    or max_inflight <= 0
                    or not self._reserve_budget(
                        claim_owner,
                        est=estimate,
                        cap=cap,
                        max_inflight=max_inflight,
                        cycle=budget_cycle,
                    )
                ):
                    # Same as the admission denial: budget never admitted this claim, so it will
                    # never flush a record and must not keep the settle hook.
                    self._claim_owner_by_uid.pop((item.source_key, item.episode_uid), None)
                    work_leases.abandon(
                        self.storage,
                        self._lease_sk(item.source_key),
                        item.episode_uid,
                        owner=claim_owner,
                        update_index=True,
                    )
                    summary.budget_declined += 1
                    break

            started_at = datetime.now(UTC).isoformat()
            started = time.monotonic()
            tracker = self._resource_tracker()
            tracker.start_rss_monitor()
            tracker.record("claim-start")
            outcome = "failed"
            actual = 0.0
            adopted = False
            try:
                adopted = self._run_with_retry(item, tracker, owner=claim_owner)
            except ClaimDeferred as exc:
                actual = max(0.0, time.monotonic() - started)
                self._claim_owner_by_uid.pop((item.source_key, item.episode_uid), None)
                if str(exc) == "storage-infrastructure":
                    storage_failures += 1
                else:
                    storage_failures = 0  # the streak is of consecutive storage failures
                if str(exc) == "invalid-word-sidecar":
                    self._record_invalid_words_backoff(item)
                work_leases.abandon(
                    self.storage,
                    self._lease_sk(item.source_key),
                    item.episode_uid,
                    owner=claim_owner,
                    update_index=True,
                )
                summary.deferred += 1
                # Not a real (successful or failed) transcription attempt — a timeout, a stop
                # request, or a backstop miss all hand the item straight back to the queue/backoff
                # path, so it must not consume a ``max_claims`` slot the way a genuine attempt does
                # (a run full of timeouts would otherwise report itself "done" with zero output).
                outcome = "deferred"
            except Exception as exc:
                actual = max(0.0, time.monotonic() - started)
                self._claim_owner_by_uid.pop((item.source_key, item.episode_uid), None)
                storage_failures = 0
                work_leases.release(
                    self.storage,
                    self._lease_sk(item.source_key),
                    item.episode_uid,
                    owner=claim_owner,
                    state="failed",
                    update_index=True,
                    # Terminal at this recipe: keep the item out of the next run's discovery scan
                    # instead of paying a refused Class-B probe for it every run (R2B-02).
                    suppress=True,
                )
                summary.failed += 1
                worked += 1
                outcome = "failed"
                safe_error = redact_subprocess_text(str(exc))
                print(
                    f"[{self.config.backend}-worker] failed "
                    f"{item.source_key}/{item.episode_uid}: "
                    f"{type(exc).__name__}: {safe_error}",
                    flush=True,
                )
            else:
                actual = max(0.0, time.monotonic() - started)
                storage_failures = 0
                summary.completed += 1
                if adopted:
                    summary.adopted += 1
                else:
                    worked += 1
                outcome = "success"
            finally:
                # Stop before settlement so the final sample is included in the claim's peak,
                # including runs that fail during model load or audio materialization.
                tracker.stop_rss_monitor()
                settled_claims.append(
                    CompletedClaim(
                        owner=claim_owner,
                        item=item,
                        metadata=metadata,
                        outcome=outcome,
                        adopted=adopted,
                        actual_runtime_seconds=actual,
                        estimated_runtime_seconds=estimated_runtime_seconds,
                        peak_rss_bytes=tracker.peak_rss_bytes,
                        peak_gpu_vram_used_bytes=tracker.peak_gpu_vram_used_bytes,
                        gpu_vram_total_bytes=tracker.gpu_vram_total_bytes,
                    )
                )
                self._after_claim(settled_claims[-1])
                tracker.record("claim-finish")
                self._append_telemetry_sample(
                    item=item,
                    metadata=metadata,
                    tracker=tracker,
                    outcome=outcome,
                    started_at=started_at,
                    elapsed_seconds=actual,
                    owner=claim_owner,
                )
                print(
                    f"[{self.config.backend}-worker] claim-finish "
                    f"{item.source_key}/{item.episode_uid} outcome={outcome} "
                    f"duration_h={float(metadata.get('duration_hours') or 0.0):.3f} "
                    f"estimate_s={estimated_runtime_seconds:.1f} actual_s={actual:.1f}",
                    flush=True,
                )
            if storage_failures >= MAX_CONSECUTIVE_STORAGE_FAILURES:
                summary.aborted = f"{storage_failures} consecutive storage failures"
                print(
                    f"[{self.config.backend}-worker] stopping: {summary.aborted}; the episodes "
                    "were returned to the queue, not marked failed",
                    flush=True,
                )
                break
        else:
            summary.exhausted = True
        return summary, settled_claims

    def _renew_interval(self) -> float:
        """Seconds between lease renewals during one inference. Capped at 300s so a renewal always
        lands well inside even a short TTL; floored at 60s so a small TTL can't spin the thread.
        Its own method so tests can shrink it below the 60s floor without a real long inference."""
        return max(60.0, min(300.0, self.config.lease_ttl_seconds / 3))

    def _run_with_renewal(self, item: WorkItem, tracker: ResourceTracker, *, owner: str) -> bool:
        stop = threading.Event()
        interval = self._renew_interval()
        ref = f"{item.source_key}/{item.episode_uid}"

        def _renew() -> None:
            while not stop.wait(interval):
                # A transient storage/client error (not just CASConflict) must not kill
                # the renewal thread and let the lease silently expire mid-transcribe —
                # log and try again on the next interval.
                try:
                    renewed = work_leases.renew(
                        self.storage,
                        self._lease_sk(item.source_key),
                        item.episode_uid,
                        owner=owner,
                        ttl_seconds=self.config.lease_ttl_seconds,
                        update_index=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    print(f"[external-worker] lease renew failed (will retry): {exc}", flush=True)
                    continue
                if renewed is None:
                    # We no longer hold it (owner changed / reaped / expired past TTL) — and can't
                    # regain it, so stop renewing rather than re-logging every interval for the rest
                    # of a multi-hour job. Surface it once: a re-claim of content-addressed work is
                    # wasteful, not corrupting, but silent loss of a long job's lease is exactly
                    # what an operator wants to see. The inference itself proceeds regardless.
                    print(
                        f"[external-worker] lease renew skipped {ref} (no longer held)", flush=True
                    )
                    return
                expiry = renewed.lease_expiry.isoformat() if renewed.lease_expiry else None
                print(f"[external-worker] lease renewed {ref} expiry={expiry}", flush=True)

        t = threading.Thread(target=_renew, name="citypods-worker-lease-renew", daemon=True)
        t.start()
        try:
            return self._run_item(item, tracker)
        finally:
            stop.set()
            t.join(timeout=1)

    def _resource_tracker(self) -> ResourceTracker:
        return ResourceTracker(log=lambda msg: print(msg, flush=True))

    def _ordered(self, items: list[WorkItem]) -> list[WorkItem]:
        """Rotate *items* to this worker's scan offset. Delegates to the shared
        ``work_leases.ordered_candidates`` primitive rather than re-deriving the rotation here, so
        this worker and ``run_claim_loop`` can never silently diverge on how the scan offset is
        applied (see ``work_leases.run_claim_loop``'s docstring for what else, beyond ordering,
        still differs between this worker and that reference loop)."""
        return work_leases.ordered_candidates(items, self.config.owner)

    def _manifest(self) -> list[WorkItem]:
        return rebuild_manifest_from_state(
            self.cities,
            site_config=self.site_config,
            state_dir=self.state_dir,
        )

    def _other_duration_candidates(self) -> list[WorkItem]:
        """Untranscribed episodes this worker skips only because of its duration preference."""
        return [
            wi
            for wi in self._manifest()
            if wi.work_class == self.config.work_class
            and wi.state == "queued"
            and wi.priority_bucket == BUCKET_FEED_VISIBLE
            and not self._preferred_duration(wi)
        ]

    def _refresh_candidates(self) -> list[WorkItem]:
        """Older-version fresh-ASR transcripts to replace, newest meeting first."""
        defaults = self.site_config.get("defaults") or {}
        if self.config.work_class != "transcript-asr" or not defaults.get(
            "asr_refresh_stale_transcripts"
        ):
            return []
        stale = [
            wi
            for wi in self._manifest()
            if wi.work_class == "transcript-asr"
            and wi.refresh
            and wi.priority_bucket == BUCKET_FEED_VISIBLE
        ]
        stale.sort(key=lambda wi: -(wi.published.timestamp()) if wi.published else 0)
        return stale

    def _queued_candidates(self, work_class: str, bucket: str) -> list[WorkItem]:
        return [
            wi
            for wi in self._manifest()
            if wi.work_class == work_class and wi.state == "queued" and wi.priority_bucket == bucket
        ]

    def _takes_archive(self) -> bool:
        """Only the ``gcp-tpu`` campaign has the capacity to work past the published window."""
        return self.config.backend == "gcp-tpu"

    def _claimable(self, items: list[WorkItem]) -> list[WorkItem]:
        """Drop items whose record already refuses a claim (quarantine, backoff, silent audio).

        ``gcp-tpu`` moves to its next tier only when one is used up, and it ends a VM as failed
        when its claims complete nothing, so refusals that cannot clear must not be candidates.
        """
        return [
            wi
            for wi in items
            if self._admit_claim(
                wi, metadata=self._telemetry_metadata(wi), estimated_runtime_seconds=0.0
            )[0]
        ]

    def _base_candidates(self) -> list[WorkItem]:
        candidates = [
            wi
            for wi in self._queued_candidates(self.config.work_class, BUCKET_FEED_VISIBLE)
            if self._preferred_duration(wi)
        ]
        if self._takes_archive():
            return self._claimable(candidates)
        # Provider alignment is the fast coverage path.  A comparison ASR rendition is admitted
        # only after this worker sees no ordinary ASR work, so it cannot consume the limited
        # GitHub-runner budget while fresh-ASR-only episodes are still waiting.
        if self.config.work_class == "transcript-asr" and not candidates:
            candidates = [
                wi
                for wi in self._queued_candidates("transcript-asr-comparison", BUCKET_FEED_VISIBLE)
                if self._preferred_duration(wi)
            ]
        return candidates

    def _archive_candidates(self) -> list[WorkItem]:
        """``gcp-tpu`` only: hosted episodes older than the feed window, after the feed's own.

        Any length: no later pass would pick up an archive episode outside the duration preference.
        """
        if not self._takes_archive():
            return []
        return self._claimable(
            self._queued_candidates(self.config.work_class, BUCKET_RECENT_ARCHIVE)
        )

    def _comparison_candidates(self) -> list[WorkItem]:
        """``gcp-tpu`` only: comparisons come after all untranscribed episodes, archive included."""
        if not (self._takes_archive() and self.config.work_class == "transcript-asr"):
            return []
        return self._claimable(
            self._queued_candidates("transcript-asr-comparison", BUCKET_FEED_VISIBLE)
        )

    def _without_suppressed(self, candidates: list[WorkItem]) -> tuple[list[WorkItem], int]:
        """Split off discovered items whose lease already settled terminally as ``failed`` here.

        The snapshot read is *derived* from settled leases and is not claim authority — the GET/CAS
        before a real claim is untouched — and it fails open (unsupported storage, absent or
        unreadable snapshot → every candidate kept), so the worst case is exactly the pre-R2B-02
        scan cost, never hidden work.

        Only ``failed`` entries are honoured. A ``failed`` item is a completed attempt that a
        normal sweep must not retry, so skipping its probe protects the scan budget (R2B-01). A
        ``done`` entry for a candidate is by definition the record-drift case — the manifest is
        derived from the records, so an item it still queues is not finished however terminal its
        lease looks — and skipping it is exactly what made that drift permanent and forced an
        operator requeue. Those candidates are kept, claimed (:func:`work_leases.claim` with
        ``adopt_terminal``) and repaired by the adoption path.
        """
        if not hasattr(self.storage, "get_bytes"):
            return candidates, 0
        version = _lease_pipeline_version(self.config.work_class)
        try:
            suppressed = work_leases.load_suppression(self.storage, version, states={"failed"})
        except Exception as exc:  # noqa: BLE001 — suppression is an optimization, never a gate
            print(
                f"[{self.config.backend}-worker] suppression snapshot unavailable "
                f"(recipe {version}): {exc}",
                flush=True,
            )
            return candidates, 0
        if not suppressed:
            return candidates, 0
        kept = [
            wi
            for wi in candidates
            if (self._lease_sk(wi.source_key), wi.episode_uid) not in suppressed
        ]
        dropped = len(candidates) - len(kept)
        if not dropped:
            return candidates, 0
        print(
            f"[{self.config.backend}-worker] dropped {dropped} of {len(candidates)} discovered "
            f"candidates already settled failed (recipe {version})",
            flush=True,
        )
        return kept, dropped

    def _city_for(self, item: WorkItem) -> City:
        if item.city_slug and item.city_slug in self._city_by_slug:
            return self._city_by_slug[item.city_slug]
        city = self._city_by_source.get(item.source_key)
        if city is None:
            raise KeyError(f"no city config found for source {item.source_key}")
        return city

    def _record_invalid_words_backoff(self, item: WorkItem) -> None:
        """Persist a cooldown after fresh ASR returns no usable timed words."""
        city, ep, records = self._episode_for(item)
        del city
        ep.transcript_invalid_words_attempts += 1
        ep.transcript_invalid_words_last_attempt = datetime.now(UTC).isoformat()
        try:
            self._push_owned_transcript_record(item, ep, records, ref_uid=ep.uid or ep.guid)
        except Exception as exc:  # noqa: BLE001 - preserve the retryable deferred outcome
            print(
                f"[{self.config.backend}-worker] warning: failed to push invalid-word-sidecar "
                f"backoff for {item.source_key}/{item.episode_uid}: {exc}",
                flush=True,
            )

    def _load_source_records(self, source_key: str) -> dict:
        return load_records(self.state_dir, source_key)

    def _save_queued_records(self, source_key: str, records: dict) -> None:
        save_records(self.state_dir, source_key, records)
        self._invalidate_selection_cache(source_key)

    def _invalidate_selection_cache(self, source_key: str) -> None:
        cache = getattr(self, "_selection_records_cache", None)
        if cache is not None:
            cache.pop(source_key, None)

    def _clear_selection_cache(self) -> None:
        cache = getattr(self, "_selection_records_cache", None)
        if cache is not None:
            cache.clear()

    def _batch_max_items(self) -> int:
        return _TRANSCRIPT_BATCH_MAX_ITEMS

    def _batch_max_seconds(self) -> float:
        return _TRANSCRIPT_BATCH_MAX_SECONDS

    def _episode_for(self, item: WorkItem) -> tuple[City, Episode, dict]:
        city = self._city_for(item)
        records = self._load_source_records(item.source_key)
        rec = records.get(item.episode_uid)
        if rec is None:
            raise KeyError(f"missing record {item.source_key}/{item.episode_uid}")
        return city, record_to_episode(rec), records

    def _selection_episode_for(self, item: WorkItem) -> tuple[City, Episode]:
        """Read-only episode lookup backed by a per-source trimmed record cache.

        Respects subclasses or test instances that override ``_episode_for``.
        """
        if (
            "_episode_for" in self.__dict__
            or type(self)._episode_for is not ExternalTranscribeWorker._episode_for
        ):
            city, ep, _records = self._episode_for(item)
            return city, ep
        city = self._city_for(item)
        cache = getattr(self, "_selection_records_cache", None)
        if cache is None:
            cache = {}
            self._selection_records_cache = cache
        cached = cache.get(item.source_key)
        if cached is None:
            records = self._load_source_records(item.source_key)
            cached = {
                uid: {k: v for k, v in rec.items() if k not in _SELECTION_UNUSED_FIELDS}
                if isinstance(rec, dict)
                else rec
                for uid, rec in records.items()
            }
            cache[item.source_key] = cached
        rec = cached.get(item.episode_uid)
        if rec is None:
            raise KeyError(f"missing record {item.source_key}/{item.episode_uid}")
        return city, record_to_episode(rec)

    def _estimate_gpu_seconds(self, item: WorkItem) -> float:
        estimated_dollars, _estimated_runtime_seconds = self._estimate_reservation_dollars(item)
        return estimated_dollars

    def _preferred_duration(self, item: WorkItem) -> bool:
        min_hours = max(0.0, self.config.prefer_min_duration_hours)
        return min_hours <= 0 or item.duration_hours <= 0 or item.duration_hours >= min_hours

    def _preferred_freshness(self, item: WorkItem) -> bool:
        if self._is_preferred_day():
            return True
        return self._is_fresh_candidate(item)

    def _is_fresh_candidate(self, item: WorkItem) -> bool:
        if item.published is None:
            return False
        age_days = (datetime.now(UTC) - item.published).total_seconds() / 86400
        return age_days <= max(0.0, self.config.fresh_within_days)

    def _is_preferred_day(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        if self.config.preferred_days == "all":
            return True
        day_is_even = now.day % 2 == 0
        return day_is_even if self.config.preferred_days == "even" else not day_is_even

    def _remaining_run_slots(self, now: datetime | None = None) -> int:
        if self._budget_policy().budget.campaign:
            return 1  # a one-off credit expires; do not pace it across a month
        now = now or datetime.now(UTC)
        if now.month == 12:
            rollover = datetime(now.year + 1, 1, 1, tzinfo=UTC)
        else:
            rollover = datetime(now.year, now.month + 1, 1, tzinfo=UTC)
        slots = 0
        cursor = now.replace(hour=0, minute=0, second=0, microsecond=0)
        while cursor.date() < rollover.date():
            if self._is_preferred_day(cursor):
                slots += 1
            cursor += timedelta(days=1)
        return max(1, slots)

    def _effective_max_claims(
        self,
        candidates: list[WorkItem],
        *,
        backlog_present: bool = False,
    ) -> int:
        hard_cap = max(0, self.config.max_claims)
        if hard_cap <= 0 or not candidates:
            return 0
        policy = backend_policy(
            self.site_config,
            self.config.backend,
            work_class=self.config.work_class,
        )
        if not getattr(self.storage, "cas_capable", False):
            return hard_cap
        budget, _etag = load_budget_cas(self.storage)
        budget.roll_month()
        cycle = self._budget_cycle_key(policy)
        used_units = budget.current_ledger(self.config.backend, cycle=cycle).used_units
        remaining_dollars = max(0.0, policy.budget.spendable_dollars - used_units)
        if remaining_dollars <= 0:
            return 0
        claim_dollars = self._planned_units_per_claim()
        if claim_dollars <= 0:
            return hard_cap
        target_dollars = remaining_dollars / self._remaining_run_slots()
        target_dollars = max(
            0.0,
            target_dollars
            - (
                self.config.fixed_runtime_seconds_per_run
                * self._estimated_dollars_per_runtime_second(policy)
            ),
        )
        paced_cap = int(target_dollars // claim_dollars)
        if self._is_preferred_day():
            paced_cap = max(self.config.min_claims_per_run, paced_cap)
        elif backlog_present:
            paced_cap = 1
        elif candidates:
            paced_cap = max(1, paced_cap)
        return min(hard_cap, max(0, paced_cap))

    def _planned_units_per_claim(self) -> float:
        telemetry = load_worker_telemetry(self.storage)
        rows = telemetry.get("samples") if isinstance(telemetry, dict) else []
        estimates = [
            float(row["budget_dollars_estimate"])
            for row in rows or []
            if isinstance(row, dict)
            and row.get("backend") == self.config.backend
            and isinstance(row.get("budget_dollars_estimate"), (int, float))
        ]
        if estimates:
            return max(0.0, sum(estimates[-10:]) / min(10, len(estimates)))
        return max(
            0.0,
            self.config.min_runtime_seconds * self._estimated_dollars_per_runtime_second(),
        )

    def _telemetry_metadata(self, item: WorkItem) -> dict[str, Any]:
        try:
            city, ep = self._selection_episode_for(item)
        except KeyError:
            return {
                "duration_hours": float(item.duration_hours or 0.0),
                "model": None,
                "compute_type": None,
                "timeout_backoff_until": None,
                "invalid_words_backoff_until": None,
                "audio_identity": None,
                "transcript_media_error": None,
                "transcript_media_error_audio_identity": None,
                "media_availability_state": None,
            }
        hours, _source = episode_duration_hours(ep)
        avail = getattr(ep, "media_availability", None)
        avail_state = None
        if avail is not None and getattr(avail, "state", None) == AVAILABILITY_SILENT:
            fp = getattr(avail, "source_fingerprint", None)
            profile = getattr(avail, "profile", "") or ""
            if fp and fp == availability_source_fingerprint(ep, profile):
                avail_state = AVAILABILITY_SILENT
        return {
            "duration_hours": hours,
            "model": city.asr_model,
            "compute_type": city.asr_compute_type,
            # Carried alongside the other per-episode lookups this method already does, so
            # ``_admit_claim`` can gate on it without a second ``_episode_for``/``load_records``
            # round trip for the same item.
            "timeout_backoff_until": transcript_timeout_backoff_until(ep),
            "invalid_words_backoff_until": transcript_invalid_words_backoff_until(ep),
            "audio_identity": getattr(ep, "audio_key", None)
            or getattr(ep, "hosted_audio_url", None),
            "transcript_media_error": getattr(ep, "transcript_media_error", None),
            "transcript_media_error_audio_identity": getattr(
                ep, "transcript_media_error_audio_identity", None
            ),
            "media_availability_state": avail_state,
        }

    def _model(self, city: City, tracker: ResourceTracker | None = None):
        return self._model_with_workers(city, tracker=tracker, num_workers=1)

    def _model_with_workers(
        self,
        city: City,
        tracker: ResourceTracker | None = None,
        *,
        num_workers: int = 1,
    ):
        # Key on the RESOLVED source, not city.asr_model: when ASR_MODEL_PATH is set
        # (e.g. the baked model in the Modal/Beam image), every city loads the same
        # bytes, so keying on city.asr_model would reload the identical model per model
        # name instead of reusing one cached instance.
        model_source = os.environ.get("ASR_MODEL_PATH") or city.asr_model
        key = (model_source, city.asr_compute_type, max(1, int(num_workers)))
        if key not in self._models:
            with self._models_lock:
                if key not in self._models:
                    from faster_whisper import WhisperModel

                    self._models[key] = WhisperModel(
                        model_source,
                        device=self.config.device,
                        compute_type=city.asr_compute_type,
                        cpu_threads=self.config.cpu_threads,
                        num_workers=max(1, int(num_workers)),
                    )
                    if tracker is not None:
                        tracker.record("after-model-load")
        return self._models[key]

    def _vocabulary(self, item: WorkItem, ep: Episode):
        return asr_vocabulary(
            ep, self.storage, source_roster_rows(self.state_dir, item.source_key, [ep])
        )

    def _transcribe_fresh(
        self,
        item: WorkItem,
        city: City,
        ep: Episode,
        audio_path: Path,
        tracker: ResourceTracker,
        *,
        model_num_workers: int = 1,
    ):
        model = self._model_with_workers(city, tracker, num_workers=model_num_workers)
        vocabulary = self._vocabulary(item, ep)
        tracker.record("before-asr")
        artifacts = transcribe(
            audio_path,
            model,
            city.asr_language or None,
            city.asr_compute_type,
            city.asr_beam_size,
            None,
            self.config.cpu_threads,
            vocabulary=vocabulary,
            batch_size=self.config.batch_size,
        )
        tracker.record("after-asr")
        return artifacts

    def _log_alignment_speed(self, item: WorkItem, ep: Episode, started: float) -> None:
        """Log per-file provider alignment throughput in audio-realtime multiples."""
        try:
            duration_hours, _source = episode_duration_hours(ep)
        except AttributeError:
            # Keep this diagnostic side effect non-fatal for narrow test doubles and legacy
            # episode objects that predate the consolidated duration fields.
            duration_hours = max(0.0, float(getattr(ep, "duration", 0.0) or 0.0) / 3600.0)
        audio_seconds = max(0.0, float(duration_hours or 0.0) * 3600.0)
        elapsed = max(0.001, time.monotonic() - started)
        if audio_seconds <= 0:
            return
        print(
            f"[{self.config.backend}-worker] provider-align done "
            f"{item.source_key}/{item.episode_uid} "
            f"audio_s={audio_seconds:.1f} elapsed_s={elapsed:.1f} "
            f"realtime_x={audio_seconds / elapsed:.2f}",
            flush=True,
        )

    def _push_owned_transcript_record(
        self,
        item: WorkItem,
        ep: Episode,
        records: dict,
        *,
        ref_uid: str,
    ) -> None:
        records[item.episode_uid] = episode_to_record(ep)
        save_records(self.state_dir, item.source_key, records)
        try:
            pushed = push_records_merged(
                self.storage,
                self.state_dir,
                [item.source_key],
                protected_blocks=protected_blocks_for_lane(self._record_lane),
                lane=self._record_lane,
                owned_uids={item.source_key: frozenset({item.episode_uid})},
                raise_on_transient=True,
            )
        finally:
            self._invalidate_selection_cache(item.source_key)
        if pushed != 1 and unsaved_record_sources(self.state_dir, [item.source_key]):
            raise TransientStateSyncError(
                f"failed to push owned transcript record for {item.source_key}/{ref_uid}"
            )

    def _queue_transcript_record(
        self,
        item: WorkItem,
        ep: Episode,
        records: dict,
        *,
        ref_uid: str,
    ) -> None:
        """Coalesce a successful transcript's record into the pending batch instead of pushing it
        remotely right away (GH#1019). ``save_records`` still runs immediately — it only touches
        the local ``state_dir`` — so a crash before the next flush loses nothing durable: the
        transcript artifact is already on canonical storage and a later run's adoption path
        re-queues (and eventually flushes) the same record."""
        records[item.episode_uid] = episode_to_record(ep)
        self._save_queued_records(item.source_key, records)
        self._pending_transcript_records.setdefault(item.source_key, {})[item.episode_uid] = (
            records[item.episode_uid]
        )
        if self._pending_transcript_since is None:
            self._pending_transcript_since = time.monotonic()
        pending_count = sum(len(uids) for uids in self._pending_transcript_records.values())
        elapsed = time.monotonic() - self._pending_transcript_since
        if pending_count >= self._batch_max_items() or elapsed >= self._batch_max_seconds():
            self._flush_pending_transcripts(ref_uid=ref_uid)

    def _flush_pending_transcripts(
        self, *, ref_uid: str | None = None, raise_on_transient: bool = True
    ) -> None:
        """Commit every batched transcript record in one push_records_merged() call — one
        fetch+merge+put per *source*, not per episode. Left un-cleared on failure so the next queue
        (or the end-of-run flush in ``run()``) retries the same records; the merge is idempotent."""
        if not self._pending_transcript_records:
            return
        source_keys = sorted(self._pending_transcript_records)
        owned_uids = {sk: frozenset(uids) for sk, uids in self._pending_transcript_records.items()}
        record_count = sum(len(uids) for uids in owned_uids.values())
        # Real measured payload size/duration, not an estimate — review/18 §4.8's cost analysis was
        # worked from one archived run_summary.json snapshot; this gives a future revisit (or a
        # decision to reopen Option A) real production numbers instead of a back-of-envelope guess.
        payload_bytes = len(json.dumps(self._pending_transcript_records).encode())
        started = time.monotonic()
        try:
            pushed = push_records_merged(
                self.storage,
                self.state_dir,
                source_keys,
                protected_blocks=protected_blocks_for_lane(self._record_lane),
                lane=self._record_lane,
                owned_uids=owned_uids,
                raise_on_transient=raise_on_transient,
            )
        finally:
            for source_key in source_keys:
                self._invalidate_selection_cache(source_key)
            elapsed = time.monotonic() - started
            print(
                f"[{self.config.backend}-worker] transcript-batch-flush "
                f"sources={len(source_keys)} records={record_count} "
                f"payload_bytes={payload_bytes} elapsed_s={elapsed:.2f}",
                flush=True,
            )
        if pushed != len(source_keys) and unsaved_record_sources(self.state_dir, source_keys):
            where = f" for {ref_uid}" if ref_uid else ""
            # Not the episode's fault: the claim is handed back, never settled failed.
            raise TransientStateSyncError(f"failed to flush batched transcript records{where}")
        flushed = [(sk, uid) for sk, uids in owned_uids.items() for uid in uids]
        self._pending_transcript_records = {}
        self._pending_transcript_since = None
        # Record durable, but do NOT settle the lease here: the reaper is what recovers a dead
        # worker's budget reservation, and a `done` lease is invisible to it. Ordering is
        # records → budget → lease (see ``_settle_claims_done``).
        self._pending_lease_settles.extend(flushed)

    def _reserve_budget(self, owner: str, **request: Any) -> bool:
        return reserve_if_available(self.storage, owner, self.config.backend, **request)

    def _settle_reservations(self, settlements: list[dict[str, Any]]) -> None:
        for row in settlements:
            row = dict(row)
            settle_reservation(self.storage, row.pop("owner"), self.config.backend, **row)

    def _settle_claims_done(self) -> None:
        """Settle every claim whose record push landed — only once the budget has been settled.

        ``run()`` calls this after its per-claim ``settle_reservation`` loop. That order matters:
        the reaper returns a dead worker's reservation when it reaps a *``leased``* lease, so a
        worker killed between the flush and its budget settlement would strand the reservation in
        ``max_inflight`` for the rest of the cycle if the lease were already ``done``. Settling
        last keeps both recoverable — a kill before this point leaves a ``leased`` lease over a
        durable record, so the reaper requeues the item and the next run adopts it (idempotent)
        rather than losing in-flight capacity.
        """
        pending, self._pending_lease_settles = self._pending_lease_settles, []
        for pushed_key, uid in pending:
            self._settle_claim_lease(pushed_key, uid)

    def _settle_claim_lease(self, source_key: str, uid: str) -> None:
        """Settle a claimed item's lease ``done`` once its transcript record is durably pushed.

        Completion has two halves — the content-addressed artifact and the record block that points
        at it — and only the second one is durable proof for the queue, which is rebuilt from the
        records. Settling ``done`` at inference success instead (or inferring it from a visible
        artifact while the record still queues the item) is what left finished episodes behind
        terminal leases their own queue could never reopen. So the settle rides the batch flush.

        Best-effort: a failed settle leaves the lease ``leased``, it expires, and the reaper hands
        the item back for adoption — never lost. ``suppress`` stays off because the record itself
        removes the item from the queue, so there is no later refused probe to amortize, and a
        ``done`` entry is precisely what would hide a route-driven requeue at the same recipe.
        """
        owner = self._claim_owner_by_uid.pop((source_key, uid), None)
        if not owner or not getattr(self.storage, "cas_capable", False):
            return
        try:
            work_leases.release(
                self.storage,
                self._lease_sk(source_key),
                uid,
                owner=owner,
                state="done",
                update_index=True,
            )
        except Exception as exc:  # noqa: BLE001 — the reaper is this item's backstop
            print(
                f"[{self.config.backend}-worker] lease settle failed for {source_key}/{uid}: {exc}",
                flush=True,
            )

    def _run_align_item(
        self,
        item: WorkItem,
        tracker: ResourceTracker,
        *,
        persist_results: bool = True,
    ) -> bool:
        """Align provider wording and persist a provider-derived word-timed artifact."""
        city, ep, records = self._episode_for(item)
        registry = ep.provider_transcript or {}
        provider = next(
            (
                entry
                for entry in (registry.get("candidate"), registry.get("known_good"))
                if isinstance(entry, dict)
                and entry.get("key")
                and entry.get("format") in {"txt", "vtt", "srt"}
            ),
            None,
        )
        if provider is None:
            provider = self._fetch_provider_source(item, ep)
        if not ep.hosted_audio_url:
            raise RuntimeError(f"{item.source_key}/{item.episode_uid} has no hosted audio")

        with tempfile.TemporaryDirectory() as td:
            source_path = Path(td) / "provider-transcript"
            if not self.storage.get_file(provider["key"], source_path):
                raise RuntimeError(f"missing provider source {provider['key']}")
            content = source_path.read_bytes()
            if persist_results and self._adopt_native_provider_vtt(
                item,
                ep,
                records,
                provider,
                content,
                source_path.parent,
            ):
                return False
            text, timed_segments = _provider_alignment_inputs(
                ep, content, str(provider.get("format") or "txt")
            )
            if not text:
                raise RuntimeError(f"empty provider source {provider['key']}")
            text_hash = _alignment_input_hash(text, timed_segments)
            align_inputs = {
                **provider,
                "text_hash": text_hash,
                "model": city.asr_alignment_model,
            }
            align_spec = _provider_align_spec_hash(ep, align_inputs)
            uid = ep.uid or ep.guid
            vtt_key = _provider_align_object_key(item.source_key, uid, align_spec)
            words_key = _provider_align_words_object_key(item.source_key, uid, align_spec)

            if self.storage.exists(vtt_key) and _valid_storage_word_sidecar(
                self.storage, words_key
            ):
                adopted = True
            else:
                adopted = False
                audio_path = Path(td) / "audio.m4a"
                _download_audio_file(ep.hosted_audio_url, audio_path)
                tracker.record("after-audio-download")
                try:
                    artifacts = self._align_provider_text(
                        item,
                        city,
                        ep,
                        audio_path,
                        text,
                        align_spec,
                        tracker,
                        timed_segments=timed_segments,
                    )
                    if not has_valid_timed_words(artifacts.words):
                        raise AlignmentQualityError("alignment produced no valid timed words")
                except AlignmentQualityError as exc:
                    if persist_results:
                        _mark_provider_align_ineligible(
                            ep, align_spec, "alignment-window-or-coverage"
                        )
                        self._queue_transcript_record(item, ep, records, ref_uid=uid)
                    _note_oversized_alignment_section(self.config.backend, exc)
                    print(
                        f"[{self.config.backend}-worker] provider-align ineligible "
                        f"{item.source_key}/{item.episode_uid}: {exc}",
                        flush=True,
                    )
                    return False
                if not persist_results:
                    return False
                vtt_path = Path(td) / "provider-align.vtt"
                words_path = Path(td) / "provider-align.words.json"
                vtt_path.write_bytes(artifacts.vtt)
                words_path.write_bytes(artifacts.words)
                self.storage.put_file(vtt_key, vtt_path, TRANSCRIPT_MIME["vtt"])
                self.storage.put_file(words_key, words_path, "application/json")

            if not persist_results:
                return adopted
            vtt_url = self.storage.public_url(vtt_key)
            words_url = self.storage.public_url(words_key)
            known = dict(provider)
            known.update(
                {
                    "aligned_key": vtt_key,
                    "aligned_url": vtt_url,
                    "aligned_words_key": words_key,
                    "aligned_words_url": words_url,
                    "align_spec_hash": align_spec,
                    "align_pipeline_version": PROVIDER_ALIGN_PIPELINE_VERSION,
                    "status": "known_good",
                }
            )
            _provider_transcript_set_known_good(ep, known)
            ep.transcript_key = vtt_key
            ep.transcript_hosted_url = vtt_url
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
            self._clear_media_decode_quarantine(ep)
            self._queue_transcript_record(item, ep, records, ref_uid=uid)
            return adopted

    def _adopt_native_provider_vtt(
        self,
        item: WorkItem,
        ep: Episode,
        records: dict,
        provider: dict,
        content: bytes,
        work_dir: Path,
    ) -> bool:
        """Serve a provider VTT directly only when it supplies usable word timings.

        This mirrors ``TranscriptStage`` for the scheduled pull worker.  Cue-only VTT/SRT and
        text documents deliberately fall through to stable-ts alignment; downstream consumers
        require word boundaries, not merely cue boundaries.
        """
        if (
            provider.get("format") != "vtt"
            or not provider.get("word_timed")
            or (ep.timeline is not None and timeline_digest(ep.timeline, ep.sources))
        ):
            return False
        words = _provider_vtt_words_json(content, basis="served")
        spec = str(provider.get("spec_hash") or "")
        if words is None or not has_valid_timed_words(words) or not spec:
            return False
        uid = ep.uid or ep.guid
        words_key = _provider_native_words_object_key(item.source_key, uid, spec)
        existed = _valid_storage_word_sidecar(self.storage, words_key)
        if not existed:
            words_path = work_dir / "provider-native.words.json"
            words_path.write_bytes(words)
            self.storage.put_file(words_key, words_path, "application/json")
        known = dict(provider)
        known.update(
            {
                "word_timed": True,
                "native_key": provider["key"],
                "native_url": self.storage.public_url(provider["key"]),
                "words_key": words_key,
                "words_url": self.storage.public_url(words_key),
                "status": "known_good",
            }
        )
        _provider_transcript_set_known_good(ep, known)
        ep.transcript_key = provider["key"]
        ep.transcript_hosted_url = self.storage.public_url(provider["key"])
        ep.transcript_words_key = words_key
        ep.transcript_words_url = self.storage.public_url(words_key)
        ep.transcript_spec_hash = spec
        ep.transcript_pipeline_version = f"provider-native:{PROVIDER_NATIVE_PIPELINE_VERSION}"
        ep.transcript_format = "vtt"
        ep.transcript_basis = "served"
        ep.transcript_synced = True
        ep.transcript_text_source = "provider"
        ep.transcript_timing_source = "provider"
        ep.transcript_selection = "provider-native"
        _reset_asr_timeout_backoff(ep)
        self._clear_media_decode_quarantine(ep)
        self._queue_transcript_record(item, ep, records, ref_uid=uid)
        return True

    def _fetch_provider_source(self, item: WorkItem, ep: Episode) -> dict:
        """Fetch a linked provider document before aligning it on the GitHub runner.

        Discovery records retain the provider URL before a transcript worker has ever touched the
        episode.  The align worker is therefore responsible for materializing that source on its
        first claim; later claims use the content-addressed registry object.
        """
        provider_url = (ep.links or {}).get("transcript")
        if not provider_url:
            raise RuntimeError(f"{item.source_key}/{item.episode_uid} has no provider source")
        validate_source_url(provider_url, resolve=True)
        with make_session() as sess:
            response = sess.get(provider_url, timeout=30)
        if response.status_code >= 400 or not response.content.strip():
            raise RuntimeError(
                f"provider transcript fetch failed status={response.status_code} "
                f"for {item.source_key}/{item.episode_uid}"
            )
        content = response.content
        fmt = _detect_format(content)
        spec = _provider_transcript_spec_hash(content)
        key = _provider_transcript_object_key(item.source_key, ep.uid or ep.guid, spec, fmt)
        if not self.storage.exists(key):
            with tempfile.TemporaryDirectory() as td:
                source_path = Path(td) / f"provider.{fmt}"
                source_path.write_bytes(content)
                self.storage.put_file(key, source_path, TRANSCRIPT_MIME.get(fmt, "text/plain"))
        artifact = _provider_transcript_artifact(
            source_url=provider_url,
            key=key,
            hosted_url=self.storage.public_url(key),
            spec=spec,
            fmt=fmt,
            synced=fmt in {"vtt", "srt"},
            word_timed=fmt == "vtt" and _has_word_timing_vtt(content),
            now=datetime.now(UTC).isoformat(),
            status="candidate",
        )
        _provider_transcript_promote_candidate(ep, artifact)
        return artifact

    def _align_provider_text(
        self,
        item: WorkItem,
        city: City,
        ep: Episode,
        audio_path: Path,
        text: str,
        align_spec: str,
        tracker: ResourceTracker,
        *,
        timed_segments: list[dict] | None = None,
    ):
        """Run provider-wording alignment; the internal worker overrides the deadline policy."""
        job = InferenceJob(
            task="align",
            inputs={
                "audio_path": audio_path,
                "text": text,
                "model": city.asr_alignment_model,
                "language": city.asr_language or None,
                "compute_type": city.asr_compute_type,
                "cpu_threads": self.config.cpu_threads,
                "timed_segments": timed_segments,
            },
            recipe_hash=align_spec,
        )
        tracker.record("before-asr")
        started = time.monotonic()
        align_kwargs = {"timed_segments": timed_segments} if timed_segments else {}
        if hasattr(self, "local_backend"):
            artifacts = self.local_backend.run_inference(job).output
        else:
            from citypods import asr as asr_mod

            artifacts = asr_mod.align(
                audio_path,
                text,
                city.asr_alignment_model,
                city.asr_language or None,
                self.config.cpu_threads,
                city.asr_compute_type,
                **align_kwargs,
            )
        tracker.record("after-asr")
        self._log_alignment_speed(item, ep, started)
        return artifacts

    def _run_transcribe_item(
        self,
        item: WorkItem,
        tracker: ResourceTracker,
        *,
        model_num_workers: int = 1,
        persist_results: bool = True,
        allow_adopt: bool = True,
    ) -> bool:
        """Transcribe *item*, or adopt existing artifacts if they are already in storage.
        Returns True when the item was adopted (no fresh transcription happened)."""
        city, ep, records = self._episode_for(item)
        if not ep.hosted_audio_url:
            raise RuntimeError(f"{item.source_key}/{item.episode_uid} has no hosted audio")

        recipe = _asr_recipe_hash(city, ep, None)
        uid = ep.uid or ep.guid
        asr_key = _asr_object_key(item.source_key, uid, recipe)
        words_key = _asr_words_object_key(item.source_key, uid, recipe)
        comparison = item.work_class == "transcript-asr-comparison"
        adopted = (
            allow_adopt
            and self.storage.exists(asr_key)
            and _valid_storage_word_sidecar(self.storage, words_key)
        )
        if adopted:
            print(
                f"[external-worker] adopted {item.source_key}/{item.episode_uid} "
                "(artifacts already present, no transcription)",
                flush=True,
            )
            if comparison:
                self._store_asr_comparison(ep, asr_key, words_key, recipe)
            else:
                _adopt_asr_keys(ep, self.storage, asr_key, words_key, recipe)
            _reset_asr_timeout_backoff(ep)
            self._clear_media_decode_quarantine(ep)
        else:
            with tempfile.TemporaryDirectory() as td:
                audio_path = Path(td) / "audio.m4a"
                _download_audio_file(ep.hosted_audio_url, audio_path)
                tracker.record("after-audio-download")
                artifacts = self._transcribe_fresh(
                    item,
                    city,
                    ep,
                    audio_path,
                    tracker,
                    model_num_workers=model_num_workers,
                )
                if not has_valid_timed_words(artifacts.words):
                    if is_valid_empty_word_sidecar(artifacts.words):
                        if persist_results:
                            self._quarantine_media_decode(
                                item,
                                ValueError("ASR returned valid empty word sidecar (no speech)"),
                                error="no-speech",
                            )
                        raise ClaimDeferred("no-speech")
                    raise ClaimDeferred("invalid-word-sidecar")
                if not persist_results:
                    return False
                vtt_path = Path(td) / "transcript.vtt"
                vtt_path.write_bytes(artifacts.vtt)
                words_path = Path(td) / "transcript.words.json"
                words_path.write_bytes(artifacts.words)
                self.storage.put_file(asr_key, vtt_path, TRANSCRIPT_MIME["vtt"])
                self.storage.put_file(words_key, words_path, "application/json")
                _reset_asr_timeout_backoff(ep)
                self._clear_media_decode_quarantine(ep)
                if comparison:
                    self._store_asr_comparison(ep, asr_key, words_key, recipe, artifacts=artifacts)
                else:
                    _adopt_asr_keys(ep, self.storage, asr_key, words_key, recipe)
                tracker.record("after-artifact-upload")

        if not persist_results:
            return adopted

        # Durably persist the owned transcript block back to canonical storage. This MUST run for
        # both fresh transcriptions and adoptions: the local ``save_records`` above only touches
        # the ephemeral worker filesystem, which is discarded when the Modal/Beam function exits.
        # Without this push the artifact lands in object storage but the record silently loses its
        # ``transcript`` block (GH#833 symptom), so the item looks un-transcribed to later runs.
        # GH#1019: queued into the run's batch rather than pushed immediately — ``run()`` flushes
        # whatever remains at end of run, so this still lands durably even for a batch of one.
        self._queue_transcript_record(item, ep, records, ref_uid=uid)
        return adopted

    def _store_asr_comparison(
        self,
        ep: Episode,
        asr_key: str,
        words_key: str,
        recipe: str,
        *,
        artifacts=None,
    ) -> None:
        """Record a complete ASR rendition without changing the served provider route."""
        ep.transcript_asr_comparison = {
            "key": asr_key,
            "url": self.storage.public_url(asr_key),
            "words_key": words_key,
            "words_url": self.storage.public_url(words_key),
            "spec_hash": recipe,
            "pipeline_version": ASR_PIPELINE_VERSION,
            "format": "vtt",
            "basis": "served",
            "synced": True,
            "completed_at": datetime.now(UTC).isoformat(),
            "acoustic_coverage": getattr(artifacts, "coverage", None),
            "word_logprob_mean": getattr(artifacts, "word_logprob_mean", None),
            "word_logprob_p10": getattr(artifacts, "word_logprob_p10", None),
        }

    def _persist_telemetry(self, sample: dict[str, Any]) -> bool:
        return append_worker_telemetry(self.storage, sample)

    def _append_telemetry_sample(
        self,
        *,
        item: WorkItem,
        metadata: dict[str, Any],
        tracker: ResourceTracker,
        outcome: str,
        started_at: str,
        elapsed_seconds: float,
        owner: str | None = None,
    ) -> None:
        sample = {
            "backend": self.config.backend,
            "owner": owner or self.config.owner,
            "work_class": self.config.work_class,
            "source_key": item.source_key,
            "episode_uid": item.episode_uid,
            "outcome": outcome,
            "started_at": started_at,
            "finished_at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": round(max(0.0, elapsed_seconds), 3),
            "duration_hours": metadata.get("duration_hours"),
            "duration_bucket": _duration_bucket_hours(metadata.get("duration_hours")),
            "model": metadata.get("model"),
            "compute_type": metadata.get("compute_type"),
            "device": self.config.device,
            "gpu_type": os.environ.get("CITYPODS_WORKER_GPU_TYPE"),
            "canary_mode": metadata.get("canary_mode"),
            "characterization_concurrency": metadata.get("characterization_concurrency"),
            "model_num_workers": metadata.get("model_num_workers"),
            "budget_dollars_estimate": round(self._estimate_gpu_seconds(item), 6),
            "budget_units_estimate": round(self._estimate_gpu_seconds(item), 6),
            "runtime_seconds_estimate": round(
                self._estimate_runtime_seconds(item, metadata=metadata), 3
            ),
            "peak_rss_bytes": tracker.peak_rss_bytes,
            "peak_gpu_vram_used_bytes": tracker.peak_gpu_vram_used_bytes,
            "gpu_vram_total_bytes": tracker.gpu_vram_total_bytes,
        }
        try:
            if not self._persist_telemetry(sample):
                print(
                    "[external-worker] telemetry not persisted "
                    "(non-CAS backend or CAS retries exhausted)",
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 - telemetry must not break completed work
            print(f"[external-worker] telemetry warning: {exc}", flush=True)


class InternalTranscribeWorker(ExternalTranscribeWorker):
    """GitHub Actions pull worker with local-only admission and a killable per-item backstop."""

    def __init__(
        self,
        *,
        timing: InternalJobTiming,
        local_backend: ProcessLocalBackend,
        stop_requested: Callable[[], bool] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.timing = timing
        self.local_backend = local_backend
        self.stop_requested = stop_requested
        self._rates: dict[str, float] = {}
        self.max_duration_hours = max(
            0.0,
            float((self.site_config.get("defaults") or {}).get("asr_local_max_duration_hours", 4)),
        )

    def close(self) -> None:
        # Scan exhaustion is an ordinary run boundary, so a partial success/adoption batch must
        # be published even when no later claim reaches the normal size/age flush threshold.
        try:
            self._flush_pending_transcripts(raise_on_transient=False)
            self._settle_claims_done()
        except Exception as exc:  # noqa: BLE001 - preserve the claim outcome, like external run()
            print(
                f"[{self.config.backend}-worker] warning: end-of-run transcript batch "
                f"flush failed: {exc}",
                flush=True,
            )
        finally:
            self.local_backend.close()

    def _scan_limit(self) -> int:
        if self.config.max_scan is not None:
            return self.config.max_scan
        return _DEFAULT_INTERNAL_MAX_SCAN

    def _skip_limit(self) -> int | None:
        # Refusals get their own ceiling instead of retiring this worker's claim budget, so a
        # dense terminal-lease block cannot end a deadline-bounded run with zero claims. Scaling
        # with ``_scan_limit()`` keeps the R2 read envelope tied to the configured budget (and
        # preserves 0 as the documented no-probe setting) rather than fixing it at a constant.
        # ``_ordered``'s rotation stride stays window-sized, so a worker that keeps going past its
        # own window re-reads up to the allowance's worth of the next slots' candidates. That is
        # deliberate: coverage only improves, and the duplicate reads are already inside the bound
        # above. Making the stride match the full allowance instead would change the documented
        # adjacent-window coverage contract for every internal worker.
        return _INTERNAL_SKIP_ALLOWANCE_FACTOR * self._scan_limit()

    def _ordered(self, items: list[WorkItem]) -> list[WorkItem]:
        # Consecutive Actions runs advance one full scan window. Slots take adjacent windows,
        # giving eventual full coverage for a stable queue, worker count, and scan budget.
        # Local/external callers retain the existing owner-derived rotation.
        run_number = os.environ.get("GITHUB_RUN_NUMBER")
        if run_number is None:
            return super()._ordered(items)
        try:
            run_index = int(run_number)
            slot = int(os.environ.get("CITYPODS_INTERNAL_WORKER_SLOT", "0"))
            workers = int(os.environ.get("CITYPODS_INTERNAL_WORKER_COUNT", "1"))
        except ValueError:
            return super()._ordered(items)
        if run_index < 0 or workers <= 0 or not 0 <= slot < workers:
            return super()._ordered(items)
        return work_leases.ordered_candidates(
            items, self.config.owner, offset=(run_index * workers + slot) * self._scan_limit()
        )

    def _other_duration_candidates(self) -> list[WorkItem]:
        return []  # the internal worker has no duration preference, only a hard ceiling

    def _refresh_candidates(self) -> list[WorkItem]:
        return [
            wi
            for wi in super()._refresh_candidates()
            if wi.duration_hours > 0
            and (self.max_duration_hours <= 0 or wi.duration_hours <= self.max_duration_hours)
        ]

    def _base_candidates(self) -> list[WorkItem]:
        candidates = super()._base_candidates()
        eligible = [
            wi
            for wi in candidates
            if wi.duration_hours > 0
            and (self.max_duration_hours <= 0 or wi.duration_hours <= self.max_duration_hours)
        ]
        eligible.sort(
            key=lambda wi: (
                wi.duration_hours,
                -(wi.published.timestamp()) if wi.published else 0,
            )
        )
        return eligible

    def _admit_claim(
        self,
        item: WorkItem,
        *,
        metadata: dict[str, Any],
        estimated_runtime_seconds: float,
    ) -> tuple[bool, str | None]:
        admitted, reason = super()._admit_claim(
            item, metadata=metadata, estimated_runtime_seconds=estimated_runtime_seconds
        )
        if not admitted:
            return admitted, reason
        duration_hours = float(metadata.get("duration_hours") or 0.0)
        if duration_hours <= 0:
            return False, "unknown-duration"
        if self.max_duration_hours > 0 and duration_hours > self.max_duration_hours:
            return False, "local-duration-cap"
        fits, remaining = self.timing.estimated_fits_backstop(estimated_runtime_seconds)
        if not fits:
            remaining_label = (
                f"{remaining:.0f}s" if isinstance(remaining, (int, float)) else "unknown"
            )
            return (
                False,
                f"insufficient-backstop estimate={estimated_runtime_seconds:.0f}s "
                f"remaining={remaining_label}",
            )
        return True, None

    def _runtime_seconds_per_audio_second(
        self, item: WorkItem, metadata: dict[str, Any] | None = None
    ) -> float:
        """The learned rate, read once between finished claims: admission now runs before the
        lease probe, so without this every refused probe would also read the ledger."""
        metadata = metadata or self._telemetry_metadata(item)
        key = self._runtime_estimate_key(item, metadata)
        if key not in self._rates:
            self._rates[key] = super()._runtime_seconds_per_audio_second(item, metadata)
        return self._rates[key]

    def _admission_estimate(
        self, item: WorkItem, *, planned_claim_count: int, metadata: dict[str, Any]
    ) -> float | None:
        remaining = self.timing.remaining_admission_seconds()
        if remaining is not None and remaining <= 0:
            return 0.0  # refused whatever the estimate
        return self._estimate_runtime_seconds(
            item, planned_claim_count=planned_claim_count, metadata=metadata
        )

    def _after_claim(self, claim: CompletedClaim) -> None:
        if claim.outcome != "success" or claim.adopted:
            return
        self._rates.clear()  # this claim's observation changes the learned rate
        audio_seconds = self._audio_seconds(claim.item, claim.metadata)
        if audio_seconds <= 0 or claim.actual_runtime_seconds <= 0:
            return
        try:
            observe_runtime_estimate(
                self.storage,
                self._runtime_estimate_key(claim.item, claim.metadata),
                audio_seconds=audio_seconds,
                actual_runtime_seconds=claim.actual_runtime_seconds,
                estimated_runtime_seconds=claim.estimated_runtime_seconds,
                default_seconds_per_audio_second=max(
                    0.0, self.config.estimated_runtime_seconds_per_audio_second
                ),
            )
        except (CASConflict, StorageReadUnavailable) as exc:
            # A learned estimate only: the claim's output is already stored, so losing one
            # observation must not fail the run and strand the claims still queued.
            print(
                f"::warning::[{self.config.backend}-worker] runtime estimate not recorded: {exc}",
                flush=True,
            )

    def _run_with_retry(self, item: WorkItem, tracker: ResourceTracker, *, owner: str) -> bool:
        try:
            return self._run_with_renewal(item, tracker, owner=owner)
        except StorageReadUnavailable as exc:
            print(
                f"[{self.config.backend}-worker] deferred "
                f"{item.source_key}/{item.episode_uid}: transient storage read: {exc}",
                flush=True,
            )
            raise ClaimDeferred("transient-storage-read") from exc
        except TransientStateSyncError as exc:
            print(
                f"[{self.config.backend}-worker] deferred "
                f"{item.source_key}/{item.episode_uid}: transient state sync: {exc}",
                flush=True,
            )
            raise ClaimDeferred("transient-state-sync") from exc
        except Exception as exc:
            if _is_rate_limited_error(exc):
                raise ClaimDeferred("rate-limited") from exc
            if _is_audio_unavailable_error(exc):
                raise ClaimDeferred("audio-unavailable") from exc
            if _is_deterministic_media_decode_error(exc):
                self._quarantine_media_decode(item, exc)
                raise ClaimDeferred("media-decode") from exc
            raise

    def _transcribe_fresh(
        self,
        item: WorkItem,
        city: City,
        ep: Episode,
        audio_path: Path,
        tracker: ResourceTracker,
        *,
        model_num_workers: int = 1,
    ):
        del model_num_workers
        return self._run_local_inference_with_timeout(
            item,
            ep,
            InferenceJob(
                task="transcribe",
                inputs={
                    "audio_path": audio_path,
                    "model": city.asr_model,
                    "language": city.asr_language or None,
                    "compute_type": city.asr_compute_type,
                    "beam_size": city.asr_beam_size,
                    "initial_prompt": None,
                    "vocabulary": self._vocabulary(item, ep),
                    "cpu_threads": self.config.cpu_threads,
                },
                recipe_hash=_asr_recipe_hash(city, ep, None),
            ),
            tracker,
        )

    def _align_provider_text(
        self,
        item: WorkItem,
        city: City,
        ep: Episode,
        audio_path: Path,
        text: str,
        align_spec: str,
        tracker: ResourceTracker,
        *,
        timed_segments: list[dict] | None = None,
    ):
        return self._run_local_inference_with_timeout(
            item,
            ep,
            InferenceJob(
                task="align",
                inputs={
                    "audio_path": audio_path,
                    "text": text,
                    "model": city.asr_alignment_model,
                    "language": city.asr_language or None,
                    "compute_type": city.asr_compute_type,
                    "cpu_threads": self.config.cpu_threads,
                    "timed_segments": timed_segments,
                },
                recipe_hash=align_spec,
            ),
            tracker,
        )

    def _run_local_inference_with_timeout(
        self,
        item: WorkItem,
        ep: Episode,
        job: InferenceJob,
        tracker: ResourceTracker,
    ):
        duration_hours, _source = episode_duration_hours(ep)
        timeout_s = self.timing.per_item_timeout_seconds(duration_hours)
        if timeout_s is not None and timeout_s <= 0:
            raise ClaimDeferred("backstop-spent")
        result: list[Any] = []
        errors: list[BaseException] = []

        def _infer() -> None:
            try:
                tracker.record("before-asr")
                result.append(self.local_backend.run_inference(job).output)
                tracker.record("after-asr")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        inference_started = time.monotonic()
        thread = threading.Thread(
            target=_infer,
            name=f"citypods-internal-asr-{item.episode_uid[:8]}",
            daemon=True,
        )
        thread.start()
        timeout_at = time.monotonic() + timeout_s if timeout_s is not None else None
        while thread.is_alive():
            if timeout_at is not None and time.monotonic() >= timeout_at:
                self.local_backend.terminate_active()
                thread.join(timeout=10)
                self._record_timeout_backoff(item)
                raise ClaimDeferred("timeout")
            if self.stop_requested is not None and self.stop_requested():
                self.local_backend.terminate_active()
                thread.join(timeout=10)
                raise ClaimDeferred("stop-requested")
            time.sleep(0.1)
        if errors:
            exc = errors[0]
            if isinstance(exc, InferenceProcessTerminated):
                raise ClaimDeferred("local-worker-terminated") from exc
            raise exc
        if job.task == "align":
            self._log_alignment_speed(item, ep, inference_started)
        return result[0]

    def _record_timeout_backoff(self, item: WorkItem) -> None:
        city, ep, records = self._episode_for(item)
        del city
        _record_asr_timeout(ep)
        try:
            self._push_owned_transcript_record(item, ep, records, ref_uid=ep.uid or ep.guid)
        except Exception as exc:  # noqa: BLE001 - best-effort bookkeeping, not the retry decision
            # A push failure here (e.g. a transient remote-read hiccup) must not turn into an
            # uncaught exception that escapes past the caller's `raise ClaimDeferred("timeout")`
            # below — that would land in _run_claim_loop's generic except-Exception branch, which
            # settles the lease terminally `failed` instead of the retryable requeue this is
            # supposed to be. The backoff counter simply stays unrecorded for this attempt.
            print(
                f"[github-actions-worker] warning: failed to push timeout backoff for "
                f"{item.source_key}/{item.episode_uid}: {exc}",
                flush=True,
            )


def _release_memory() -> None:
    """Give freed memory back to the system. Loading and compiling a model leaves several GB of
    it: unreachable objects in cycles, and pages the C allocator keeps for later."""
    gc.collect()
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError, TypeError):
        pass  # not glibc


def _warm_in_background(engine: Any, cities: list[City], backend: str) -> None:
    """Load and compile a model that takes minutes while the project state downloads."""
    warm = getattr(engine, "warm", None)
    if warm is None:
        return

    def run() -> None:
        started = time.monotonic()
        try:
            warm(cities)
        except Exception as exc:  # noqa: BLE001 - the first recording loads it and reports why
            print(f"[{backend}-worker] warm-up failed: {exc}", flush=True)
        else:
            print(f"[{backend}-worker] warm_s={time.monotonic() - started:.1f}", flush=True)
        _release_memory()

    threading.Thread(target=run, name="citypods-warm", daemon=True).start()


def run_worker(
    *,
    backend: str,
    site_config_path: str = "config/site_config.yml",
    config_dir: str = "config",
    output_dir: str = "docs",
    base_url: str | None = None,
    worker_config: ExternalWorkerConfig | None = None,
) -> dict[str, Any]:
    site_config = load_site_config(site_config_path)
    base_url = base_url or site_config.get("base_url", "")
    output = Path(output_dir)
    storage = make_storage(site_config, base_url, output)
    if storage is None:
        raise RuntimeError("external worker requires configured routing storage")
    if not getattr(storage, "cas_capable", False):
        raise RuntimeError("external worker requires CAS-capable routing storage for work leases")

    work_class = (
        worker_config.work_class
        if worker_config
        else os.environ.get("CITYPODS_WORKER_WORK_CLASS", "transcript-asr")
    )
    private_storage = None
    if work_class == "transcript-diarize":
        from citypods.storage import private_b2_from_env

        # A diarize worker writes engine artifacts to the private bucket, record commits
        # (``state/``) to the public one and leases to coordination: probe all three.
        private_storage = private_b2_from_env()
        for target in (storage, getattr(storage, "coordination", None), private_storage):
            if target is not None:
                preflight_storage_write(target, backend)
    else:
        preflight_storage_write(storage, backend)
    cfg = worker_config or config_from_env(backend, site_config=site_config)
    asr_engine = os.environ.get("CITYPODS_ASR_ENGINE", "")
    if asr_engine not in ("", "faster-whisper", "tpu-jax"):
        raise ValueError(f"unknown CITYPODS_ASR_ENGINE {asr_engine!r}")
    cities = load_city_configs(config_dir, site_config.get("defaults", {}))
    state_dir = resolve_state_dir(site_config, output)
    engine: Any = None
    if cfg.work_class == "transcript-diarize":
        from citypods.compute.diarize_worker import ExternalDiarizeWorker, engine_from_env

        engine = engine_from_env()
    elif asr_engine == "tpu-jax":
        from citypods.compute.tpu_asr import TpuAsrEngine
        from citypods.compute.tpu_asr_worker import ExternalTpuAsrWorker

        engine = TpuAsrEngine()
    _warm_in_background(engine, cities, backend)
    pull_state(storage, state_dir)
    if cfg.work_class == "transcript-diarize":
        worker: ExternalTranscribeWorker = ExternalDiarizeWorker(
            config=cfg,
            site_config=site_config,
            cities=cities,
            state_dir=state_dir,
            storage=storage,
            engine=engine,
            private_storage=private_storage,
        )
    elif asr_engine == "tpu-jax":
        worker = ExternalTpuAsrWorker(
            config=cfg,
            site_config=site_config,
            cities=cities,
            state_dir=state_dir,
            storage=storage,
            engine=engine,
        )
    else:
        worker = ExternalTranscribeWorker(
            config=cfg,
            site_config=site_config,
            cities=cities,
            state_dir=state_dir,
            storage=storage,
        )
    summary = worker.run().to_dict()
    summary["finished_at"] = datetime.now(UTC).isoformat()
    return summary


def run_internal_worker(
    *,
    owner: str | None = None,
    max_claims: int | None = None,
    max_scan: int | None = None,
    site_config_path: str = "config/site_config.yml",
    config_dir: str = "config",
    output_dir: str = "docs",
    base_url: str | None = None,
) -> dict[str, Any]:
    from citypods.run import StopSignal, _newer_run_queued, interrupt_requested

    site_config = load_site_config(site_config_path)
    defaults = site_config.get("defaults") or {}
    base_url = base_url or site_config.get("base_url", "")
    output = Path(output_dir)
    storage = make_storage(site_config, base_url, output)
    if storage is None:
        raise RuntimeError("internal worker requires configured routing storage")
    if not getattr(storage, "cas_capable", False):
        raise RuntimeError("internal worker requires CAS-capable routing storage for work leases")

    cities = load_city_configs(config_dir, defaults)
    state_dir = resolve_state_dir(site_config, output)
    pull_state(storage, state_dir)
    run_id = os.environ.get("GITHUB_RUN_ID") or "local"
    slot = os.environ.get("CITYPODS_INTERNAL_WORKER_SLOT") or "0"
    work_class = os.environ.get("CITYPODS_WORKER_WORK_CLASS", "transcript-asr")
    if work_class not in SUPPORTED_WORK_CLASSES:
        raise ValueError(f"unsupported internal worker class: {work_class!r}")
    policy = backend_policy(site_config, "github-actions", work_class=work_class)
    cfg = ExternalWorkerConfig(
        backend="github-actions",
        owner=(
            owner
            or os.environ.get("CITYPODS_WORKER_OWNER")
            or f"github-actions:{run_id}:{work_class}:{slot}"
        ),
        max_claims=max_claims if max_claims is not None else sys.maxsize,
        max_scan=(
            max_scan
            if max_scan is not None
            else _int_env(
                "CITYPODS_WORKER_MAX_SCAN",
                policy.dispatch.max_scan
                if policy.dispatch.max_scan is not None
                else _DEFAULT_INTERNAL_MAX_SCAN,
            )
        ),
        lease_ttl_seconds=_float_env("CITYPODS_WORKER_LEASE_TTL_SECONDS", 20 * 3600),
        work_class=work_class,
        estimated_runtime_seconds_per_audio_second=(
            policy.task.estimated_runtime_seconds_per_audio_second
        ),
        min_runtime_seconds=policy.task.min_runtime_seconds,
        fixed_runtime_seconds_per_run=policy.task.fixed_runtime_seconds_per_run,
        fixed_runtime_seconds_per_claim=policy.task.fixed_runtime_seconds_per_claim,
        device=os.environ.get("CITYPODS_WORKER_ASR_DEVICE", "cpu"),
        cpu_threads=_int_env("CITYPODS_WORKER_CPU_THREADS", 4),
    )
    start_cutoff_min = float(defaults.get("asr_start_cutoff_minutes", 285))
    backstop_min = float(defaults.get("asr_backstop_minutes", 350))
    handoff_min = float(defaults.get("asr_handoff_minutes", 300))
    handoff_reserve_min = float(defaults.get("asr_handoff_reserve_minutes", 10))
    now = time.monotonic()
    start_deadline = now + start_cutoff_min * 60 if start_cutoff_min > 0 else None
    backstop_deadline = now + backstop_min * 60 if backstop_min > 0 else None
    handoff_deadline = now + handoff_min * 60 if handoff_min > 0 else None
    safe_handoff_deadline = (
        handoff_deadline - 60 * max(0.0, handoff_reserve_min)
        if handoff_deadline is not None
        else None
    )
    # The reserve-adjusted handoff is the normal admission boundary.  Keep the legacy start
    # cutoff as a fallback for deployments that disable handoff scheduling, and the hard backstop
    # as the final fallback when both configured windows are unbounded.
    admission_deadline = safe_handoff_deadline or start_deadline or backstop_deadline
    admission_minutes = (
        handoff_min - max(0.0, handoff_reserve_min)
        if handoff_deadline is not None
        else start_cutoff_min
    )
    start_stop = StopSignal(deadline=admission_deadline, superseded=_newer_run_queued)
    # A queued successor closes admission through ``start_stop`` but must not terminate a healthy
    # claim already in native inference.  Only the explicit interrupt or the hard backstop may
    # stop active work; lease renewal continues while that claim drains.
    active_stop = StopSignal(deadline=backstop_deadline)
    worker = InternalTranscribeWorker(
        config=cfg,
        site_config=site_config,
        cities=cities,
        state_dir=state_dir,
        storage=storage,
        timing=InternalJobTiming(
            start_deadline=start_deadline,
            backstop_deadline=backstop_deadline,
            timeout_base_seconds=60 * float(defaults.get("asr_timeout_base_minutes", 15)),
            timeout_per_audio_hour_seconds=60
            * float(defaults.get("asr_timeout_per_audio_hour_minutes", 30)),
            timeout_safety_margin=float(defaults.get("asr_timeout_safety_margin", 1.2)),
            timeout_budget_reserve_seconds=60
            * float(defaults.get("asr_timeout_budget_reserve_minutes", 1)),
            handoff_deadline=handoff_deadline,
            handoff_reserve_seconds=60 * max(0.0, handoff_reserve_min),
        ),
        local_backend=ProcessLocalBackend(),
        stop_requested=lambda: interrupt_requested() or active_stop(),
    )
    print(
        f"budget: transcribe admission {admission_minutes:.0f}m, "
        f"handoff {handoff_min:.0f}m (reserve {handoff_reserve_min:.0f}m), "
        f"claim backstop {backstop_min:.0f}m, hard local duration cap "
        f"{float(defaults.get('asr_local_max_duration_hours', 4)):.1f}h",
        flush=True,
    )
    try:
        claim_summary, _claims = worker._run_claim_loop(
            worker._base_candidates(),
            max_worked=None if max_claims is None else max_claims,
            should_stop=start_stop,
            budget_policy=None,
            budget_cycle=None,
        )
    finally:
        worker.close()
    summary = {
        "backend": "github-actions",
        "owner": cfg.owner,
        "scanned": claim_summary.scanned,
        "claimed": claim_summary.claimed,
        "completed": claim_summary.completed,
        "adopted": claim_summary.adopted,
        "failed": claim_summary.failed,
        "deferred": claim_summary.deferred,
        "skipped": claim_summary.skipped,
        "suppressed": claim_summary.suppressed,
        "finished_at": datetime.now(UTC).isoformat(),
        "stopped": bool(start_stop and start_stop.fired_reason),
        "stop_reason": start_stop.fired_reason if start_stop else None,
    }
    return summary


def run_characterization_worker(
    *,
    backend: str,
    mode: str,
    claim_count: int,
    concurrency: int,
    source_keys: tuple[str, ...] = (),
    episode_uids: tuple[str, ...] = (),
    persist_results: bool = True,
    site_config_path: str = "config/site_config.yml",
    config_dir: str = "config",
    output_dir: str = "docs",
    base_url: str | None = None,
    worker_config: ExternalWorkerConfig | None = None,
) -> dict[str, Any]:
    if mode not in {"sequential", "concurrent"}:
        raise ValueError(f"unsupported characterization mode: {mode!r}")
    if claim_count <= 0:
        raise ValueError("claim_count must be positive")
    if concurrency <= 0:
        raise ValueError("concurrency must be positive")

    site_config = load_site_config(site_config_path)
    base_url = base_url or site_config.get("base_url", "")
    output = Path(output_dir)
    storage = make_storage(site_config, base_url, output)
    if storage is None:
        raise RuntimeError("external worker requires configured routing storage")
    if not getattr(storage, "cas_capable", False):
        raise RuntimeError("external worker requires CAS-capable routing storage for work leases")

    cfg = worker_config or config_from_env(backend, site_config=site_config)
    cities = load_city_configs(config_dir, site_config.get("defaults", {}))
    state_dir = resolve_state_dir(site_config, output)
    pull_state(storage, state_dir)
    worker = ExternalTranscribeWorker(
        config=cfg,
        site_config=site_config,
        cities=cities,
        state_dir=state_dir,
        storage=storage,
    )
    summary = _run_characterization(
        worker,
        mode=mode,
        claim_count=claim_count,
        concurrency=concurrency,
        source_keys=source_keys,
        episode_uids=episode_uids,
        persist_results=persist_results,
    )
    summary["finished_at"] = datetime.now(UTC).isoformat()
    return summary


def _run_characterization(
    worker: ExternalTranscribeWorker,
    *,
    mode: str,
    claim_count: int,
    concurrency: int,
    source_keys: tuple[str, ...],
    episode_uids: tuple[str, ...],
    persist_results: bool,
) -> dict[str, Any]:
    policy = worker._budget_policy()
    budget_cycle = worker._budget_cycle_key(policy)
    summary = ExternalWorkerSummary(backend=worker.config.backend, owner=worker.config.owner)
    summary.budget_cycle_key = budget_cycle
    summary.budget_unit_label = policy.budget.unit_label
    worker_tracker = worker._resource_tracker()
    worker_tracker.start_rss_monitor()
    worker_tracker.record("characterize-start")
    run_started_at = datetime.now(UTC)
    run_started = time.monotonic()
    selected: list[dict[str, Any]] = []
    settled_claims: list[CompletedClaim] = []
    try:
        manifest = worker._manifest()
        targeted = bool(source_keys or episode_uids)
        benchmark_only = not persist_results
        candidates = [
            wi
            for wi in manifest
            if wi.work_class == worker.config.work_class
            # Explicit targets may live in archive buckets, and a benchmark-only run can
            # re-measure an already-finished episode because it never claims or mutates it.
            and (wi.state == "queued" or (targeted and benchmark_only))
            and (targeted or wi.priority_bucket == BUCKET_FEED_VISIBLE)
            and (targeted or worker._preferred_duration(wi))
            and (targeted or worker._preferred_freshness(wi))
        ]
        if source_keys:
            source_filter = set(source_keys)
            candidates = [wi for wi in candidates if wi.source_key in source_filter]
        if episode_uids:
            uid_filter = set(episode_uids)
            candidates = [wi for wi in candidates if wi.episode_uid in uid_filter]
        summary.scanned = len(candidates)
        ordered = worker._ordered(candidates)
        for item in ordered:
            if len(selected) >= claim_count:
                break
            owner = f"{worker.config.owner}:{len(selected)}"
            metadata = worker._telemetry_metadata(item)
            lease_claimed = False
            if not benchmark_only:
                held = work_leases.claim(
                    worker.storage,
                    worker._lease_sk(item.source_key),
                    item.episode_uid,
                    owner=owner,
                    ttl_seconds=worker.config.lease_ttl_seconds,
                    pipeline_version=_lease_pipeline_version(item.work_class),
                    update_index=True,
                )
                if held is None:
                    summary.skipped += 1
                    continue
                lease_claimed = True
                estimate, estimated_runtime_seconds = worker._estimate_reservation_dollars(
                    item,
                    planned_claim_count=max(1, claim_count),
                    metadata=metadata,
                    policy=policy,
                )
                if (
                    policy.budget.spendable_dollars <= 0
                    or policy.dispatch.max_inflight <= 0
                    or not reserve_if_available(
                        worker.storage,
                        owner,
                        worker.config.backend,
                        est=estimate,
                        cap=policy.budget.spendable_dollars,
                        max_inflight=policy.dispatch.max_inflight,
                        cycle=budget_cycle,
                    )
                ):
                    work_leases.abandon(
                        worker.storage,
                        worker._lease_sk(item.source_key),
                        item.episode_uid,
                        owner=owner,
                        update_index=True,
                    )
                    summary.budget_declined += 1
                    break
            selected.append(
                {
                    "item": item,
                    "owner": owner,
                    "lease_claimed": lease_claimed,
                    "metadata": metadata,
                    "estimated_runtime_seconds": estimated_runtime_seconds
                    if lease_claimed
                    else 0.0,
                }
            )
        summary.claimed = len(selected)
        if not selected:
            out = summary.to_dict()
            out.update(
                {
                    "canary_mode": mode,
                    "requested_claims": claim_count,
                    "requested_concurrency": concurrency,
                    "actual_concurrency": 0,
                    "persist_results": persist_results,
                    "requested_source_keys": list(source_keys),
                    "requested_episode_uids": list(episode_uids),
                }
            )
            return out

        model_workers = 1 if mode == "sequential" else max(1, concurrency)
        try:
            for entry in selected:
                worker._model_with_workers(
                    worker._city_for(entry["item"]), num_workers=model_workers
                )
        finally:
            # Claim trackers cover inference; the run tracker also covers characterization's
            # eager model preload, which is often the largest cold-start RSS transition.
            worker_tracker.stop_rss_monitor()

        summary_lock = threading.Lock()

        def _run_one(entry: dict[str, Any]) -> None:
            item = entry["item"]
            owner = entry["owner"]
            lease_claimed = bool(entry["lease_claimed"])
            metadata = dict(entry["metadata"])
            tracker = worker._resource_tracker()
            tracker.start_rss_monitor()
            tracker.record("claim-start")
            started_at = datetime.now(UTC).isoformat()
            started = time.monotonic()
            outcome = "failed"
            actual = 0.0
            try:
                if item.work_class in {"transcript-align", "provider-transcript-align"}:
                    adopted = worker._run_align_item(
                        item,
                        tracker,
                        persist_results=persist_results,
                    )
                else:
                    adopted = worker._run_transcribe_item(
                        item,
                        tracker,
                        model_num_workers=model_workers,
                        persist_results=persist_results,
                        allow_adopt=not benchmark_only,
                    )
            except Exception:
                actual = max(0.0, time.monotonic() - started)
                if lease_claimed:
                    work_leases.release(
                        worker.storage,
                        worker._lease_sk(item.source_key),
                        item.episode_uid,
                        owner=owner,
                        state="failed",
                        update_index=True,
                    )
                with summary_lock:
                    summary.failed += 1
                    summary.gpu_seconds += actual
                outcome = "failed"
            else:
                actual = max(0.0, time.monotonic() - started)
                with summary_lock:
                    summary.completed += 1
                    if adopted:
                        summary.adopted += 1
                    summary.gpu_seconds += actual
                outcome = "success"
            finally:
                tracker.stop_rss_monitor()
                if lease_claimed:
                    with summary_lock:
                        settled_claims.append(
                            CompletedClaim(
                                owner=owner,
                                item=item,
                                metadata=metadata,
                                outcome=outcome,
                                actual_runtime_seconds=actual,
                                estimated_runtime_seconds=float(
                                    entry.get("estimated_runtime_seconds") or 0.0
                                ),
                            )
                        )
                tracker.record("claim-finish")
                with summary_lock:
                    summary.update_resource_peaks(tracker)
                    worker_tracker.update_from(tracker)
                worker._append_telemetry_sample(
                    item=item,
                    metadata=metadata
                    | {
                        "canary_mode": mode,
                        "characterization_concurrency": max(
                            1, concurrency if mode == "concurrent" else 1
                        ),
                        "model_num_workers": model_workers,
                    },
                    tracker=tracker,
                    outcome=outcome,
                    started_at=started_at,
                    elapsed_seconds=actual,
                    owner=owner,
                )

        actual_concurrency = 1 if mode == "sequential" else min(len(selected), max(1, concurrency))
        if mode == "sequential" or actual_concurrency == 1:
            for entry in selected:
                _run_one(entry)
        else:
            with ThreadPoolExecutor(max_workers=actual_concurrency) as pool:
                futures = [pool.submit(_run_one, entry) for entry in selected]
                for future in as_completed(futures):
                    future.result()
        out = summary.to_dict()
        if settled_claims:
            run_finished_at = datetime.now(UTC)
            run_elapsed_seconds = max(0.0, time.monotonic() - run_started)
            actual_spend_dollars, actual_runtime_seconds, spend_source = (
                worker._provider_actual_spend(
                    run_started_at=run_started_at,
                    run_finished_at=run_finished_at,
                    run_elapsed_seconds=run_elapsed_seconds,
                )
            )
            total_claim_runtime = sum(
                claim.actual_runtime_seconds
                for claim in settled_claims
                if claim.actual_runtime_seconds > 0
            )
            for claim in settled_claims:
                if (
                    isinstance(actual_spend_dollars, (int, float))
                    and actual_spend_dollars >= 0
                    and total_claim_runtime > 0
                ):
                    actual_dollars = actual_spend_dollars * (
                        claim.actual_runtime_seconds / total_claim_runtime
                    )
                else:
                    actual_dollars = (
                        claim.actual_runtime_seconds
                        * worker._estimated_dollars_per_runtime_second(policy)
                    )
                settle_reservation(
                    worker.storage,
                    claim.owner,
                    worker.config.backend,
                    actual=actual_dollars,
                    cycle=budget_cycle,
                    estimate_key=worker._runtime_estimate_key(claim.item, claim.metadata),
                    audio_seconds=worker._audio_seconds(claim.item, claim.metadata),
                    actual_runtime_seconds=claim.actual_runtime_seconds,
                    estimated_runtime_seconds=claim.estimated_runtime_seconds,
                )
            out["actual_spend_dollars"] = (
                round(actual_spend_dollars, 6) if actual_spend_dollars is not None else None
            )
            out["actual_runtime_seconds"] = (
                round(actual_runtime_seconds, 3) if actual_runtime_seconds is not None else None
            )
            out["spend_source"] = spend_source
        out.update(
            {
                "canary_mode": mode,
                "requested_claims": claim_count,
                "requested_concurrency": concurrency,
                "actual_concurrency": actual_concurrency,
                "model_num_workers": model_workers,
                "persist_results": persist_results,
                "requested_source_keys": list(source_keys),
                "requested_episode_uids": list(episode_uids),
            }
        )
        return out
    finally:
        worker_tracker.stop_rss_monitor()
        worker_tracker.record("characterize-finish")
        summary.update_resource_peaks(worker_tracker)


def _duration_bucket_hours(duration_hours: Any) -> str:
    try:
        hours = float(duration_hours)
    except (TypeError, ValueError):
        return "unknown"
    if hours <= 0:
        return "unknown"
    if hours < 1:
        return "<1h"
    if hours < 2:
        return "1-2h"
    if hours < 4:
        return "2-4h"
    if hours < 6:
        return "4-6h"
    return "6h+"
