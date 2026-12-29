"""Durable recovery requests for queued interactive remedy classifications.

The interactive classifier waits for a priority-0 Worker job, then stops at its own deadline while
the Worker job stays queued. The deferred registry keeps the handle, but nothing consumes its
completed result unless another workflow run submits the exact same evidence. This module stores
the exact batch evidence and workflow context under ``state/remedy/interactive-recovery/`` so a
later scheduled pass can finish the original workflow without paying for a second model call.
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm_deferred import look_up_deferred
from citypods.storage.base import StorageReadUnavailable

RECOVERY_PREFIX = "state/remedy/interactive-recovery/"
RECOVERY_TTL_DAYS = 14.0


def recovery_key(base_recipe_hash: str, *, issue: str | None = None, apply: bool = True) -> str:
    """One key per evidence batch and workflow context (issue and apply choice)."""
    suffix = f"-i{issue or 'none'}-a{int(bool(apply))}"
    return f"{RECOVERY_PREFIX}{base_recipe_hash}{suffix}.json"


def _valid_issue(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.isascii() and value.isdecimal())


def _write_record(storage, key: str, payload: dict[str, Any]) -> None:
    with tempfile.TemporaryDirectory(prefix="citypods-remedy-recovery-") as directory:
        path = Path(directory) / "request.json"
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        storage.put_file(key, path, "application/json")


def save_recovery_request(
    storage,
    *,
    evidence: dict[str, Any],
    issue: str | None,
    apply: bool,
    digest: str | None = None,
) -> str | None:
    """Persist the exact batch evidence before a queued interactive call starts."""
    if storage is None or not hasattr(storage, "put_file") or not _valid_issue(issue):
        return None
    from citypods.audit_remedy import evidence_recipe_hash

    base = evidence_recipe_hash(evidence)
    key = recovery_key(base, issue=issue, apply=bool(apply))
    now = datetime.now(UTC).isoformat()
    payload = {
        "schema_version": 1,
        "base_recipe_hash": base,
        "evidence": evidence,
        "issue": issue,
        "apply": bool(apply),
        "digest": digest if isinstance(digest, str) else None,
        "created_at": now,
    }
    _write_record(storage, key, payload)
    return key


def mark_recovery_attempt(storage, record: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Record that a recovery pass tried this request, so the next pass rotates to others."""
    if storage is None or not hasattr(storage, "put_file"):
        return False
    key = record.get("key")
    if not isinstance(key, str) or not key:
        return False
    payload = {name: value for name, value in record.items() if name != "key"}
    payload["last_attempt_at"] = (now or datetime.now(UTC)).isoformat()
    _write_record(storage, key, payload)
    return True


def delete_recovery_request(
    storage,
    *,
    key: str | None = None,
    evidence: dict[str, Any] | None = None,
    base_recipe_hash: str | None = None,
    issue: str | None = None,
    apply: bool = True,
) -> bool:
    if storage is None or not hasattr(storage, "delete"):
        return False
    if key is None:
        base = base_recipe_hash
        if base is None and evidence is not None:
            from citypods.audit_remedy import evidence_recipe_hash

            base = evidence_recipe_hash(evidence)
        if not isinstance(base, str) or not base:
            return False
        key = recovery_key(base, issue=issue, apply=apply)
    if not isinstance(key, str) or not key.startswith(RECOVERY_PREFIX):
        return False
    storage.delete(key)
    return True


def load_recovery_requests(storage) -> list[dict[str, Any]]:
    """Read validated recovery requests in key order; malformed entries are ignored."""
    if storage is None or not hasattr(storage, "list_objects"):
        return []
    records = []
    with tempfile.TemporaryDirectory(prefix="citypods-remedy-recovery-load-") as directory:
        local = Path(directory) / "request.json"
        for key, _modified in sorted(storage.list_objects(RECOVERY_PREFIX)):
            if not isinstance(key, str) or not key.startswith(RECOVERY_PREFIX):
                continue
            if not key.endswith(".json"):
                continue
            try:
                if not storage.get_file(key, local):
                    continue
            except StorageReadUnavailable as exc:
                print(
                    f"remedy-interactive-recovery: unavailable object skipped key={exc.key}",
                    file=sys.stderr,
                )
                continue
            try:
                payload = json.loads(local.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict) or payload.get("schema_version") != 1:
                continue
            base = payload.get("base_recipe_hash")
            if not isinstance(base, str) or not base:
                continue
            if not isinstance(payload.get("evidence"), dict):
                continue
            if not _valid_issue(payload.get("issue")):
                continue
            if type(payload.get("apply")) is not bool:
                continue
            if payload.get("digest") is not None and not isinstance(payload["digest"], str):
                continue
            if payload.get("last_attempt_at") is not None and not isinstance(
                payload["last_attempt_at"], str
            ):
                continue
            records.append({**payload, "key": key})
    return records


def prune_expired_recovery_requests(
    storage,
    records: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    ttl_days: float = RECOVERY_TTL_DAYS,
) -> int:
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=ttl_days)
    deleted = 0
    for record in records:
        raw = record.get("created_at")
        try:
            created = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if created >= cutoff:
            continue
        key = record.get("key")
        if not isinstance(key, str) or not key:
            key = recovery_key(
                record["base_recipe_hash"],
                issue=record.get("issue"),
                apply=bool(record.get("apply")),
            )
        if delete_recovery_request(storage, key=key):
            deleted += 1
    return deleted


def ready_recovery_requests(
    storage, *, records: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Requests whose queued classification has a durable completed result and no pending peer."""
    ready = []
    for record in records if records is not None else load_recovery_requests(storage):
        base = record["base_recipe_hash"]
        outcomes = [
            look_up_deferred(storage, f"{base}-repair-0"),
            look_up_deferred(storage, f"{base}-repair-1"),
        ]
        if any(isinstance(outcome, JobHandle) for outcome in outcomes):
            continue
        if any(isinstance(outcome, JobResult) for outcome in outcomes):
            ready.append(record)
    return ready
