"""Offline decision batch coordinator over generation-conditional object storage.

Adapters must translate storage precondition failures into ``PreconditionFailed``. The coordinator
never retries a launch whose acknowledgement was lost: its admission remains fenced for explicit
reconciliation. Amounts are integer microdollars and caller-supplied billing-window allowances.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from citypods.judging.decision_batch import canonical_json, native_request, normalize_results


class PreconditionFailed(Exception):
    """A storage generation precondition did not match."""


class KarpoSubmissionRejected(Exception):
    """A direct Cloud Run submission returned an explicit authenticated rejection."""

    def __init__(self, status: int):
        if status not in (400, 401, 403, 404, 409, 422):
            raise ValueError("unsupported Cloud Run rejection")
        self.status = status
        super().__init__(f"Cloud Run submission rejected with HTTP {status}")


class ObjectStore(Protocol):
    def get(self, key: str, generation: int | None = None) -> tuple[bytes, int] | None: ...

    def put(self, key: str, data: bytes, if_generation_match: int) -> int: ...


class Launcher(Protocol):
    def launch(self, manifest_id: str, attempt_id: str, mode: str) -> str: ...


KARPO_MONTHLY_CAP_MICRODOLLARS = 8_000_000
# One-time raises for a named UTC/billing-zone month, so a burst bundle can be reserved; every
# other month keeps the recurring $8 gross cap (review/59). 2026-12: raised to $20 (was $10) so
# Karpo can clear the judge-eval moment backlog before the January reset.
KARPO_MONTHLY_CAP_OVERRIDES = {"2026-12": 20_000_000}


def monthly_cap_microdollars(window: str) -> int:
    """Gross Karpo cap for one ``YYYY-MM`` window (the recurring cap unless overridden)."""
    return KARPO_MONTHLY_CAP_OVERRIDES.get(window, KARPO_MONTHLY_CAP_MICRODOLLARS)


def _bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _immutable(store: ObjectStore, key: str, data: bytes) -> int:
    try:
        return store.put(key, data, 0)
    except PreconditionFailed:
        existing = store.get(key)
        if existing is None or existing[0] != data:
            raise ValueError("immutable object collision") from None
        return existing[1]


def _json(data: bytes) -> Any:
    return json.loads(
        data.decode("utf-8"),
        parse_constant=lambda x: (_ for _ in ()).throw(ValueError(f"non-finite JSON number: {x}")),
    )


def put_chunk(
    store: ObjectStore,
    rows: Sequence[Mapping[str, Any]],
    *,
    max_rows: int,
    max_bytes: int,
    max_estimated_tokens: int,
) -> dict[str, Any]:
    """Validate and create a bounded immutable request chunk; repeated calls converge."""
    if not rows or len(rows) > max_rows:
        raise ValueError("empty or oversized chunk")
    for row in rows:
        native_request(row)
    ordered = sorted(rows, key=lambda row: row["item_id"])
    ids = [row["item_id"] for row in ordered]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate item IDs")
    data = b"".join(_bytes(row) + b"\n" for row in ordered)
    if len(data) > max_bytes or (len(data) + 3) // 4 > max_estimated_tokens:
        raise ValueError("chunk exceeds size limit")
    data = gzip.compress(data, mtime=0)
    if len(data) > max_bytes:
        raise ValueError("compressed chunk exceeds size limit")
    digest = _hash(data)
    key = f"pending/{digest}.jsonl.gz"
    generation = _immutable(store, key, data)
    return {"key": key, "generation": generation, "sha256": digest, "count": len(ids)}


def _load_chunks(store: ObjectStore, chunks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for chunk in chunks:
        obj = store.get(chunk["key"], chunk["generation"])
        if obj is None or obj[1] != chunk["generation"] or _hash(obj[0]) != chunk["sha256"]:
            raise ValueError("chunk generation or digest mismatch")
        with gzip.GzipFile(fileobj=io.BytesIO(obj[0])) as source:
            expanded = source.read(64 * 1024 * 1024 + 1)
        if len(expanded) > 64 * 1024 * 1024:
            raise ValueError("expanded chunk exceeds hard limit")
        parsed = [_json(line) for line in expanded.splitlines()]
        if len(parsed) != chunk["count"]:
            raise ValueError("chunk count mismatch")
        for row in parsed:
            native_request(row)
        rows.extend(parsed)
    ids = [row["item_id"] for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate item IDs across chunks")
    return sorted(rows, key=lambda row: row["item_id"])


def seal_manifest(
    store: ObjectStore,
    chunks: Sequence[Mapping[str, Any]],
    *,
    model_revision: str,
    image_digest: str,
    settings: Mapping[str, Any],
    max_rows: int,
    max_bytes: int,
    max_estimated_tokens: int,
    gpu: str | None = None,
    kernel_cache: Mapping[str, Any] | None = None,
) -> str:
    """Create an immutable manifest pinned to chunk generations and runtime identity.

    ``gpu`` names the planned GPU class and ``kernel_cache`` pins an authenticated compile cache
    (``citypods.gpu_launch.kernel_cache``); both are omitted when unset so earlier manifests keep
    their identity.
    """
    if not chunks or not model_revision or not image_digest:
        raise ValueError("manifest needs inputs and runtime identity")
    rows = _load_chunks(store, chunks)
    data = b"".join(_bytes(row) + b"\n" for row in rows)
    if not rows or len(rows) > max_rows or len(data) > max_bytes:
        raise ValueError("manifest exceeds size limit")
    if (len(data) + 3) // 4 > max_estimated_tokens:
        raise ValueError("manifest exceeds token estimate")
    manifest = {
        "schema_version": 1,
        "chunks": sorted((dict(c) for c in chunks), key=lambda c: c["key"]),
        "item_ids": [row["item_id"] for row in rows],
        "model_revision": model_revision,
        "image_digest": image_digest,
        "settings": dict(settings),
    }
    if gpu is not None:
        manifest["gpu"] = gpu
    if kernel_cache is not None:
        manifest["kernel_cache"] = dict(kernel_cache)
    payload = _bytes(manifest)
    identity = _hash(payload)
    _immutable(store, f"manifests/{identity}.json", payload)
    return identity


def _manifest(store: ObjectStore, manifest_id: str) -> dict[str, Any]:
    obj = store.get(f"manifests/{manifest_id}.json")
    if obj is None or _hash(obj[0]) != manifest_id:
        raise ValueError("missing or corrupt manifest")
    manifest = _json(obj[0])
    rows = _load_chunks(store, manifest["chunks"])
    if manifest["item_ids"] != [row["item_id"] for row in rows]:
        raise ValueError("manifest item IDs mismatch")
    return manifest


def migrate_admission_v2(store: ObjectStore) -> None:
    """Migrate a drained legacy ledger in one generation-conditional write."""
    key = "dispatch/admission.json"
    obj = store.get(key)
    if obj is None:
        state = {
            "schema_version": 1,
            "spent": {},
            "attempts": [],
            "selected": {},
            "outstanding": None,
        }
        generation = 0
    else:
        state = _json(obj[0])
        generation = obj[1]
    if not isinstance(state, dict):
        raise ValueError("invalid admission ledger")
    if state.get("schema_version") == 2:
        return
    if state.get("schema_version") != 1 or state.get("outstanding") is not None:
        raise ValueError("legacy admission ledger must be drained before migration")
    state.pop("outstanding", None)
    state.update(
        {
            "schema_version": 2,
            "outstanding_by_model": {},
            "last_launch_utc_day": {},
            "reservations_by_attempt": {},
        }
    )
    store.put(key, _bytes(state), generation)


# Launches each Karpo model may make in one UTC day; the monthly cap still binds. One a day since
# 2026-12-30 (review/59): each launch pays 1.5 to 2 minutes of startup and weight loading.
KARPO_MAX_LAUNCHES_PER_DAY = 1


def karpo_launches_on(state: Mapping[str, Any], model: str, day: str) -> int:
    """Launches the ledger records for ``model`` on ``day``."""
    last = state.get("last_launch_utc_day")
    if not isinstance(last, dict) or last.get(model) != day:
        return 0
    row = (state.get("launch_count_by_model") or {}).get(model)
    # A ledger written before the count existed recorded exactly one launch that day.
    return row["count"] if isinstance(row, dict) and row.get("utc_day") == day else 1


def reserve_and_launch(
    store: ObjectStore,
    launcher: Launcher,
    manifest_id: str,
    attempt_id: str,
    *,
    reservations: Mapping[str, int],
    mode: str,
    allowances: Mapping[str, int],
    verify_image: Callable[[str], None] | None = None,
    karpo: Mapping[str, Any] | None = None,
) -> str:
    """Reserve all potentially billed windows by CAS, then launch once.

    A launcher exception or failure to persist its acknowledgement leaves the reservation and
    outstanding attempt fenced. Reconciliation requires explicit external evidence.
    """
    manifest = _manifest(store, manifest_id)
    if karpo is not None:
        return _reserve_karpo(
            store,
            launcher,
            manifest,
            manifest_id,
            attempt_id,
            reservations,
            mode,
            allowances,
            verify_image,
            karpo,
        )
    if manifest["settings"].get("launch_mode") != mode:
        raise ValueError("launch mode does not match manifest")
    if mode not in ("regular", "delayed"):
        raise ValueError("unsupported execution mode")
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", attempt_id)
        or not reservations
        or set(reservations) - set(allowances)
    ):
        raise ValueError("attempt and window reservations required")
    for window, amount in reservations.items():
        if (
            type(amount) is not int
            or amount <= 0
            or type(allowances[window]) is not int
            or allowances[window] < 0
        ):
            raise ValueError("invalid reservation or allowance")
    key = "dispatch/admission.json"
    obj = store.get(key)
    generation = obj[1] if obj else 0
    state = _json(obj[0]) if obj else {"schema_version": 1, "spent": {}, "outstanding": None}
    if state.get("schema_version") != 1:
        raise ValueError("legacy launcher requires a schema 1 admission ledger")
    if state["outstanding"] is not None:
        raise ValueError("an execution is outstanding or requires reconciliation")
    if attempt_id in state.setdefault("attempts", []):
        raise ValueError("attempt ID already used")
    if manifest_id in state.get("selected", {}):
        raise ValueError("manifest already has a selected result")
    state["attempts"].append(attempt_id)
    spent = state["spent"]
    if any(spent.get(w, 0) + amount > allowances[w] for w, amount in reservations.items()):
        raise ValueError("allowance exhausted")
    if verify_image is not None:
        verify_image(manifest["image_digest"])
    for window, amount in reservations.items():
        spent[window] = spent.get(window, 0) + amount
    state["outstanding"] = {
        "manifest_id": manifest_id,
        "attempt_id": attempt_id,
        "reservations": dict(reservations),
        "mode": mode,
        "operation": None,
    }
    generation = store.put(key, _bytes(state), generation)
    operation = launcher.launch(manifest_id, attempt_id, mode)
    if not isinstance(operation, str) or not operation:
        raise ValueError("launch acknowledgement missing")
    state["outstanding"]["operation"] = operation
    store.put(key, _bytes(state), generation)
    return operation


def _reserve_karpo(
    store: ObjectStore,
    launcher: Launcher,
    manifest: Mapping[str, Any],
    manifest_id: str,
    attempt_id: str,
    reservations: Mapping[str, int],
    mode: str,
    allowances: Mapping[str, int],
    verify_image: Callable[[str], None] | None,
    karpo: Mapping[str, Any],
) -> str:
    """CAS-reserve a fenced attempt once; an ambiguous submit stays reserved."""
    keys = {
        "model",
        "claim_id",
        "utc_day",
        "purpose",
        "job",
        "timeout",
        "image_digest",
        "ancillary_microdollars",
    }
    if not isinstance(karpo, Mapping) or set(karpo) != keys:
        raise ValueError("invalid Karpo reservation")
    model, purpose = karpo["model"], karpo["purpose"]
    job_name = {
        "karpo-9b-fp8": "citypods-karpo-9b-fp8-l4",
        "karpo-12b-fp8": "citypods-karpo-12b-fp8-l4",
    }.get(model)
    timeout = karpo["timeout"]
    claim_id = karpo["claim_id"]
    ancillary = karpo["ancillary_microdollars"]
    batch = manifest.get("settings", {}).get("karpo", {})
    if (
        job_name is None
        or purpose not in ("canary", "live")
        or mode != "delayed"
        or not isinstance(claim_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", claim_id)
        or not isinstance(attempt_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", attempt_id)
        or type(timeout) is not int
        or timeout < 30
        or timeout > 3600
        or timeout % 30
        or type(ancillary) is not int
        or ancillary < 0
        or ancillary > 8_000_000
        or not isinstance(karpo["job"], str)
        or not re.fullmatch(
            rf"projects/[a-z0-9-]+/locations/us-east4/jobs/{job_name}", karpo["job"]
        )
        or not isinstance(karpo["image_digest"], str)
        or not re.fullmatch(r"sha256:[a-f0-9]{64}", karpo["image_digest"])
        or manifest.get("image_digest") != karpo["image_digest"]
        or batch.get("model") != model
        or batch.get("claim_id") != claim_id
        or batch.get("mode") != purpose
        or batch.get("utc_day") != karpo["utc_day"]
        or manifest.get("settings", {}).get("launch_mode") != "delayed"
        or verify_image is None
    ):
        raise ValueError("Karpo reservation does not match its manifest or job")

    def current_windows() -> set[str]:
        now = datetime.now(UTC)
        if karpo["utc_day"] != now.date().isoformat():
            raise ValueError("Karpo claim day no longer matches UTC")
        result = {
            stamp.astimezone(zone).strftime("%Y-%m")
            for stamp in (now, now + timedelta(hours=24))
            for zone in (UTC, ZoneInfo("America/Los_Angeles"))
        }
        return result | ({"karpo-canary"} if purpose == "canary" else set())

    windows = current_windows()
    amount = ((timeout + 60) * 2907 + 9) // 10
    if set(reservations) != windows or any(
        type(reservations[w]) is not int
        or reservations[w] != amount
        or type(allowances.get(w)) is not int
        or allowances[w] < 0
        or allowances[w]
        > (
            4_000_000 - ancillary
            if w == "karpo-canary"
            else monthly_cap_microdollars(w) - max(2_000_000, ancillary)
        )
        for w in windows
    ):
        raise ValueError("invalid Karpo budget windows or reservation")
    verify_image(karpo["image_digest"])
    key = "dispatch/admission.json"
    for _ in range(10):
        if current_windows() != windows:
            raise ValueError("Karpo billing windows changed before reservation")
        obj = store.get(key)
        if obj is None:
            raise ValueError("schema 2 admission ledger is required")
        state = _json(obj[0])
        if state.get("schema_version") != 2:
            raise ValueError("schema 2 admission ledger is required")
        slots, days = state["outstanding_by_model"], state["last_launch_utc_day"]
        attempts = state["reservations_by_attempt"]
        launched = karpo_launches_on(state, model, karpo["utc_day"])
        if slots.get(model) or launched >= KARPO_MAX_LAUNCHES_PER_DAY:
            raise ValueError("Karpo model slot or UTC launch day is already used")
        if attempt_id in attempts or attempt_id in state.get("attempts", []):
            raise ValueError("Karpo attempt ID already used")
        if manifest_id in state.get("selected", {}):
            raise ValueError("manifest already has a selected result")
        carried = False
        for active_id in slots.values():
            prior = attempts.get(active_id)
            if not isinstance(prior, dict) or not isinstance(prior.get("allocations"), dict):
                raise ValueError("unresolved Karpo allocation is unknown")
            original_amounts = {
                value for window, value in prior["allocations"].items() if window != "karpo-canary"
            }
            if len(original_amounts) != 1 or any(
                type(value) is not int or value <= 0 for value in original_amounts
            ):
                raise ValueError("unresolved Karpo allocation is invalid")
            prior_amount = original_amounts.pop()
            carry = prior.setdefault("carry_allocations", {})
            if not isinstance(carry, dict):
                raise ValueError("invalid Karpo carry allocations")
            for window in windows - {"karpo-canary"}:
                if window not in prior["allocations"] and window not in carry:
                    carry[window] = prior_amount
                    state["spent"][window] = state["spent"].get(window, 0) + prior_amount
                    carried = True
        hold_reason = None
        if purpose == "canary":
            prior_canary = [
                prior.get("ancillary_microdollars")
                for prior in attempts.values()
                if prior.get("mode") == "canary"
            ]
            if any(type(value) is not int or value < 0 for value in prior_canary):
                raise ValueError("canary ancillary projection is unknown")
            if allowances["karpo-canary"] > 4_000_000 - max([ancillary, *prior_canary]):
                hold_reason = "canary ancillary projection reduces execution allowance"
        for window in windows - {"karpo-canary"}:
            prior_projections = []
            for prior in attempts.values():
                if window not in prior.get("allocations", {}) and window not in prior.get(
                    "carry_allocations", {}
                ):
                    continue
                projection = prior.get("ancillary_microdollars")
                if type(projection) is not int or projection < 0:
                    raise ValueError("ancillary projection is unknown")
                prior_projections.append(projection)
            effective = max([2_000_000, ancillary, *prior_projections])
            if allowances[window] > monthly_cap_microdollars(window) - effective:
                hold_reason = "ancillary projection reduces execution allowance"
        if any(state["spent"].get(w, 0) + amount > allowances[w] for w in windows):
            hold_reason = "allowance exhausted"
        if hold_reason:
            if carried:
                try:
                    store.put(key, _bytes(state), obj[1])
                except PreconditionFailed:
                    continue
            raise ValueError(hold_reason)
        state.setdefault("attempts", []).append(attempt_id)
        for window in windows:
            state["spent"][window] = state["spent"].get(window, 0) + amount
        attempts[attempt_id] = {
            "model": model,
            "claim_id": claim_id,
            "manifest_id": manifest_id,
            "utc_day": karpo["utc_day"],
            "mode": purpose,
            "job": karpo["job"],
            "timeout": timeout,
            "image_digest": karpo["image_digest"],
            "ancillary_microdollars": ancillary,
            "allocations": dict(reservations),
            "carry_allocations": {},
            "state": "reserved",
        }
        slots[model] = attempt_id
        days[model] = karpo["utc_day"]
        counts = state.setdefault("launch_count_by_model", {})
        counts[model] = {"utc_day": karpo["utc_day"], "count": launched + 1}
        try:
            store.put(key, _bytes(state), obj[1])
            break
        except PreconditionFailed:
            continue
    else:
        raise PreconditionFailed("Karpo admission repeatedly changed")
    try:
        execution = launcher.launch(manifest_id, attempt_id, mode)
    except KarpoSubmissionRejected as exc:
        _record_karpo_rejection(store, model, claim_id, attempt_id, manifest_id, exc.status)
        raise
    if not isinstance(execution, str) or not re.fullmatch(
        re.escape(karpo["job"]) + r"/executions/[A-Za-z0-9_-]{1,128}", execution
    ):
        raise ValueError("launch acknowledgement missing")
    observe_karpo_execution(
        store,
        model=model,
        claim_id=claim_id,
        attempt_id=attempt_id,
        manifest_id=manifest_id,
        execution=execution,
    )
    return execution


def _record_karpo_rejection(store, model, claim_id, attempt_id, manifest_id, status):
    key = "dispatch/admission.json"
    for _ in range(10):
        obj = store.get(key)
        if obj is None:
            raise ValueError("Karpo admission ledger disappeared")
        state = _json(obj[0])
        attempt = state.get("reservations_by_attempt", {}).get(attempt_id)
        if (
            state.get("schema_version") != 2
            or not isinstance(attempt, dict)
            or state.get("outstanding_by_model", {}).get(model) != attempt_id
            or attempt.get("model") != model
            or attempt.get("claim_id") != claim_id
            or attempt.get("manifest_id") != manifest_id
            or attempt.get("execution") is not None
        ):
            raise ValueError("Karpo rejection does not match the reservation")
        rejection = {"http_status": status}
        if attempt.get("rejection") not in (None, rejection):
            raise ValueError("conflicting Karpo rejection")
        if attempt.get("rejection") == rejection:
            return
        attempt["rejection"] = rejection
        try:
            store.put(key, _bytes(state), obj[1])
            return
        except PreconditionFailed:
            continue
    raise PreconditionFailed("Karpo rejection repeatedly changed")


def observe_karpo_execution(
    store: ObjectStore,
    *,
    model: str,
    claim_id: str,
    attempt_id: str,
    manifest_id: str,
    execution: str,
) -> str:
    """Attach a positively matched execution without overwriting another model's state."""
    key = "dispatch/admission.json"
    for _ in range(10):
        obj = store.get(key)
        if obj is None:
            raise ValueError("Karpo admission ledger disappeared")
        state = _json(obj[0])
        attempt = state.get("reservations_by_attempt", {}).get(attempt_id)
        if (
            state.get("schema_version") != 2
            or not isinstance(attempt, dict)
            or state.get("outstanding_by_model", {}).get(model) != attempt_id
            or attempt.get("model") != model
            or attempt.get("claim_id") != claim_id
            or attempt.get("manifest_id") != manifest_id
            or not isinstance(attempt.get("job"), str)
            or not isinstance(execution, str)
            or not re.fullmatch(
                re.escape(attempt["job"]) + r"/executions/[A-Za-z0-9_-]{1,128}", execution
            )
        ):
            raise ValueError("Karpo attempt fence changed")
        if attempt.get("execution") not in (None, execution):
            raise ValueError("Karpo execution acknowledgement conflicts")
        if attempt.get("execution") == execution and attempt.get("state") == "submitted":
            return "replay"
        attempt["execution"], attempt["state"] = execution, "submitted"
        try:
            store.put(key, _bytes(state), obj[1])
            return "applied"
        except PreconditionFailed:
            continue
    raise PreconditionFailed("Karpo acknowledgement repeatedly changed")


