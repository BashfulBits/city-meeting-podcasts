"""B2-resident registry of pending/completed policy-bearing LLM requests (R13).

Unlike the CAS quota ledger (``llm_budget.py``), this is not contended coordination state: only
the original caller ever writes a "pending" record, and only the sweep (or a later call for the
same ``recipe_hash``) ever writes a "completed" one -- so it lives on the primary (B2) backend as
a plain, listable record, not an R2 CAS object. Listability is required: the sweep discovers
pending records without knowing recipe hashes in advance, and R2 coordination prefixes are
explicitly never listed in this codebase (``storage/routing.py``).

This is what makes Mistral-dispatch and deferred-direct requests look identical to a caller: both
produce a ``JobHandle``, both get written here, and a caller that just calls ``run_inference()``
again with the *same job* later transparently gets back whatever the sweep has completed in the
meantime -- no need to hold onto or explicitly reconcile a handle itself.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm_policy import (
    ROUTE_CANDIDATES,
    DeferredLLMRequest,
    LLMRequestPolicy,
    canonical_model,
    explicit_batch_route,
)
from citypods.compute.llm_submission_telemetry import enabled, record
from citypods.storage.base import StorageReadUnavailable

DEFERRED_PREFIX = "state/llm_deferred/"
DEFERRED_INDEX_PREFIX = "state/llm_deferred_index/"
DEFERRED_INDEX_PENDING_PREFIX = f"{DEFERRED_INDEX_PREFIX}pending/"
DEFERRED_INDEX_RECONCILE_PREFIX = f"{DEFERRED_INDEX_PREFIX}reconcile/"
DEFERRED_INDEX_V2_REF_PREFIX = f"{DEFERRED_INDEX_PREFIX}v2-ref/"
DEFERRED_INDEX_V2_TERMINAL_CURSOR_KEY = f"{DEFERRED_INDEX_PREFIX}v2-terminal-cursor.json"
DEFERRED_INDEX_MIGRATION_KEY = f"{DEFERRED_INDEX_PREFIX}migration-complete.json"
DEFERRED_FAILURE_PREFIX = "state/llm_deferred_failures/"
DEFERRED_RECORD_LOCK_PREFIX = "maintenance-leases/llm-deferred/"
# A refusal (queue full, daily cap, route pacing) is persisted as a pending record whose ``ref``
# names no Worker job, so nothing will ever poll it: it is only settled by submitting the same
# recipe again. These prefixes are how a record says "never queued" as opposed to "queued under
# this Worker job id" (``deferred-<reason>-<recipe>`` for v2 ingress, ``deferred:<recipe>`` for the
# legacy direct backend).
SYNTHETIC_DEFERRED_REF_PREFIXES = ("deferred-", "deferred:")
DEFERRED_RECORD_LOCK_TTL_SECONDS = 300
DEFERRED_RECORD_LOCK_WAIT_SECONDS = 30

# A malformed terminal response is worth retrying: providers occasionally produce a bad JSON
# object or fail an individual request.  It must not, however, turn every future producer pass
# into an unbounded loop for the same immutable recipe.  Keep one compact audit record per recipe
# and stop automatic re-submission after this many terminal failures.  A recipe/input-version
# change has a new hash and starts a fresh lineage; an operator can also clear the one audit object
# when a route-level incident is resolved.
MAX_TERMINAL_FAILURE_RETRIES = 3

# Worst case a record should ever need to sit here: a caller with no deadline_at (or a caller
# that never asks again, like a Stage whose own recipe_hash changes run to run) waiting out a
# full monthly cost-cycle reset (review/33 §10's cost_cycle_key -- up to ~31 days if the cap was
# hit right after a rollover) plus slack for the sweep's own daily cadence. `prune_expired_deferred`
# never deletes a record before this *or* the caller's own `deadline_at`, whichever is later.
DEFAULT_TTL_DAYS = 38
# Failure markers are audit records rather than live work, but must not grow indefinitely for
# recipe lineages which are never revisited. Maintenance passes prune only markers whose latest
# failure is older than this retention period.
DEFAULT_FAILURE_MARKER_TTL_DAYS = 90
# B2 body reads dominate a large deferred registry. Keep enough parallelism to turn thousands of
# independent object reads into a few minutes, without turning one scheduled sweep into a backend
# connection storm.
SNAPSHOT_READ_WORKERS = 16


@dataclass
class DeferredSnapshotEntry:
    """One decoded registry object retained by a sweep snapshot."""

    key: str
    last_modified: Any
    data: Mapping[str, Any] | None
    decoded: JobResult | JobHandle | None
    deleted: bool = False
    unavailable: StorageReadUnavailable | None = None


@dataclass
class DeferredSnapshot:
    """A single LIST plus body reads of the deferred registry.

    The sweep mutates ``decoded`` as reconciliation completes, so its final pending count does
    not require downloading the registry again.  ``data`` remains the original body for TTL and
    reservation-cleanup decisions.
    """

    entries: list[DeferredSnapshotEntry]
    listed_count: int = 0
    deadline_reached: bool = False

    @property
    def omitted_count(self) -> int:
        """Listed records not read because this sweep reached its wall-clock deadline."""
        return max(0, self.listed_count - len(self.entries))

    @property
    def unavailable_reads(self) -> tuple[StorageReadUnavailable, ...]:
        """Object reads skipped because a transient backend failure exhausted its retries."""
        return tuple(entry.unavailable for entry in self.entries if entry.unavailable is not None)

    def pending(self):
        for entry in self.entries:
            if not entry.deleted and isinstance(entry.decoded, JobHandle):
                yield entry.decoded

    def mark_completed(self, recipe_hash: str, result: JobResult) -> None:
        for entry in self.entries:
            if isinstance(entry.decoded, JobHandle) and entry.decoded.recipe_hash == recipe_hash:
                entry.decoded = result
                if isinstance(entry.data, Mapping):
                    entry.data = {**entry.data, "status": "completed"}
                return

    def mark_terminal_failure(self, recipe_hash: str) -> DeferredSnapshotEntry | None:
        """Remove a terminally unusable handle from this snapshot.

        The caller persists a compact failure marker and deletes the canonical pending record.
        Keeping the snapshot in sync is important: the end-of-run ``remaining`` count must not
        report a record which this same sweep deliberately made eligible for a clean resubmit.
        """
        for entry in self.entries:
            if isinstance(entry.decoded, JobHandle) and entry.decoded.recipe_hash == recipe_hash:
                entry.deleted = True
                return entry
        return None

    def replace_pending(self, recipe_hash: str, handle: JobHandle) -> bool:
        """Replace one pending reference after a successful in-sweep corrective retry."""
        for entry in self.entries:
            if isinstance(entry.decoded, JobHandle) and entry.decoded.recipe_hash == recipe_hash:
                entry.decoded = handle
                entry.data = None
                return True
        return False


def deferred_key(recipe_hash: str) -> str:
    return f"{DEFERRED_PREFIX}{recipe_hash}.json"


def deferred_failure_key(recipe_hash: str) -> str:
    """The compact, per-recipe terminal-failure audit object."""
    return f"{DEFERRED_FAILURE_PREFIX}{recipe_hash}.json"


def _index_models(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Return configured route keys a pending record may select.

    A policy record is deliberately indexed in every candidate route partition.  The pointer is
    only a cheap prefilter; the canonical record and scheduler still perform the authoritative
    policy/transport/capacity checks after the pointer is read.
    """
    if data.get("status") != "pending":
        return ()
    from citypods.compute.llm_policy import ROUTES, canonical_model

    resolved = data.get("model")
    if isinstance(resolved, str):
        resolved = canonical_model(resolved)
        if resolved in ROUTES:
            return (resolved,)
    policy = data.get("policy")
    allowed = policy.get("allowed_models") if isinstance(policy, Mapping) else None
    candidates = (
        {canonical_model(model) for model in allowed}
        if isinstance(allowed, list | tuple)
        else set(ROUTES)
    )
    allow_paid = bool(policy.get("allow_paid", False)) if isinstance(policy, Mapping) else False
    try:
        batch_policy = _deserialize_policy(policy) if isinstance(policy, Mapping) else None
    except (TypeError, ValueError):
        batch_policy = None
    return tuple(
        sorted(
            model
            for model, route in ROUTES.items()
            if model in candidates
            and (
                allow_paid
                or route.free
                or (batch_policy and explicit_batch_route(route, batch_policy))
            )
        )
    )


def _index_keys(data: Mapping[str, Any], *, recipe_hash: str) -> tuple[str, ...]:
    """Pointer keys for every route ``data`` could currently be reconciled against.

    No time-bucket layer: nothing in this codebase computes a genuine future retry/backoff time
    for a persisted record today (route pacing/backoff lives in-memory for the duration of one
    sweep -- ``llm_scheduler.Selection.retry_at`` -- and is never written back to the registry),
    so every pending record is always "due now." Partitioning by day would only add one LIST per
    (model, day) with nothing to skip, which is pure overhead. If a real scheduled-retry feature
    is added later, bucket by its actual due time then, not preemptively.
    """
    model_keys = tuple(
        f"{DEFERRED_INDEX_PENDING_PREFIX}{model}/{recipe_hash}.json"
        for model in _index_models(data)
    )
    if data.get("status") != "pending":
        return model_keys
    is_v2_dispatched = (
        data.get("backend") == "llm-dispatch-v2"
        and isinstance(data.get("ref"), str)
        and data.get("ref")
        and "messages" not in data
    )
    if is_v2_dispatched:
        return (*model_keys, f"{DEFERRED_INDEX_V2_REF_PREFIX}{data['ref']}.json")
    # Deferred/direct records still need an ordinary reconciliation pass.  Keep that list
    # separate from submitted v2 work: a v2 terminal feed can then identify completions by job id
    # without downloading tens of thousands of pending handle records first.
    return (*model_keys, f"{DEFERRED_INDEX_RECONCILE_PREFIX}{recipe_hash}.json")


