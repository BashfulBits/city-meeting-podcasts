#!/usr/bin/env python3
"""Release recipes blocked for good by failures that other routes, or a smaller packet, can fix.

Before "every eligible route gets a turn" (review/78), three invalid replies, output cuts or
response timeouts blocked a recipe permanently, often after trying only some of its routes; a
reply fault fixed since leaves a recipe blocked the same way. This resets those markers so the next
producer run submits the recipe again. The reset carries a new ``retry_generation``, which gives the
submission a new Worker idempotency key: an identical request under the old key only returns the old
failed job. Reports what it would release unless ``--apply`` is given.
"""

from __future__ import annotations

import argparse
import json
import uuid
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from citypods.compute.llm_deferred import (
    DEFERRED_FAILURE_PREFIX,
    _deferred_record_lock,
    _read_json,
    _write_json,
)
from citypods.storage import StorageReadUnavailable, make_storage


def releasable(marker: object) -> str:
    """The failure kind of a permanently blocked marker this rollout may release, or ``""``."""
    if not isinstance(marker, Mapping) or marker.get("status") != "exhausted":
        return ""
    # A dispatch failure may carry its class only in the diagnostic (response timeouts do).
    diagnostic = marker.get("diagnostic")
    nested = diagnostic.get("failure_class") if isinstance(diagnostic, Mapping) else None
    failure_class = str(marker.get("failure_class") or nested or "")
    if failure_class.startswith("structured_output_"):
        return failure_class
    if failure_class in {"output_budget_exhausted", "provider_response_timeout"}:
        return failure_class
    if marker.get("last_error_type") == "LLMStructuredOutputError":
        return "structured_output_rejected"
    return ""


# There are tens of thousands of markers, nearly all kept: read serially, a run outlasts its job.
READ_WORKERS = 32


def release(storage, *, apply: bool = False, limit: int = 0) -> Counter:
    counts: Counter = Counter()
    keys = [key for key, _modified in storage.list_objects(DEFERRED_FAILURE_PREFIX)]
    print(f"markers listed: {len(keys)}", flush=True)

    def read(key):
        try:
            return key, _read_json(storage, key), True
        except StorageReadUnavailable:
            return key, None, False

    with ThreadPoolExecutor(READ_WORKERS) as pool:
        markers = list(pool.map(read, keys))
    for key, marker, readable in markers:
        if limit and counts["released" if apply else "eligible"] >= limit:
            break
        if not readable:
            counts["unreadable"] += 1
            continue
        if not releasable(marker):
            counts["kept"] += 1
            continue
        recipe = str(marker.get("recipe_hash") or "")
        if not recipe:
            counts["no_recipe_hash"] += 1
            continue
        if not apply:
            counts["eligible"] += 1
            counts[f"eligible:{releasable(marker)}"] += 1
            continue
        try:
            with _deferred_record_lock(storage, recipe):
                # Read again under the lock: a running producer may have changed it.
                current = _read_json(storage, key)
                if not releasable(current):
                    counts["changed"] += 1
                    continue
                reset = {
                    **current,
                    "status": "retryable",
                    "failure_count": 0,
                    "retry_generation": uuid.uuid4().hex,
                }
                _write_json(storage, key, json.dumps(reset).encode())
                counts["released"] += 1
        except StorageReadUnavailable:
            counts["unreadable"] += 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=0, help="most markers to release (0: all)")
    args = parser.parse_args()
    storage = make_storage({"defaults": {"audio_storage_backend": "routing"}}, "", Path("."))
    if storage is None or not storage.cas_capable:
        raise SystemExit("B2 and CAS-capable R2 coordination credentials are required")
    for name, count in sorted(release(storage, apply=args.apply, limit=args.limit).items()):
        print(f"{name}: {count}", flush=True)


if __name__ == "__main__":
    main()