def collect(store: ObjectStore, manifest_id: str, attempt_id: str) -> str:
    """Verify a generation-pinned complete output and create an immutable evaluation receipt."""
    manifest = _manifest(store, manifest_id)
    rows = _load_chunks(store, manifest["chunks"])
    prefix = f"attempts/{manifest_id}/{attempt_id}"
    completion_obj = store.get(f"{prefix}/completion.json")
    if completion_obj is None:
        raise ValueError("completion missing")
    completion = _json(completion_obj[0])
    if (
        completion.get("schema_version") != 1
        or completion.get("manifest_id") != manifest_id
        or completion.get("attempt_id") != attempt_id
        or completion.get("key") != f"{prefix}/result.jsonl.gz"
    ):
        raise ValueError("completion identity mismatch")
    claim_obj = store.get(f"{prefix}/claim.json")
    if claim_obj is None:
        raise ValueError("claim missing")
    claim = _json(claim_obj[0])
    if claim != {
        "schema_version": 1,
        "manifest_id": manifest_id,
        "attempt_id": attempt_id,
        "execution_id": completion.get("execution_id"),
    } or not completion.get("execution_id"):
        raise ValueError("claim identity mismatch")
    obj = store.get(completion["key"], completion["generation"])
    if obj is None or obj[1] != completion["generation"] or _hash(obj[0]) != completion["sha256"]:
        raise ValueError("output generation or digest mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(obj[0])) as source:
        expanded = source.read(64 * 1024 * 1024 + 1)
    if len(expanded) > 64 * 1024 * 1024:
        raise ValueError("expanded output exceeds hard limit")
    output = [_json(line) for line in expanded.splitlines()]
    if len(output) != completion["count"] or len(output) != len(rows):
        raise ValueError("output count mismatch")
    native = []
    for result in output:
        if result.get("schema_version") != 1 or type(result.get("schema_version")) is not int:
            raise ValueError("invalid result schema")
        if result.get("status") == "ok":
            if set(result) - {"schema_version", "item_id", "status", "answer", "input_tokens"}:
                raise ValueError("unexpected result field")
            reply: dict[str, Any] = {"answers": {result["item_id"]: result["answer"]}}
            if "input_tokens" in result:
                reply["usage"] = {"input_tokens": result["input_tokens"]}
            native.append(reply)
        else:
            if set(result) != {"schema_version", "item_id", "status"}:
                raise ValueError("invalid error result")
            native.append({"item_id": result["item_id"], "status": result["status"]})
    if normalize_results(rows, native) != output:
        raise ValueError("output is not canonical request order")
    key = "dispatch/admission.json"
    state_obj = store.get(key)
    if state_obj is None:
        raise ValueError("admission missing")
    state = _json(state_obj[0])
    if state.get("schema_version") == 2:
        receipt = {
            "schema_version": 1,
            "manifest_id": manifest_id,
            "attempt_id": attempt_id,
            "completion_generation": completion_obj[1],
            "completion_sha256": _hash(completion_obj[0]),
            "output": {
                "key": completion["key"],
                "generation": completion["generation"],
                "sha256": completion["sha256"],
                "count": completion["count"],
            },
        }
        payload = _bytes(receipt)
        receipt_id = _hash(payload)
        selection = {"attempt_id": attempt_id, "completion_sha256": _hash(completion_obj[0])}
        for _ in range(10):
            attempt = state.get("reservations_by_attempt", {}).get(attempt_id)
            model = attempt.get("model") if isinstance(attempt, dict) else None
            execution = attempt.get("execution") if isinstance(attempt, dict) else None
            if (
                not isinstance(model, str)
                or state.get("outstanding_by_model", {}).get(model) != attempt_id
                or attempt.get("manifest_id") != manifest_id
                or not isinstance(execution, str)
                or execution.rsplit("/", 1)[-1] != completion.get("execution_id")
            ):
                raise ValueError("Karpo completion does not match the active execution")
            selected = state.setdefault("selected", {})
            if selected.get(manifest_id) not in (None, selection):
                raise ValueError("another attempt was selected")
            if attempt.get("terminal_receipt_id") not in (None, receipt_id):
                raise ValueError("another receipt was selected")
            _immutable(store, f"receipts/{receipt_id}.json", payload)
            if (
                selected.get(manifest_id) == selection
                and attempt.get("terminal_receipt_id") == receipt_id
            ):
                return receipt_id
            selected[manifest_id] = selection
            attempt["terminal_receipt_id"] = receipt_id
            try:
                store.put(key, _bytes(state), state_obj[1])
                return receipt_id
            except PreconditionFailed:
                state_obj = store.get(key)
                if state_obj is None:
                    raise ValueError("admission missing") from None
                state = _json(state_obj[0])
                if state.get("schema_version") != 2:
                    raise ValueError("admission schema changed") from None
        raise PreconditionFailed("Karpo receipt selection repeatedly changed")
    selected = state.setdefault("selected", {})
    selection = {"attempt_id": attempt_id, "completion_sha256": _hash(completion_obj[0])}
    selected_attempt = selected.get(manifest_id)
    if selected_attempt is not None and selected_attempt != selection:
        raise ValueError("another attempt was selected")
    if selected_attempt is None:
        outstanding = state.get("outstanding")
        if (
            not isinstance(outstanding, dict)
            or outstanding.get("manifest_id") != manifest_id
            or outstanding.get("attempt_id") != attempt_id
        ):
            raise ValueError("attempt is not outstanding")
        selected[manifest_id] = selection
        state["outstanding"] = None
        store.put(key, _bytes(state), state_obj[1])
    receipt = {
        "schema_version": 1,
        "manifest_id": manifest_id,
        "attempt_id": attempt_id,
        "completion_generation": completion_obj[1],
        "completion_sha256": _hash(completion_obj[0]),
        "output": {
            "key": completion["key"],
            "generation": completion["generation"],
            "sha256": completion["sha256"],
            "count": completion["count"],
        },
    }
    payload = _bytes(receipt)
    receipt_id = _hash(payload)
    _immutable(store, f"receipts/{receipt_id}.json", payload)
    return receipt_id


def settle_failed(store: ObjectStore, manifest_id: str, attempt_id: str) -> None:
    """Release a definitively failed attempt, retaining its full reserved charge.

    The caller must establish terminal failure through the provider before invoking this function.
    Ambiguous submissions are not eligible.
    """
    key = "dispatch/admission.json"
    obj = store.get(key)
    if obj is None:
        raise ValueError("admission missing")
    state = _json(obj[0])
    active = state.get("outstanding")
    if (
        not isinstance(active, dict)
        or active.get("manifest_id") != manifest_id
        or active.get("attempt_id") != attempt_id
    ):
        raise ValueError("attempt is not outstanding")
    state["outstanding"] = None
    store.put(key, _bytes(state), obj[1])


def fence_unreserved_karpo(
    store: ObjectStore, *, model: str, claim_id: str, attempt_id: str
) -> str:
    """Prevent reservation of a bound attempt before returning its entire claim to queue."""
    if (
        model not in ("karpo-9b-fp8", "karpo-12b-fp8")
        or not isinstance(claim_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", claim_id)
        or not isinstance(attempt_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", attempt_id)
    ):
        raise ValueError("invalid Karpo unreserved fence")
    key = "dispatch/admission.json"
    for _ in range(10):
        obj = store.get(key)
        if obj is None:
            raise ValueError("schema 2 admission ledger is required")
        state = _json(obj[0])
        if state.get("schema_version") != 2:
            raise ValueError("schema 2 admission ledger is required")
        reservations = state.get("reservations_by_attempt")
        attempts = state.get("attempts")
        if not isinstance(reservations, dict) or not isinstance(attempts, list):
            raise ValueError("invalid Karpo admission ledger")
        if attempt_id in reservations or any(
            isinstance(item, dict) and item.get("claim_id") == claim_id
            for item in reservations.values()
        ):
            raise ValueError("Karpo claim has a reservation")
        if attempt_id in attempts:
            return "replay"
        attempts.append(attempt_id)
        try:
            store.put(key, _bytes(state), obj[1])
            return "applied"
        except PreconditionFailed:
            continue
    raise PreconditionFailed("Karpo unreserved fence repeatedly changed")


def finalize_karpo(
    store: ObjectStore,
    *,
    model: str,
    claim_id: str,
    attempt_id: str,
    manifest_id: str,
    execution: str | None,
    receipt_id: str | None,
    settlement_status: str,
    actual_microdollars: int | None = None,
    usage_metrics: dict[str, float] | None = None,
) -> str:
    """Clear a model slot only after its matching DO terminal operation has succeeded."""
    if settlement_status not in ("applied", "replay"):
        raise ValueError("DO settlement is not confirmed")
    key = "dispatch/admission.json"
    for _ in range(10):
        obj = store.get(key)
        if obj is None:
            raise ValueError("admission missing")
        state = _json(obj[0])
        if state.get("schema_version") != 2:
            raise ValueError("schema 2 admission ledger is required")
        attempt = state.get("reservations_by_attempt", {}).get(attempt_id)
        if (
            not isinstance(attempt, dict)
            or attempt.get("model") != model
            or attempt.get("claim_id") != claim_id
            or attempt.get("manifest_id") != manifest_id
            or attempt.get("execution") != execution
            or attempt.get("terminal_receipt_id") != receipt_id
            or (
                execution is None
                and (
                    receipt_id is not None
                    or not isinstance(attempt.get("rejection"), dict)
                    or attempt["rejection"].get("http_status") not in (400, 401, 403, 404, 409, 422)
                )
            )
        ):
            raise ValueError("Karpo finalization does not match the attempt")
        target = "finished" if receipt_id is not None else "failed"
        slot = state.get("outstanding_by_model", {}).get(model)
        if slot is None and attempt.get("state") == target:
            return "replay"
        if slot != attempt_id or attempt.get("state") not in ("reserved", "submitted"):
            raise ValueError("Karpo attempt is not outstanding")
        attempt["state"] = target
        if (
            target == "finished"
            and type(actual_microdollars) is int
            and actual_microdollars > 0
            and isinstance(attempt.get("allocations"), dict)
        ):
            attempt.setdefault("original_allocations", dict(attempt["allocations"]))
            attempt["allocations"] = {
                window: min(int(reserved), actual_microdollars)
                for window, reserved in attempt["original_allocations"].items()
            }
            attempt["reconciled_microdollars"] = actual_microdollars
            if isinstance(usage_metrics, dict):
                attempt["monitoring_usage"] = dict(usage_metrics)
        del state["outstanding_by_model"][model]
        try:
            store.put(key, _bytes(state), obj[1])
            return "applied"
        except PreconditionFailed:
            continue
    raise PreconditionFailed("Karpo finalization repeatedly changed")