def _delete_pointer_keys(storage, keys) -> None:
    for key in keys:
        try:
            storage.delete(key)
        except Exception:  # noqa: BLE001 -- an advisory index never blocks canonical state
            pass


def _write_pointer_keys(storage, keys, recipe_hash: str) -> None:
    body = (json.dumps({"recipe_hash": recipe_hash}) + "\n").encode()
    for key in keys:
        try:
            _write_json(storage, key, body)
        except Exception:  # noqa: BLE001 -- canonical state is authoritative
            pass


def _best_effort_delete_index(storage, data: Mapping[str, Any], recipe_hash: str) -> None:
    _delete_pointer_keys(storage, _index_keys(data, recipe_hash=recipe_hash))


@contextmanager
def _deferred_record_lock(storage, recipe_hash: str):
    """Serialize canonical-record writes and deletes through the R2 coordination plane.

    B2 does not enforce conditional deletes, so a read-then-delete on the canonical registry can
    remove a newer record written by a producer. Production's routing backend provides real CAS on
    the ``maintenance-leases/`` prefix; local or B2-only test backends retain their old
    single-process behavior when no coordination plane is available.
    """
    if not getattr(storage, "cas_capable", False):
        yield
        return

    from citypods.ops.maintenance_leases import MaintenanceLeaseBusy, acquire

    owner = f"llm-deferred:{uuid.uuid4().hex}"
    key = f"{DEFERRED_RECORD_LOCK_PREFIX}{recipe_hash}.json"
    deadline = time.monotonic() + DEFERRED_RECORD_LOCK_WAIT_SECONDS
    while True:
        try:
            lease = acquire(
                storage,
                owner=owner,
                key=key,
                ttl_seconds=DEFERRED_RECORD_LOCK_TTL_SECONDS,
            )
            break
        except MaintenanceLeaseBusy:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    try:
        yield
    finally:
        lease.release()


