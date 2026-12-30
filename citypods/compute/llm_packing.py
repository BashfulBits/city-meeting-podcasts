"""The packet outcome record (review/78 §4.4, §8.1): did the work get done, at what size and cost?

One payload-free row per settled dispatch job: what was packed, and how the Worker finished it. No
prompts, replies or credentials. Rows from one poll are written as one object under
``llm_packing/<utc day>/``; the same job may be observed twice, so readers de-duplicate by
``job_id``.

A row with no ``kind`` is such an outcome row. A ``valid`` row (§10.3) is written later by the
producer and says how many of a recipe's items it accepted; readers take the union of ``parts``
per ``recipe_hash``, the later value winning, so a result collected over several passes adds up and
a replay does not count twice.

The prefix sits outside ``state/`` on purpose: the durable-state sync reaps any ``state/`` object a
full run has no local copy of.

Writing a row is never worth failing a run over, so every storage error here is logged and dropped.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PREFIX = "llm_packing/"
# What a packer says about its own packet, in ``InferenceJob.inputs["packet"]``.
PACKET_FIELDS = ("items", "parent_recipe", "split_depth", "rung")
# What the Worker's poll answer says about a settled job.
_WORKER_FIELDS = (
    "purpose",
    "input_token_estimate",
    "max_output_token_estimate",
    "attempts",
    "route_id",
    "busy_ms",
    "response_timeout_routes",
    "size_excluded_routes",
    "terminal_reason",
)


def packet_facts(inputs: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The allowlisted packet facts a job's inputs carry, or ``None``."""
    packet = (inputs or {}).get("packet")
    if not isinstance(packet, Mapping):
        return None
    facts = {key: packet[key] for key in PACKET_FIELDS if packet.get(key) is not None}
    return facts or None


def splittable(inputs: Mapping[str, Any] | None) -> bool:
    """Whether the job's producer can still make this packet smaller."""
    packet = (inputs or {}).get("packet")
    return isinstance(packet, Mapping) and bool(packet.get("splittable"))


def outcome_row(
    *,
    recipe_hash: str,
    job_id: str,
    result: str,
    status: Mapping[str, Any],
    packet: Mapping[str, Any] | None = None,
    usage: Mapping[str, Any] | None = None,
    answered_items: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build one row. An older Worker's status simply leaves its fields ``None``."""
    usage = usage if isinstance(usage, Mapping) else {}
    return {
        "at": (now or datetime.now(UTC)).isoformat(),
        "recipe_hash": recipe_hash,
        "job_id": job_id,
        "result": result,
        **{key: status.get(key) for key in _WORKER_FIELDS},
        **{key: (packet or {}).get(key) for key in PACKET_FIELDS},
        "answered_items": answered_items,
        "input_tokens": usage.get("prompt_tokens"),
        "output_tokens": usage.get("completion_tokens"),
    }


class ValidItems:
    """One pass's accepted-item counts, written as one object (review/78 §10.3).

    ``part`` names the slice of a recipe the caller finished: a judge's question id, or the episode
    of a title or locator result. Counts and ids only, never a title or a reply.
    """

    def __init__(self) -> None:
        self._parts: dict[str, dict[str, int]] = {}
        self._abstained: dict[str, dict[str, int]] = {}

    def add(self, recipe_hash: str, part: str, valid: int, *, abstained: int = 0) -> None:
        if not recipe_hash:
            return
        parts = self._parts.setdefault(recipe_hash, {})
        parts[part] = max(parts.get(part, 0), valid)
        if abstained:
            self._abstained.setdefault(recipe_hash, {})[part] = abstained

    def rows(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        at = (now or datetime.now(UTC)).isoformat()
        return [
            {
                "kind": "valid",
                "at": at,
                "recipe_hash": recipe,
                "parts": parts,
                "abstained": self._abstained.get(recipe, {}),
            }
            for recipe, parts in self._parts.items()
        ]

    def write(self, storage: Any) -> None:
        """Write what was counted and start over. Failures are logged, never raised."""
        write_rows(storage, self.rows())
        self._parts, self._abstained = {}, {}


def write_rows(storage: Any, rows: Sequence[Mapping[str, Any]]) -> None:
    """Write one poll's rows as a single object. Failures are logged, never raised."""
    if storage is None or not rows:
        return
    now = datetime.now(UTC)
    run = os.environ.get("GITHUB_RUN_ID") or "local"
    key = f"{PREFIX}{now.date().isoformat()}/{run}-{uuid.uuid4().hex}.jsonl"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rows.jsonl"
            path.write_text(
                "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8"
            )
            storage.put_file(key, path, "application/x-ndjson")
    except Exception as exc:  # noqa: BLE001 -- a lost record must not fail the run
        print(f"llm-packing: could not write {len(rows)} outcome row(s): {type(exc).__name__}")