def structural_recovery_context(
    policy: LLMRequestPolicy,
    *,
    input_estimate: int,
    output_budget: int,
    input_identity: str,
    counted_inputs: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Capture routing/input identity without copying prompt text into recovery audits.

    Only structurally fitting, policy-permitted route generations can authorize a
    resubmission. Quota balances and pauses are deliberately absent from this lineage
    fingerprint. Fitting is tokenizer-first: a counted model input compares directly
    against route ceilings, with the chars/4 estimate times the route ratio only where a
    model cannot be counted.
    """
    models = tuple(dict.fromkeys((policy.allowed_models or ()) + policy.backup_models))
    counted = {
        str(model): int(value)
        for model, value in dict(counted_inputs or {}).items()
        if isinstance(value, int) and value >= 0
    }
    basis = "counted" if counted else "estimated"
    allowed_route_ids = (
        set(policy.allowed_route_ids) if policy.allowed_route_ids is not None else None
    )
    generations = {}
    for model in models:
        for route in ROUTE_CANDIDATES.get(canonical_model(model), ()):
            if allowed_route_ids is not None and route.route_id not in allowed_route_ids:
                continue
            batch_allowed = explicit_batch_route(route, policy)
            if route.dispatch_mode == "cloud_run_batch" and not batch_allowed:
                continue
            if not policy.allow_paid and not route.free and not batch_allowed:
                continue
            if route.experimental and not policy.allow_experimental:
                continue
            scaled = counted.get(model)
            is_counted = scaled is not None
            if scaled is None:
                # Same model counted under an alias spelling: reuse the counted value.
                for counted_model, value in counted.items():
                    if canonical_model(counted_model) == canonical_model(model):
                        scaled = value
                        is_counted = True
                        break
            if scaled is None:
                scaled = math.ceil(max(0, input_estimate) * route.input_token_ratio)
            if scaled + output_budget > route.input_context_limit:
                continue
            if output_budget > route.output_context_limit:
                continue
            if route.hard_input_ceiling and scaled > route.hard_input_ceiling:
                continue
            tpm = getattr(getattr(route, "quota", None), "tpm", None)
            if tpm:
                if not is_counted and scaled > tpm:
                    continue
                burst = getattr(route, "burst_tokens", None) or tpm
                if scaled + output_budget > burst:
                    continue
            identity = {
                "route_id": route.route_id,
                "model": route.model,
                "provider": route.provider,
                "account_id": route.account_id,
                "upstream_model": route.upstream_model,
                "free": route.free,
                "context": route.input_context_limit,
                "output": route.output_context_limit,
                "ceiling": route.hard_input_ceiling,
                "burst": getattr(route, "burst_tokens", None),
                "ratio": route.input_token_ratio,
            }
            digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            generations[route.route_id or route.model] = digest
    return {
        "models": list(models),
        "allowed_route_ids": list(policy.allowed_route_ids)
        if policy.allowed_route_ids is not None
        else None,
        "allow_paid": policy.allow_paid,
        "input_estimate": input_estimate,
        "input_basis": basis,
        "counted_inputs": counted,
        "output_budget": output_budget,
        "input_identity": input_identity,
        "route_generations": generations,
    }


def terminal_recovery_generation(
    storage,
    recipe_hash: str,
    context: Mapping[str, Any],
    *,
    marker: Mapping[str, Any] | None = None,
) -> str | None:
    """A new fitting generation, or None when this recipe remains structurally blocked.

    Typed legacy failures carry an empty eligible baseline. A fresh proven generation gets its
    own idempotency namespace; another failure records that generation and blocks unchanged replay.
    """
    if marker is None:
        marker = _read_json(storage, deferred_failure_key(recipe_hash))
    if not isinstance(marker, Mapping) or marker.get("status") != "structural_blocked":
        return None
    prior = marker.get("recovery_context")
    if not isinstance(prior, Mapping):
        return None
    previous = prior.get("route_generations")
    current = context.get("route_generations")
    if not isinstance(previous, Mapping) or not isinstance(current, Mapping):
        return None
    if not any(previous.get(route) != generation for route, generation in current.items()):
        return None
    return hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest()


def terminal_failure_retry_allowed(
    storage,
    recipe_hash: str,
    *,
    recovery_context: Mapping[str, Any] | None = None,
    marker_snapshot: dict[str, Any] | None = None,
    splittable: bool = False,
) -> bool:
    """Whether another fresh submission is allowed for this recipe lineage.

    The marker is deliberately separate from the canonical deferred record so a failed handle no
    longer looks pending to the sweep or to ``look_up_deferred``.  Malformed old records are
    ignored rather than blocking work. An optional snapshot lets batch preparation reuse this
    marker read for its idempotency generation instead of fetching it again.
    """
    data = _read_json(storage, deferred_failure_key(recipe_hash))
    if marker_snapshot is not None:
        marker_snapshot.clear()
        if isinstance(data, Mapping):
            marker_snapshot.update(data)
    if not isinstance(data, Mapping):
        return True
    if data.get("status") in {"exhausted", "quota_blocked"}:
        return False
    # A producer that can still make this packet smaller must, rather than send it again.
    if splittable and data.get("split_required"):
        return False
    if data.get("status") == "structural_blocked":
        allowed = False
        disposition = (
            "unchanged_or_unfitting_generation" if recovery_context else "missing_recovery_context"
        )
        try:
            failure_count = int(data.get("failure_count", 0))
        except (TypeError, ValueError):
            disposition = "invalid_failure_count"
        else:
            if failure_count >= MAX_TERMINAL_FAILURE_RETRIES:
                disposition = "retry_cap"
            else:
                allowed = bool(
                    recovery_context
                    and terminal_recovery_generation(
                        storage, recipe_hash, recovery_context, marker=data
                    )
                )
                if allowed:
                    disposition = "new_fitting_generation"
        _record_structural_recovery(
            recipe_hash,
            data,
            operation="submission_decision",
            allowed=allowed,
            disposition=disposition,
        )
        return allowed
    try:
        return int(data.get("failure_count", 0)) < MAX_TERMINAL_FAILURE_RETRIES
    except (TypeError, ValueError):
        return True


def terminal_failure_budget_exhausted(storage, recipe_hash: str) -> bool:
    """Check only the retry ceiling before a producer reserves a new-work slot.

    Structural eligibility still belongs to the backend with its full current request context.
    """
    data = _read_json(storage, deferred_failure_key(recipe_hash))
    if not isinstance(data, Mapping):
        return False
    if data.get("status") == "exhausted":
        return True
    try:
        return int(data.get("failure_count", 0)) >= MAX_TERMINAL_FAILURE_RETRIES
    except (TypeError, ValueError):
        return False


def structurally_unadmissible(storage, recipe_hash: str) -> bool:
    """Whether this recipe's marker records a Worker `unadmissible` terminal (too large for every
    live route). Its producer must re-plan the work smaller; an unchanged resubmission stays
    blocked until a new fitting route generation appears."""
    data = _read_json(storage, deferred_failure_key(recipe_hash))
    return bool(
        isinstance(data, Mapping)
        and data.get("status") == "structural_blocked"
        and data.get("terminal_reason") == "unadmissible"
    )


def content_refused(storage, recipe_hash: str) -> bool:
    """Whether a provider's content filter refused this recipe's job."""
    data = _read_json(storage, deferred_failure_key(recipe_hash))
    return bool(isinstance(data, Mapping) and data.get("content_refused"))


def needs_split(storage, recipe_hash: str) -> bool:
    """Whether this recipe's packet must be re-planned smaller: the Worker ran out of routes for it
    (``split_required``), or it is too large for every live route (``unadmissible``)."""
    data = _read_json(storage, deferred_failure_key(recipe_hash))
    return bool(
        isinstance(data, Mapping)
        and (
            data.get("split_required")
            or (
                data.get("status") == "structural_blocked"
                and data.get("terminal_reason") == "unadmissible"
            )
        )
    )


def deferred_packet(storage, recipe_hash: str) -> dict[str, Any] | None:
    """The packet facts stored with a recipe's deferred record, or ``None`` if there are none or
    the record cannot be read. Only the outcome record uses this, so it never raises."""
    try:
        data = _read_json(storage, deferred_key(recipe_hash))
    except Exception:  # noqa: BLE001 -- telemetry only
        return None
    packet = data.get("packet") if isinstance(data, Mapping) else None
    return dict(packet) if isinstance(packet, Mapping) else None


def schema_correction_attempted(storage, recipe_hash: str) -> bool:
    """Whether this exact recipe has already received its one corrective retry."""
    data = _read_json(storage, deferred_failure_key(recipe_hash))
    return bool(isinstance(data, Mapping) and data.get("schema_correction_attempted"))


def clear_terminal_failure(storage, recipe_hash: str) -> bool:
    """Delete a terminal-failure marker so the recipe lineage may be retried cleanly."""
    if storage is None:
        return False
    key = deferred_failure_key(recipe_hash)
    try:
        if hasattr(storage, "delete"):
            storage.delete(key)
            return True
    except Exception:
        return False
    return False


def _record_structural_recovery(recipe_hash: str, marker: Mapping[str, Any], **fields: Any) -> None:
    """Correlate optional recovery evidence without exposing recipe inputs or adding reads."""
    if not enabled():
        return
    record(
        "llm_structural_recovery",
        recipe_fingerprint=hashlib.sha256(recipe_hash.encode()).hexdigest(),
        terminal_reason=marker.get("terminal_reason"),
        catalog_digest=marker.get("terminal_catalog_digest"),
        **fields,
    )


def prune_expired_failure_markers(
    storage,
    *,
    now: datetime | None = None,
    ttl_days: float = DEFAULT_FAILURE_MARKER_TTL_DAYS,
) -> int:
    """Delete terminal-failure audit markers beyond their bounded retention period.

    Uses `last_modified` from the listing to skip downloading unexpired markers, avoiding tens of
    thousands of serial HTTP requests.
    """
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=ttl_days)
    deleted = 0
    try:
        listing = storage.list_objects(DEFERRED_FAILURE_PREFIX)
    except Exception:  # noqa: BLE001 -- audit cleanup must never block a sweep
        return 0

    # Filter out markers whose S3 last_modified proves they were written recently.
    candidates: list[str] = []
    for key, last_modified in listing:
        if isinstance(last_modified, datetime):
            ts = last_modified if last_modified.tzinfo else last_modified.replace(tzinfo=UTC)
            if ts > cutoff:
                continue
        candidates.append(key)

    for key in candidates:
        try:
            data = _read_json(storage, key)
        except StorageReadUnavailable:
            continue
        if not isinstance(data, Mapping):
            continue
        raw = data.get("last_failed_at")
        try:
            last_failed_at = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            last_failed_at = None
        if last_failed_at is None:
            continue
        if last_failed_at.tzinfo is None:
            last_failed_at = last_failed_at.replace(tzinfo=UTC)
        if current <= last_failed_at + timedelta(days=ttl_days):
            continue
        if data.get("status") in {"structural_blocked", "quota_blocked"}:
            try:
                completed = look_up_deferred(storage, str(data.get("recipe_hash") or ""))
            except StorageReadUnavailable:
                continue
            if not isinstance(completed, JobResult):
                # This marker is still an active submission fence, not merely expired history.
                continue
        try:
            storage.delete(key)
        except Exception:  # noqa: BLE001 -- maintenance cleanup remains best-effort
            continue
        deleted += 1
    return deleted


def _marker_diagnostic(error: BaseException) -> dict[str, Any] | None:
    """The allowlisted, text-free diagnostic an error carries, shaped for a durable marker."""
    raw = getattr(error, "diagnostic", None)
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, Any] = {}
    for key in ("stage", "finish_reason", "error_type"):
        if isinstance(raw.get(key), str):
            out[key] = raw[key][:60]
    for key in ("completion_tokens", "content_chars", "status", "attempts"):
        if isinstance(raw.get(key), int) and not isinstance(raw.get(key), bool):
            out[key] = raw[key]
    for key in ("outcome", "failure_class", "route_id", "model"):
        value = raw.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./:+-]{1,160}", value):
            out[key] = value
    if isinstance(raw.get("ends_closed"), bool):
        out["ends_closed"] = raw["ends_closed"]
    errors = raw.get("validation_errors")
    if isinstance(errors, list):
        out["validation_errors"] = [
            {
                "loc": [p if isinstance(p, int) else str(p)[:60] for p in item.get("loc", [])][:8],
                "type": str(item.get("type"))[:60],
                # Masked characters only (``_value_shape``), so no model text is kept.
                **(
                    {"shape": item["shape"]}
                    if isinstance(item.get("shape"), str)
                    and re.fullmatch(r"(?:9|a|[\W_]){0,24}", item["shape"])
                    else {}
                ),
            }
            for item in errors[:5]
            if isinstance(item, Mapping) and isinstance(item.get("loc"), list)
        ]
    return out or None


def record_schema_correction(storage, handle: JobHandle, error: BaseException, *, now=None) -> None:
    """Record the one schema-correction attempt without blocking its new handle."""
    now = now or datetime.now(UTC)
    prior = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    marker = {
        "recipe_hash": handle.recipe_hash,
        "task": handle.task,
        "failure_count": prior.get("failure_count", 0) if isinstance(prior, Mapping) else 0,
        "first_failed_at": (
            prior.get("first_failed_at")
            if isinstance(prior, Mapping) and isinstance(prior.get("first_failed_at"), str)
            else now.isoformat()
        ),
        "last_failed_at": now.isoformat(),
        "last_error_type": type(error).__name__,
        "last_error": str(error).replace("\n", " ")[:500],
        "schema_correction_attempted": True,
        "status": "corrective_retry_submitted",
    }
    if isinstance(prior, Mapping) and prior.get("retry_generation"):
        marker["retry_generation"] = prior["retry_generation"]
    if diagnostic := _marker_diagnostic(error):
        marker["diagnostic"] = diagnostic
    _write_json(
        storage,
        deferred_failure_key(handle.recipe_hash),
        (json.dumps(marker, indent=2, sort_keys=True) + "\n").encode(),
    )


def discard_terminal_failure(
    storage,
    snapshot: DeferredSnapshot,
    handle: JobHandle,
    error: BaseException,
    *,
    exhausted: bool = False,
    structural: bool = False,
    now: datetime | None = None,
) -> int:
    """Fence audit/delete against producers using the same per-recipe maintenance lease."""
    with _deferred_record_lock(storage, handle.recipe_hash):
        try:
            return _discard_terminal_failure_locked(
                storage,
                snapshot,
                handle,
                error,
                exhausted=exhausted,
                structural=structural,
                now=now,
            )
        except Exception:
            for entry in snapshot.entries:
                if isinstance(entry.decoded, JobHandle) and entry.decoded == handle:
                    entry.deleted = False
            raise


def _discard_terminal_failure_locked(
    storage,
    snapshot: DeferredSnapshot,
    handle: JobHandle,
    error: BaseException,
    *,
    exhausted: bool = False,
    structural: bool = False,
    now: datetime | None = None,
) -> int:
    """Persist one bounded audit marker and remove a terminally bad pending handle.

    This is intentionally limited to errors whose terminality is established by the Worker
    (failed dispatch record) or local validation (a completed response violating its contract).
    A transient transport failure must stay pending for the ordinary retry path.
    """
    entry = snapshot.mark_terminal_failure(handle.recipe_hash)
    if entry is None or not isinstance(entry.data, Mapping):
        return 0
    # Do not delete a newer record a producer may have written after this snapshot was loaded.
    if (
        entry.data.get("ref") != handle.ref
        or entry.data.get("backend") != handle.backend
        or _read_json(storage, entry.key) != entry.data
    ):
        entry.deleted = False
        return 0
    now = now or datetime.now(UTC)
    prior = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    try:
        prior_count = int(prior.get("failure_count", 0)) if isinstance(prior, Mapping) else 0
    except (TypeError, ValueError):
        prior_count = 0
    if structural and not (
        getattr(error, "terminal_reason", None) in {"route_retired", "unadmissible"}
        and getattr(error, "terminal_catalog_digest", None)
    ):
        entry.deleted = False
        raise ValueError("structural recovery requires typed reason and catalog identity")
    # Re-observing the same failed Worker row is not a new provider attempt. Older producers
    # replayed the same idempotency key, which could otherwise exhaust the retry budget.
    prior_refs = prior.get("failed_refs", []) if isinstance(prior, Mapping) else []
    prior_refs = (
        [ref for ref in prior_refs if isinstance(ref, str)] if isinstance(prior_refs, list) else []
    )
    last_ref = prior.get("last_failed_ref") if isinstance(prior, Mapping) else None
    if isinstance(last_ref, str) and last_ref not in prior_refs:
        prior_refs.append(last_ref)
    duplicate = not structural and handle.backend == "llm-dispatch-v2" and handle.ref in prior_refs
    if not structural and handle.backend == "llm-dispatch-v2" and not duplicate:
        prior_refs.append(handle.ref)
    quota_blocked = (
        handle.task == "tag"
        and getattr(error, "terminal_reason", None) == "tag_quota_recovery_exhausted"
    )
    count = max(0, prior_count) + (0 if structural or duplicate or quota_blocked else 1)
    # Adapter exceptions intentionally omit model output/provider bodies.  Cap the stored reason
    # anyway: this is durable operational metadata, not a transcript/error dump.
    reason = str(error).replace("\n", " ")[:500]
    marker = {
        "recipe_hash": handle.recipe_hash,
        "task": handle.task,
        "failure_count": count,
        "first_failed_at": (
            prior.get("first_failed_at")
            if isinstance(prior, Mapping) and isinstance(prior.get("first_failed_at"), str)
            else now.isoformat()
        ),
        "last_failed_at": now.isoformat(),
        "last_error_type": type(error).__name__,
        "last_error": reason,
        "last_failed_ref": prior_refs[-1] if prior_refs else None,
        "failed_refs": prior_refs[-MAX_TERMINAL_FAILURE_RETRIES:],
        "schema_correction_attempted": bool(
            isinstance(prior, Mapping) and prior.get("schema_correction_attempted")
        ),
        "status": (
            "exhausted" if exhausted or count >= MAX_TERMINAL_FAILURE_RETRIES else "retryable"
        ),
    }
    # The Worker used every route's turn on something smaller packets could fix (review/78 §4.2).
    # Kept once set: a later, different failure does not make the packet fit again.
    # A content block is one item's words refusing the whole packet, so splitting isolates it.
    if getattr(error, "terminal_reason", None) in {
        "split_required",
        "content_policy_violation",
    } or (isinstance(prior, Mapping) and prior.get("split_required")):
        marker["split_required"] = True
    if getattr(error, "terminal_reason", None) == "content_policy_violation" or (
        isinstance(prior, Mapping) and prior.get("content_refused")
    ):
        marker["content_refused"] = True
    if quota_blocked:
        marker["status"] = "quota_blocked"
        marker["terminal_reason"] = "quota_recovery_exhausted"
    if isinstance(prior, Mapping) and prior.get("retry_generation"):
        marker["retry_generation"] = prior["retry_generation"]
    if diagnostic := _marker_diagnostic(error):
        marker["diagnostic"] = diagnostic
    if failure_class := getattr(error, "failure_class", None):
        marker["failure_class"] = failure_class
    if structural:
        recovery = entry.data.get("recovery_context")
        if not isinstance(recovery, Mapping):
            # A typed structural terminal proves no route fitted the original request. This
            # empty eligible baseline does not guess a legacy handle's missing routing policy.
            recovery = {"route_generations": {}, "input_identity": handle.recipe_hash}
        marker.update(
            {
                "status": "structural_blocked",
                "terminal_reason": error.terminal_reason,
                "terminal_catalog_digest": error.terminal_catalog_digest,
                "original_ref": handle.ref,
                "recovery_disposition": "await_eligible_generation_or_rebatch",
                "recovery_context": dict(recovery),
                "input_identity": recovery.get("input_identity") or handle.recipe_hash,
            }
        )
    # Audit first: a storage interruption can leave a stale handle to retry, but cannot make the
    # terminal failure disappear without a record of why it was removed.
    _write_json(
        storage,
        deferred_failure_key(handle.recipe_hash),
        (json.dumps(marker, indent=2, sort_keys=True) + "\n").encode(),
    )
    if structural:
        _record_structural_recovery(
            handle.recipe_hash,
            marker,
            operation="audit_persisted",
            failure_count_before=max(0, prior_count),
            failure_count_after=count,
            schema_correction_before=bool(
                isinstance(prior, Mapping) and prior.get("schema_correction_attempted")
            ),
            schema_correction_after=marker["schema_correction_attempted"],
        )
    storage.delete(entry.key)
    _best_effort_delete_index(storage, entry.data, handle.recipe_hash)
    # The audit marker is durable and the pending handle gone: the Worker's failed row has been
    # consumed and may be retired (LiteLLMBackend.retire_failed_dispatched).
    try:
        error.marker_persisted = True
    except AttributeError:
        pass
    return count


def _write_index(storage, data: Mapping[str, Any], recipe_hash: str) -> None:
    _write_pointer_keys(storage, _index_keys(data, recipe_hash=recipe_hash), recipe_hash)


def _write_index_strict(storage, data: Mapping[str, Any], recipe_hash: str) -> None:
    """Write one record's index pointers, propagating failures during an explicit repair."""
    keys = _index_keys(data, recipe_hash=recipe_hash)
    body = (json.dumps({"recipe_hash": recipe_hash}) + "\n").encode()
    for key in keys:
        _write_json(storage, key, body)


def _index_ready(storage) -> bool:
    try:
        if not storage.exists(DEFERRED_INDEX_MIGRATION_KEY):
            return False
        marker = _read_json(storage, DEFERRED_INDEX_MIGRATION_KEY)
        return bool(isinstance(marker, Mapping) and marker.get("version", 0) >= 2)
    except Exception:  # noqa: BLE001 -- old/local storage doubles may lack exists
        return False


def _serialize_policy(policy: LLMRequestPolicy) -> dict[str, Any]:
    data = asdict(policy)
    data["deadline_at"] = policy.deadline_at.isoformat() if policy.deadline_at is not None else None
    return data


def _deserialize_policy(data: Mapping[str, Any]) -> LLMRequestPolicy:
    values = {
        field.name: data[field.name] for field in fields(LLMRequestPolicy) if field.name in data
    }
    for name in ("allowed_models", "backup_models", "allowed_route_ids"):
        if name not in values:
            continue
        if values[name] is None and name != "backup_models":
            continue
        value = values[name]
        if not isinstance(value, (list, tuple)) or any(not isinstance(v, str) for v in value):
            raise ValueError(f"invalid deferred policy {name}")
        values[name] = tuple(value)
    defaults = LLMRequestPolicy()
    for field in fields(LLMRequestPolicy):
        if isinstance(getattr(defaults, field.name), bool) and field.name in values:
            if not isinstance(values[field.name], bool):
                raise ValueError(f"invalid deferred policy {field.name}")
    if "priority" in values and (
        type(values["priority"]) is not int or values["priority"] not in (0, 1)
    ):
        raise ValueError("invalid deferred policy priority")
    threshold = values.get("backup_after_attempts")
    if threshold is not None and (type(threshold) is not int or threshold < 0):
        raise ValueError("invalid deferred backup threshold")
    if "timeout_class" in values and values["timeout_class"] not in ("fast", "long"):
        raise ValueError("invalid deferred timeout class")
    if "purpose" in values and not isinstance(values["purpose"], str):
        raise ValueError("invalid deferred purpose")
    deadline = values.get("deadline_at")
    values["deadline_at"] = datetime.fromisoformat(deadline) if deadline else None
    return LLMRequestPolicy(**values)


def _record_for(result: JobResult | JobHandle) -> dict[str, Any]:
    if isinstance(result, JobResult):
        return {
            "status": "completed",
            "task": result.task,
            "recipe_hash": result.recipe_hash,
            "output": result.output,
            "model": result.model,
        }
    record: dict[str, Any] = {
        "status": "pending",
        "task": result.task,
        "recipe_hash": result.recipe_hash,
        "backend": result.backend,
        "ref": result.ref,
        "structured_output": result.structured_output,
        "model": result.model,
        "route_id": result.route_id,
        "owner": result.owner,
        "input_per_token": result.input_per_token,
        "output_per_token": result.output_per_token,
        "attempted_requests": result.attempted_requests,
    }
    deferred = result.deferred_request
    if isinstance(deferred, DeferredLLMRequest):
        record["messages"] = [dict(m) for m in deferred.messages]
        record["policy"] = _serialize_policy(deferred.policy)
        # Without these a rebuilt job fell back to the 1,024-token default margin and the
        # direct-call default timeout, dropping the job's own budget and deadline.
        record["output_token_budget"] = deferred.output_token_budget
        record["request_metadata_version"] = deferred.metadata_version
        if deferred.timeout is not None:
            record["timeout"] = deferred.timeout
        if deferred.max_tokens_mode is not None:
            record["max_tokens_mode"] = deferred.max_tokens_mode
        if deferred.typed_inputs is not None:
            record["typed_inputs"] = dict(deferred.typed_inputs)
    return record


def _decode_record(data: Any) -> JobResult | JobHandle | None:
    """``None`` for anything that isn't a well-formed record -- a missing required field or an
    unparseable policy must not raise, since one corrupt record must not abort a caller iterating
    the whole registry (``list_pending_deferred``, the sweep)."""
    if not isinstance(data, Mapping):
        return None
    status = data.get("status")
    try:
        if status == "completed":
            return JobResult(
                task=data["task"],
                recipe_hash=data["recipe_hash"],
                output=data.get("output"),
                model=data.get("model"),
            )
        if status == "pending":
            # `None` for a record predating this field; a non-negative int for a real one. Any
            # other persisted shape (a corrupt write, or a future format this code doesn't know
            # about) isolates the whole record as corrupt rather than letting a bad value reach
            # ledger settlement math.
            attempted_requests = data.get("attempted_requests")
            if attempted_requests is not None and (
                type(attempted_requests) is not int or attempted_requests < 0
            ):
                return None
            deferred = None
            if "messages" in data and "policy" in data:
                budget = data.get("output_token_budget")
                timeout = data.get("timeout")
                version = data.get("request_metadata_version", 0)
                if type(version) is not int or version < 0:
                    return None
                deferred = DeferredLLMRequest(
                    metadata_version=version,
                    messages=tuple(data["messages"]),
                    policy=_deserialize_policy(data["policy"]),
                    # Records written before these fields existed keep the old defaults.
                    **(
                        {"output_token_budget": budget}
                        if type(budget) is int and budget > 0
                        else {}
                    ),
                    timeout=float(timeout)
                    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
                    else None,
                    max_tokens_mode="route_max"
                    if data.get("max_tokens_mode") == "route_max"
                    else None,
                    typed_inputs=dict(data["typed_inputs"])
                    if isinstance(data.get("typed_inputs"), Mapping)
                    else None,
                )
            structured_output = data.get("structured_output")
            if not structured_output and data["task"] == "moment-extraction":
                # This task has always used this contract. Quota-deferral handles written by
                # older batch clients omitted it; repair both submitted and unsubmitted reads.
                from citypods.moments import MOMENTS_CONTRACT

                structured_output = MOMENTS_CONTRACT
            return JobHandle(
                task=data["task"],
                recipe_hash=data["recipe_hash"],
                backend=data.get("backend", ""),
                ref=data.get("ref", ""),
                structured_output=structured_output,
                model=data.get("model"),
                route_id=data.get("route_id"),
                owner=data.get("owner"),
                input_per_token=data.get("input_per_token"),
                output_per_token=data.get("output_per_token"),
                attempted_requests=attempted_requests,
                deferred_request=deferred,
            )
    except (LookupError, TypeError, ValueError):
        return None
    return None


def _write_json(storage, key: str, body: bytes) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "record.json"
        path.write_bytes(body)
        storage.put_file(key, path, "application/json")


def _read_json(storage, key: str, *, deadline_at: datetime | None = None) -> Any | None:
    """Read and parse a JSON object from storage.

    Missing or malformed objects return ``None``. A transient read that exhausted the storage
    adapter's retry budget, or any other backend error, propagates so callers can distinguish an
    unavailable object from an absent/corrupt one.
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "record.json"
        if deadline_at is None:
            found = storage.get_file(key, path)
        else:
            found = storage.get_file(key, path, deadline_at=deadline_at)
        if not found:
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, TypeError, ValueError):
            return None


def write_deferred(
    storage,
    recipe_hash: str,
    result: JobResult | JobHandle,
    *,
    now: datetime | None = None,
    recovery_context: Mapping[str, Any] | None = None,
    packet: Mapping[str, Any] | None = None,
) -> None:
    """Persist a handle's pending state, or a completed result, to the registry.

    Never downgrades an already-completed record back to pending: a stale writer racing behind a
    completion (its own or the sweep's) must not make a finished result look pending again.

    Preserves ``created_at`` across re-defers (a record re-written as still-pending keeps the
    timestamp of its *first* write, not this one) -- TTL cleanup measures the age of the whole
    request lineage, not just the most recent attempt.
    """
    now = now or datetime.now(UTC)
    with _deferred_record_lock(storage, recipe_hash):
        existing_raw = _read_json(storage, deferred_key(recipe_hash))
        if (
            isinstance(existing_raw, Mapping)
            and existing_raw.get("status") == "completed"
            and isinstance(result, JobHandle)
        ):
            return
        record = _record_for(result)
        if isinstance(result, JobHandle):
            if recovery_context is not None:
                record["recovery_context"] = dict(recovery_context)
            elif isinstance(existing_raw, Mapping) and existing_raw.get("ref") == result.ref:
                if isinstance(existing_raw.get("recovery_context"), Mapping):
                    record["recovery_context"] = existing_raw["recovery_context"]
        # What was packed is a property of the recipe, so it survives every re-write of its record.
        if packet is not None:
            record["packet"] = dict(packet)
        elif isinstance(existing_raw, Mapping) and isinstance(existing_raw.get("packet"), Mapping):
            record["packet"] = existing_raw["packet"]
        created_at = existing_raw.get("created_at") if isinstance(existing_raw, Mapping) else None
        record["created_at"] = (
            created_at if isinstance(created_at, str) and created_at else now.isoformat()
        )
        body = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode()
        old_keys = (
            set(_index_keys(existing_raw, recipe_hash=recipe_hash))
            if isinstance(existing_raw, Mapping)
            else set()
        )
        new_keys = set(_index_keys(record, recipe_hash=recipe_hash))
        # New pointers first, then the canonical record, then only the now-stale old pointers --
        # never the reverse. A crash between any two of these steps leaves either a pointer with
        # nothing (yet) behind it (harmless: a canonical GET on a missing/stale-status key is just
        # treated as absent) or a stale extra pointer (harmless: advisory, cleaned up by the next
        # write or `repair_deferred_index`) -- but never a valid pending canonical record reachable
        # by zero pointers.
        _write_pointer_keys(storage, new_keys - old_keys, recipe_hash)
        _write_json(storage, deferred_key(recipe_hash), body)
        _delete_pointer_keys(storage, old_keys - new_keys)


def look_up_deferred(
    storage, recipe_hash: str, *, deadline_at: datetime | None = None
) -> JobResult | JobHandle | None:
    """The registry's current record for ``recipe_hash``, or ``None`` if it has none.

    ``deadline_at`` bounds the read: the storage adapter then uses short socket timeouts and no
    SDK-level retries, so a stalled connection fails in seconds (``StorageReadUnavailable``)
    instead of waiting out the default 60 s timeouts and several retries."""
    return _decode_record(_read_json(storage, deferred_key(recipe_hash), deadline_at=deadline_at))


def needs_moments_replan(handle: JobHandle) -> bool:
    """Only proven-unsubmitted moments capsules may be rebuilt by their current producer."""
    return (
        handle.task == "moment-extraction"
        and handle.deferred_request is not None
        and handle.deferred_request.metadata_version < 1
    )


def discard_legacy_moments_request(storage, expected: JobHandle) -> bool:
    """Under the shared record lock, remove only the exact unsubmitted legacy capsule."""
    if not needs_moments_replan(expected):
        return False
    with _deferred_record_lock(storage, expected.recipe_hash):
        key = deferred_key(expected.recipe_hash)
        data = _read_json(storage, key)
        if _decode_record(data) != expected:
            return False
        storage.delete(key)
        _best_effort_delete_index(storage, data, expected.recipe_hash)
        return True


def discard_deferred(storage, recipe_hash: str, *, expected_ref: str | None = None) -> bool:
    """Remove an obsolete pending record after its v2 queue entry was cancelled.

    The expected reference makes the operation safe against a producer that re-submitted the same
    recipe while cancellation was in flight: a newer handle remains authoritative and untouched.
    """
    with _deferred_record_lock(storage, recipe_hash):
        key = deferred_key(recipe_hash)
        data = _read_json(storage, key)
        if not isinstance(data, Mapping) or data.get("status") != "pending":
            return False
        if expected_ref is not None and data.get("ref") != expected_ref:
            return False
        storage.delete(key)
        _best_effort_delete_index(storage, data, recipe_hash)
        return True


def discard_completed_result(
    storage, recipe_hash: str, expected_result: JobResult, *, error: BaseException | None = None
) -> bool:
    """Remove a completed record whose content failed the caller's own local validation.

    ``write_deferred`` never downgrades a completed record, and ``enqueue_batch`` short-circuits
    on any ``look_up_deferred`` hit that is a ``JobResult`` -- so once a bad response is written
    as "completed" for a recipe, every future submission under that *same* recipe (content-
    addressed: same episode/source/model/prompt/pipeline version) replays the identical bad
    content forever, with no new LLM call ever made, regardless of how many times the caller
    retries or how it resets its own bookkeeping. A caller whose downstream validation (schema,
    grounding, ...) rejects a completed result must discard the record itself, not just its own
    pointer to it, or a retry can never actually happen.

    Only deletes when the stored record still decodes to exactly ``expected_result`` -- if a
    different completed record is present (e.g. a concurrent writer already replaced it, or a
    caller reads a stale copy), this is a no-op: a caller's validation of an old read must never
    clobber a newer write for the same recipe. When ``error`` is supplied, audit the rejected
    generation against the existing terminal retry budget before deleting it. A failed deletion
    can safely be retried without charging the same stored generation again.
    """
    with _deferred_record_lock(storage, recipe_hash):
        key = deferred_key(recipe_hash)
        data = _read_json(storage, key)
        if not isinstance(data, Mapping) or data.get("status") != "completed":
            return False
        if _decode_record(data) != expected_result:
            return False
        if error is not None:
            # Audit before deletion. A failed delete may replay this same object, but must not
            # charge it twice; a newly generated result has a new canonical record timestamp.
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            failure_key = deferred_failure_key(recipe_hash)
            prior = _read_json(storage, failure_key)
            prior = prior if isinstance(prior, Mapping) else {}
            if prior.get("invalid_completed_digest") != digest:
                try:
                    count = max(0, int(prior.get("failure_count", 0))) + 1
                except (TypeError, ValueError):
                    count = 1
                now = datetime.now(UTC).isoformat()
                marker = {
                    **prior,
                    "recipe_hash": recipe_hash,
                    "task": expected_result.task,
                    "failure_count": count,
                    "first_failed_at": prior.get("first_failed_at") or now,
                    "last_failed_at": now,
                    "last_error_type": type(error).__name__,
                    "last_error": "completed response failed local schema validation",
                    "invalid_completed_digest": digest,
                    "status": "exhausted" if count >= MAX_TERMINAL_FAILURE_RETRIES else "retryable",
                }
                _write_json(storage, failure_key, json.dumps(marker, sort_keys=True).encode())
        storage.delete(key)
        _best_effort_delete_index(storage, data, recipe_hash)
        return True


def iter_pending_deferred(storage, *, unavailable: list[StorageReadUnavailable] | None = None):
    """Yield currently-pending records one at a time, oldest-first.

    The sweep may stop early -- its own wall-clock deadline passes, or a signal requests a
    graceful stop -- before reaching the end of a large registry. Streaming means whatever it
    never reaches is never read at all. It does *not* avoid the read for a record the sweep does
    reach and then skips (e.g. one sharing an already-proven-exhausted route pool with an earlier
    record) -- each yielded record has already had its body fetched by the time the caller can
    check that; only the reconcile *attempt* is what such a skip avoids, not this read.

    ``storage.list_objects`` hands back each key's ``last_modified`` for free (no per-object
    read), so the listing -- cheap key/timestamp pairs, not record bodies -- is sorted by it
    before any body is downloaded. A record's ``last_modified`` moves forward every time it's
    rewritten (e.g. a prior sweep's own retry), so this is "least recently touched", not strictly
    "oldest created" -- but it's a free proxy for which records have been waiting longest without a
    successful attempt, which is a better spend of a capacity-limited run than the arbitrary
    listing order (typically lexicographic by key) the un-sorted stream would otherwise process in.
    A missing/``None`` timestamp sorts last rather than raising.
    """
    listing = sorted(
        storage.list_objects(DEFERRED_PREFIX),
        key=lambda item: (item[1] is None, item[1]),
    )
    for key, _ in listing:
        try:
            data = _read_json(storage, key)
        except StorageReadUnavailable as exc:
            if unavailable is not None:
                unavailable.append(exc)
            continue
        if not isinstance(data, Mapping) or data.get("status") != "pending":
            continue
        decoded = _decode_record(data)
        if isinstance(decoded, JobHandle):
            yield decoded


def _snapshot_entry(
    storage, key: str, last_modified: Any, *, deadline_at: datetime | None = None
) -> DeferredSnapshotEntry:
    """Read one canonical record, preserving an unavailable read as observable state."""
    unavailable = None
    try:
        data = _read_json(storage, key, deadline_at=deadline_at)
    except StorageReadUnavailable as exc:
        data = None
        unavailable = exc
    return DeferredSnapshotEntry(
        key=key,
        last_modified=last_modified,
        data=data if isinstance(data, Mapping) else None,
        decoded=_decode_record(data),
        unavailable=unavailable,
    )


def _load_snapshot_from_keys(
    storage,
    listing,
    *,
    deadline_at: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
    read_workers: int = SNAPSHOT_READ_WORKERS,
) -> DeferredSnapshot:
    """Read canonical records concurrently, stopping admission at the sweep deadline.

    Object reads are independent and B2-backed; serially downloading a 16k-record registry took
    nearly two hours in production. At most ``read_workers`` requests are in flight, and records
    already submitted when the deadline arrives are retained in the partial snapshot. Callers can
    report ``omitted_count`` and leave the untouched tail for the next cadence.
    """
    if read_workers < 1:
        raise ValueError("read_workers must be at least one")
    candidates = []
    seen: set[str] = set()
    for key, last_modified in sorted(listing, key=lambda item: (item[1] is None, item[1])):
        if key in seen:
            continue
        seen.add(key)
        candidates.append((key, last_modified))

    def stop_reason() -> str | None:
        if should_stop and should_stop():
            return "signal"
        if deadline_at is not None and datetime.now(UTC) >= deadline_at:
            return "deadline"
        return None

    entries: dict[int, DeferredSnapshotEntry] = {}
    futures = {}
    next_index = 0
    stop_reason_seen: str | None = None
    executor = ThreadPoolExecutor(max_workers=read_workers, thread_name_prefix="llm-deferred-read")
    try:
        while next_index < len(candidates) and len(futures) < read_workers:
            if reason := stop_reason():
                stop_reason_seen = reason
                break
            key, last_modified = candidates[next_index]
            futures[
                executor.submit(
                    _snapshot_entry, storage, key, last_modified, deadline_at=deadline_at
                )
            ] = next_index
            next_index += 1

        while futures:
            if reason := stop_reason():
                stop_reason_seen = reason
                break
            wait_timeout = None
            if deadline_at is not None:
                wait_timeout = max(0.0, (deadline_at - datetime.now(UTC)).total_seconds())
            if should_stop is not None:
                wait_timeout = min(1.0, wait_timeout) if wait_timeout is not None else 1.0
            done, _ = wait(futures, timeout=wait_timeout, return_when=FIRST_COMPLETED)
            if not done:
                if reason := stop_reason():
                    stop_reason_seen = reason
                    break
                continue
            for future in done:
                entries[futures.pop(future)] = future.result()
            while next_index < len(candidates) and len(futures) < read_workers:
                if reason := stop_reason():
                    stop_reason_seen = reason
                    break
                key, last_modified = candidates[next_index]
                futures[
                    executor.submit(
                        _snapshot_entry, storage, key, last_modified, deadline_at=deadline_at
                    )
                ] = next_index
                next_index += 1
    finally:
        # Do not wait for an expired sweep's residual B2 requests before emitting its report.
        executor.shutdown(
            wait=stop_reason_seen is None,
            cancel_futures=stop_reason_seen is not None,
        )

    return DeferredSnapshot(
        [entries[index] for index in sorted(entries)],
        listed_count=len(candidates),
        deadline_reached=stop_reason_seen == "deadline",
    )


def _indexed_listing(storage, *, now: datetime) -> list[tuple[str, Any]]:
    """List pending pointers only for route models that currently have capacity.

    One LIST per eligible model (pointer count is bounded by actual pending volume, since
    completion/expiry always removes a record's pointers -- see ``write_deferred``/
    ``prune_expired_deferred_snapshot``), instead of one LIST across the whole registry.

    Every other index operation in this module (write/delete/``_index_ready``) is best-effort --
    this one wasn't, so a single transient ledger read or LIST would abort the whole sweep instead
    of degrading gracefully (``scripts/llm_deferred_sweep.py`` has no try/except around its
    ``load_deferred_snapshot`` call). A capacity-check failure just means "assume no known
    capacity for this model"; a listing failure just means "no pointers found in this partition
    this run" -- both self-heal on the next sweep, same as every other advisory-index miss.
    """
    from citypods.compute.llm_budget import load_llm_budget_cas
    from citypods.compute.llm_policy import ROUTES

    try:
        budget, _ = load_llm_budget_cas(storage)
    except StorageReadUnavailable:
        budget = None
    listing: list[tuple[str, Any]] = []
    for model, route in ROUTES.items():
        if budget is not None and not budget.available(
            model, route=route, requests=1, tokens=0, cost=0.0, now=now
        ):
            continue
        listing.extend(storage.list_objects(f"{DEFERRED_INDEX_PENDING_PREFIX}{model}/"))
    return listing


def load_reconcile_snapshot(
    storage,
    *,
    deadline_at: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
    read_workers: int = SNAPSHOT_READ_WORKERS,
) -> DeferredSnapshot:
    """Load only records that still need a client-side retry/reconciliation pass.

    Submitted v2 handles are deliberately absent.  Their coordinator owns terminal state and the
    sweep consumes them through its bounded terminal feed, avoiding a full B2 registry download.
    Until the v2 index repair is complete, preserve the old full-read path rather than risking a
    silent miss of historical records.
    """
    if not _index_ready(storage):
        return load_deferred_snapshot(
            storage,
            deadline_at=deadline_at,
            should_stop=should_stop,
            read_workers=read_workers,
        )
    return _load_snapshot_from_keys(
        storage,
        (
            (deferred_key(key.rsplit("/", 1)[-1][:-5]), modified)
            for key, modified in storage.list_objects(DEFERRED_INDEX_RECONCILE_PREFIX)
        ),
        deadline_at=deadline_at,
        should_stop=should_stop,
        read_workers=read_workers,
    )


V2_AUDIT_CURSOR_KEY = f"{DEFERRED_INDEX_PREFIX}pending-audit-cursor.json"
PENDING_AUDIT_LIMIT = 1000


def load_pending_audit_snapshot(
    storage,
    *,
    deadline_at: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
    limit: int = PENDING_AUDIT_LIMIT,
) -> tuple[DeferredSnapshot, str]:
    """Rotate through advisory pending pointers independently of terminal-feed delivery.

    The ordinary feed remains the fast path. This bounded safety pass also sees jobs whose
    terminal event was already passed, whose v2-ref pointer was lost, or whose model was retired.
    Listing keys needs no pointer-body reads; canonical records remain authoritative. All cursor
    state stays on B2, and the caller advances it only after reconciliation finishes.
    """
    cursor = _read_json(storage, V2_AUDIT_CURSOR_KEY)
    after = cursor.get("after", "") if isinstance(cursor, Mapping) else ""
    after = after if isinstance(after, str) else ""
    keys = sorted(
        {
            deferred_key(key.rsplit("/", 1)[-1][:-5])
            for key, _modified in storage.list_objects(DEFERRED_INDEX_PENDING_PREFIX)
            if key.endswith(".json")
        }
    )
    remaining = [key for key in keys if key > after]
    if not remaining:
        remaining = keys
    selected = remaining[:limit]
    snapshot = _load_snapshot_from_keys(
        storage,
        ((key, None) for key in selected),
        deadline_at=deadline_at,
        should_stop=should_stop,
    )
    next_after = selected[-1] if selected and selected[-1] != keys[-1] else ""
    return snapshot, next_after


def refresh_pending_pointers(storage, snapshot: DeferredSnapshot) -> int:
    """Best-effort repair while weekly maintenance already has the canonical snapshot.

    This reaches records whose advisory pointers were ALL lost. Stale extra pointers are safe:
    every consumer checks the current canonical record before acting. No canonical or DO writes.
    """
    attempted = 0
    for entry in snapshot.entries:
        if not entry.deleted and isinstance(entry.decoded, JobHandle) and entry.data is not None:
            _write_pointer_keys(
                storage,
                _index_keys(entry.data, recipe_hash=entry.decoded.recipe_hash),
                entry.decoded.recipe_hash,
            )
            attempted += 1
    return attempted


def write_pending_audit_cursor(storage, after: str) -> None:
    _write_json(storage, V2_AUDIT_CURSOR_KEY, json.dumps({"after": after}).encode())


def look_up_v2_deferred_ref(storage, ref: str) -> JobHandle | None:
    """Resolve one submitted v2 job id to its canonical pending handle, if still current."""
    pointer = _read_json(storage, f"{DEFERRED_INDEX_V2_REF_PREFIX}{ref}.json")
    recipe_hash = pointer.get("recipe_hash") if isinstance(pointer, Mapping) else None
    if not isinstance(recipe_hash, str) or not recipe_hash:
        return None
    decoded = look_up_deferred(storage, recipe_hash)
    if (
        isinstance(decoded, JobHandle)
        and decoded.backend == "llm-dispatch-v2"
        and decoded.ref == ref
    ):
        return decoded
    return None


def snapshot_deferred_handles(storage, handles: list[JobHandle]) -> DeferredSnapshot:
    """Read the canonical records for a bounded, already-identified handle list."""
    return DeferredSnapshot(
        [_snapshot_entry(storage, deferred_key(handle.recipe_hash), None) for handle in handles],
        listed_count=len(handles),
    )


def load_v2_terminal_cursor(storage) -> dict[str, Any]:
    """Return the last consumed v2 terminal-feed cursor, or the feed origin."""
    data = _read_json(storage, DEFERRED_INDEX_V2_TERMINAL_CURSOR_KEY)
    if not isinstance(data, Mapping):
        return {"updated_at": 0, "id": ""}
    updated_at = data.get("updated_at")
    job_id = data.get("id")
    if isinstance(updated_at, int | float) and isinstance(job_id, str):
        return {"updated_at": int(updated_at), "id": job_id}
    return {"updated_at": 0, "id": ""}


def write_v2_terminal_cursor(storage, cursor: Mapping[str, Any]) -> None:
    """Durably advance the terminal-feed cursor after every processed page."""
    updated_at = cursor.get("updated_at")
    job_id = cursor.get("id")
    if not isinstance(updated_at, int | float) or not isinstance(job_id, str):
        raise ValueError("v2 terminal cursor must contain updated_at and id")
    _write_json(
        storage,
        DEFERRED_INDEX_V2_TERMINAL_CURSOR_KEY,
        json.dumps({"updated_at": int(updated_at), "id": job_id}).encode(),
    )


def load_deferred_snapshot(
    storage,
    *,
    now: datetime | None = None,
    deadline_at: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
    read_workers: int = SNAPSHOT_READ_WORKERS,
    reconcile_only: bool = False,
    include_ineligible: bool = False,
) -> DeferredSnapshot:
    """Read canonical records once, using the advisory index after migration.

    Before the repair pass marks migration complete, the old full listing remains active. This
    makes rollout safe for existing records and for a repair that is interrupted halfway through.
    A transiently unavailable canonical object is retained as an unavailable snapshot entry so
    independent records can still be reconciled; callers should inspect ``unavailable_reads``.

    ``include_ineligible`` is an operator-maintenance escape hatch. The ordinary indexed path
    lists only route partitions with current capacity, which is ideal for reconciliation but would
    hide records pinned to a currently exhausted or paused route from a cleanup/classification
    pass. It deliberately performs a full canonical-prefix listing and should not be used by the
    recurring sweep.
    """
    if include_ineligible:
        return _load_snapshot_from_keys(
            storage,
            storage.list_objects(DEFERRED_PREFIX),
            deadline_at=deadline_at,
            should_stop=should_stop,
            read_workers=read_workers,
        )
    if reconcile_only:
        return load_reconcile_snapshot(
            storage,
            deadline_at=deadline_at,
            should_stop=should_stop,
            read_workers=read_workers,
        )
    if now is not None:
        current = now
    else:
        current = datetime.now(UTC)
    if _index_ready(storage):
        listing = _indexed_listing(storage, now=current)
        return _load_snapshot_from_keys(
            storage,
            ((deferred_key(key.rsplit("/", 1)[-1][:-5]), modified) for key, modified in listing),
            deadline_at=deadline_at,
            should_stop=should_stop,
            read_workers=read_workers,
        )
    # Canonical keys from a full-registry listing are already unique, so the de-dup in
    # `_load_snapshot_from_keys` is a harmless no-op here -- same helper, no duplicated loop.
    return _load_snapshot_from_keys(
        storage,
        storage.list_objects(DEFERRED_PREFIX),
        deadline_at=deadline_at,
        should_stop=should_stop,
        read_workers=read_workers,
    )


def repair_deferred_index(
    storage,
    *,
    now: datetime | None = None,
    unavailable: list[StorageReadUnavailable] | None = None,
    workers: int = SNAPSHOT_READ_WORKERS,
    progress_interval: int = 1000,
) -> int:
    """Rebuild pending pointers from canonical B2 records and atomically finish migration.

    The pass is idempotent. It intentionally lists the canonical prefix only when invoked by an
    operator/maintenance run; ordinary sweeps use the narrow index listings.
    Migration is marked complete only when every canonical read succeeds; an unavailable record
    leaves the full-list fallback active for the next run.
    """
    current = now or datetime.now(UTC)
    repaired = 0
    desired: set[str] = set()
    had_unavailable = False

    candidates = [
        key
        for key, _ in storage.list_objects(DEFERRED_PREFIX)
        if key.startswith(DEFERRED_PREFIX) and key.endswith(".json")
    ]
    total = len(candidates)
    if total > 0:
        print(f"llm-deferred-sweep: repair starting for {total} canonical records", flush=True)

    def _process_candidate(key: str) -> tuple[int, set[str], StorageReadUnavailable | None]:
        try:
            data = _read_json(storage, key)
        except StorageReadUnavailable as exc:
            return 0, set(), exc
        if not isinstance(data, Mapping):
            return 0, set(), None
        recipe_hash = key[len(DEFERRED_PREFIX) : -len(".json")]
        _write_index_strict(storage, data, recipe_hash)
        return 1, _index_keys(data, recipe_hash=recipe_hash), None

    started_at = datetime.now(UTC)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_process_candidate, key): key for key in candidates}
        for idx, future in enumerate(as_completed(futures), 1):
            count, keys, error = future.result()
            if error is not None:
                had_unavailable = True
                if unavailable is not None:
                    unavailable.append(error)
            repaired += count
            desired.update(keys)
            if progress_interval > 0 and (idx % progress_interval == 0 or idx == total):
                elapsed = (datetime.now(UTC) - started_at).total_seconds()
                rate = idx / elapsed if elapsed > 0 else 0.0
                pct = (idx / total * 100) if total > 0 else 100.0
                print(
                    f"llm-deferred-sweep: repair progress {idx}/{total} ({pct:.1f}%) "
                    f"[{elapsed:.0f}s elapsed, {rate:.1f} rec/s, repaired={repaired}]",
                    flush=True,
                )

    # Do not compact while any canonical record was unavailable: its existing pointer may be the
    # only route by which the next sweep can rediscover that record. Strict pointer writes happen
    # before compaction, so a failed write also leaves the old index available for dual-read.
    if not had_unavailable:
        for key, _ in storage.list_objects(DEFERRED_INDEX_PENDING_PREFIX):
            if key not in desired:
                try:
                    storage.delete(key)
                except Exception:  # noqa: BLE001 -- cleanup remains best-effort
                    pass
    prune_expired_failure_markers(storage, now=current)
    if not had_unavailable:
        _write_json(storage, DEFERRED_INDEX_MIGRATION_KEY, b'{"version": 2}\n')
    return repaired


def list_pending_deferred(storage) -> list[JobHandle]:
    """Every currently-pending record in the registry -- what the sweep processes."""
    return list(load_deferred_snapshot(storage).pending())


def prune_expired_deferred(
    storage, *, now: datetime | None = None, ttl_days: float = DEFAULT_TTL_DAYS
) -> int:
    """Delete registry records old enough to be considered abandoned. Applies to both pending and
    completed records -- a completed one nobody ever looks up again (e.g. a caller whose own
    recipe_hash changes every run) is just as much clutter.

    Never deletes a record before ``max(created_at + ttl_days, deadline_at)``: a caller that set
    its own longer deadline (deliberately waiting out something like a monthly cost cap) must not
    have its still-pending request silently vanish before that deadline arrives. Returns the
    number of records deleted.
    """
    return prune_expired_deferred_snapshot(
        storage, load_deferred_snapshot(storage), now=now, ttl_days=ttl_days
    )


def prune_expired_deferred_snapshot(
    storage,
    snapshot: DeferredSnapshot,
    *,
    now: datetime | None = None,
    ttl_days: float = DEFAULT_TTL_DAYS,
) -> int:
    """Prune records using an already-loaded snapshot, without a second registry traversal."""
    now = now or datetime.now(UTC)
    deleted = 0
    for entry in snapshot.entries:
        if entry.deleted:
            continue
        key, data = entry.key, entry.data
        if not isinstance(data, Mapping):
            continue
        created_raw = data.get("created_at")
        try:
            created_at = datetime.fromisoformat(created_raw) if created_raw else None
        except (TypeError, ValueError):
            created_at = None
        if created_at is None:
            continue  # can't judge age -- leave it rather than guess
        expires_at = created_at + timedelta(days=ttl_days)
        policy_data = data.get("policy")
        if isinstance(policy_data, Mapping):
            deadline_raw = policy_data.get("deadline_at")
            if deadline_raw:
                try:
                    expires_at = max(expires_at, datetime.fromisoformat(deadline_raw))
                except (TypeError, ValueError):
                    pass
        if now > expires_at:
            # The snapshot is intentionally reused across the sweep, but another caller may have
            # completed or re-deferred this key since it was loaded.  Bulk storage has no
            # conditional-delete primitive, so reread only expiry candidates and compare the
            # complete decoded body before releasing/deleting anything.
            if _read_json(storage, key) != data:
                continue
            _release_abandoned_reservation(storage, data, now=now)
            storage.delete(key)
            _best_effort_delete_index(storage, data, key[len(DEFERRED_PREFIX) : -len(".json")])
            entry.deleted = True
            deleted += 1
    return deleted


def purge_unsubmitted_deferred(storage, purpose: str, *, dry_run: bool = True) -> dict[str, int]:
    """Delete one purpose's pending records that never reached a dispatch Worker.

    A refusal is written as a pending record with a synthetic ``ref`` (see
    :data:`SYNTHETIC_DEFERRED_REF_PREFIXES`): nothing at the Worker owns it, and only a later
    submission of that exact recipe can settle it. When the producer has since changed how it
    builds that work -- for example a bundled title request naming several meetings at once -- the
    stored recipe can never be reused, and a sweep that re-submits it spends the old shape's
    ingress to answer chapters the new shape would answer in one call. Deleting the record makes
    the producer plan the work again in its current shape; every caller already treats an absent
    recipe as "not written yet".

    Only synthetic-refusal records of ``purpose`` are matched. A genuine submitted handle (a
    Worker job id) is left alone: deleting its record would orphan a job the Worker still owns and
    whose result would then be written for a recipe nothing reads. Completed records are untouched.

    The listing is the full canonical prefix (``include_ineligible``): the indexed path hides the
    route partitions with no current capacity, and a record pinned to an exhausted or paused route
    is exactly the kind of refusal a purge exists to clear.

    ``dry_run`` reports what would be deleted without writing anything. Returns counts: matched
    candidates, deleted records, submitted handles skipped, records rewritten during the scan, and
    the snapshot's size.
    """
    snapshot = load_deferred_snapshot(storage, include_ineligible=True)
    matched = deleted = submitted = rewritten = 0
    for entry in snapshot.entries:
        if entry.deleted or not isinstance(entry.data, Mapping):
            continue
        data = entry.data
        if data.get("status") != "pending":
            continue
        policy = data.get("policy")
        if not isinstance(policy, Mapping) or policy.get("purpose") != purpose:
            continue
        ref = data.get("ref")
        if not (isinstance(ref, str) and ref.startswith(SYNTHETIC_DEFERRED_REF_PREFIXES)):
            submitted += 1
            continue
        matched += 1
        if dry_run:
            continue
        recipe_hash = entry.key[len(DEFERRED_PREFIX) : -len(".json")]
        # A producer may write a submitted handle or a completion for this recipe at any moment and
        # bulk storage has no conditional delete, so hold the same placeholder lease canonical
        # writes take and compare the whole body inside it: a newer record survives untouched.
        with _deferred_record_lock(storage, recipe_hash):
            if _read_json(storage, entry.key) != data:
                rewritten += 1
                continue
            storage.delete(entry.key)
            _best_effort_delete_index(storage, data, recipe_hash)
            entry.deleted = True
            deleted += 1
    return {
        "matched": matched,
        "deleted": deleted,
        "submitted_left": submitted,
        "rewritten_left": rewritten,
        "listed": snapshot.listed_count,
        "unavailable": len(snapshot.unavailable_reads),
    }


def _release_abandoned_reservation(storage, data: Mapping[str, Any], *, now: datetime) -> None:
    """Best-effort: a still-``pending`` genuine dispatch handle (no ``deferred_request`` -- an
    actual in-flight Mistral submission, not a deferred-direct retry candidate) being pruned past
    its TTL means the Worker never produced a terminal response in 38+ days. Its ledger
    reservation (``llm_budget.py``) would otherwise sit in ``inflight`` forever, since a window
    rollover never clears it -- only an explicit settle/release does. Never raises: an unreleased
    reservation is a latent quota-accounting nit, not a reason to abort pruning."""
    if data.get("status") != "pending" or "policy" in data:
        return
    model = data.get("model")
    owner = data.get("owner")
    if not model or not owner:
        return
    try:
        from citypods.compute.llm_budget import release_route_reservation
        from citypods.compute.llm_policy import ROUTE_CANDIDATES, ROUTE_REGISTRY, canonical_model

        route_id = data.get("route_id")
        route = ROUTE_REGISTRY.get(route_id) if isinstance(route_id, str) else None
        if route is None:
            route = next(iter(ROUTE_CANDIDATES.get(canonical_model(model), ())), None)
        if route is None:
            return
        release_route_reservation(storage, owner, route.route_id or model, route=route, now=now)
    except Exception:  # noqa: BLE001 -- best-effort cleanup must never block pruning
        pass


__all__ = [
    "DEFAULT_TTL_DAYS",
    "DEFAULT_FAILURE_MARKER_TTL_DAYS",
    "DEFERRED_FAILURE_PREFIX",
    "DEFERRED_PREFIX",
    "DEFERRED_INDEX_PREFIX",
    "DeferredSnapshot",
    "DeferredSnapshotEntry",
    "MAX_TERMINAL_FAILURE_RETRIES",
    "clear_terminal_failure",
    "discard_terminal_failure",
    "discard_deferred",
    "needs_moments_replan",
    "discard_legacy_moments_request",
    "discard_completed_result",
    "deferred_key",
    "deferred_failure_key",
    "load_deferred_snapshot",
    "load_reconcile_snapshot",
    "look_up_v2_deferred_ref",
    "snapshot_deferred_handles",
    "load_v2_terminal_cursor",
    "list_pending_deferred",
    "look_up_deferred",
    "iter_pending_deferred",
    "prune_expired_deferred",
    "prune_expired_deferred_snapshot",
    "prune_expired_failure_markers",
    "purge_unsubmitted_deferred",
    "repair_deferred_index",
    "record_schema_correction",
    "schema_correction_attempted",
    "content_refused",
    "needs_split",
    "structurally_unadmissible",
    "structural_recovery_context",
    "terminal_failure_retry_allowed",
    "terminal_failure_budget_exhausted",
    "terminal_recovery_generation",
    "write_deferred",
    "write_v2_terminal_cursor",
]
