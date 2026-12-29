#!/usr/bin/env python3
"""One-time copy of the speaker data from public state into the private bucket (review/76 §6.0).

Dry run by default: reads the three legacy files, packs every meeting and checks that unpacking
gives back exactly what was read, and prints the sizes.  ``--apply`` writes the private objects and
reads each one back.  ``--delete-public`` (with ``--apply``) then removes the public copies, only
after every object has verified.  An object that already exists in the private bucket is never
overwritten, so a re-run cannot replace newer work with the old copy.

Remove this script and its workflow once the public copies are deleted.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from array import array
from pathlib import Path
from typing import Any

from citypods.config import load_site_config
from citypods.speaker_store import (
    LEGACY_EVALUATION,
    LEGACY_REGISTRY,
    LEGACY_TURN_EVIDENCE,
    SpeakerStore,
    pack_meeting,
    unpack_meeting,
)
from citypods.speakers import empty_registry
from citypods.statesync import STATE_PREFIX
from citypods.storage import make_storage, private_b2_from_env


def _compact_embeddings(value: dict[str, Any]) -> dict[str, Any]:
    # Hold vectors as packed doubles while parsing: as Python lists the ledger needs several times
    # its file size in memory.
    if isinstance(value.get("embedding"), list):
        value["embedding"] = array("d", value["embedding"])
    return value


def _load(storage: Any, name: str, directory: Path, **options: Any) -> dict[str, Any] | None:
    path = directory / name
    if not storage.get_file(f"{STATE_PREFIX}/{name}", path):
        return None
    with path.open(encoding="utf-8") as handle:
        return json.load(handle, **options)


def dedupe_attendance(registry: dict[str, Any]) -> int:
    """Keep the first attendance row per person per meeting; return how many were dropped."""
    seen: set[tuple[Any, Any]] = set()
    kept = []
    for row in registry.get("history") or []:
        if row.get("kind") == "attendance":
            key = (row.get("speaker_id"), row.get("episode_uid"))
            if key in seen:
                continue
            seen.add(key)
        kept.append(row)
    dropped = len(registry.get("history") or []) - len(kept)
    registry["history"] = kept
    return dropped


def _plain_turns(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {**turn, "embedding": list(turn["embedding"])} if "embedding" in turn else dict(turn)
        for turn in turns
    ]


def migrate(public: Any, private: Any, *, apply: bool, delete_public: bool) -> dict[str, Any]:
    store = SpeakerStore(private)
    report: dict[str, Any] = {"applied": apply, "meetings": 0, "turns": 0, "skipped_existing": 0}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        ledger = _load(public, LEGACY_TURN_EVIDENCE, root, object_hook=_compact_embeddings)
        packed_bytes = 0
        for uid, evidence in ((ledger or {}).get("episodes") or {}).items():
            original = {**evidence, "turns": _plain_turns(evidence.get("turns") or [])}
            data = pack_meeting(original)
            if unpack_meeting(data) != original:
                raise RuntimeError(f"meeting {uid} does not survive packing unchanged")
            packed_bytes += len(data)
            report["meetings"] += 1
            report["turns"] += len(original["turns"])
            if not apply:
                continue
            if store.has_meeting(uid):
                # Newer than the public copy, so kept; it must still read before any delete.
                store.meeting(uid)
                report["skipped_existing"] += 1
                continue
            store.save_meeting(uid, spec_hash=original.get("spec_hash"), turns=original["turns"])
            stored = store.meeting(uid)
            if stored is None or stored["turns"] != original["turns"]:
                raise RuntimeError(f"meeting {uid} did not read back unchanged")
        report["meeting_bytes"] = packed_bytes
        ledger = None

        evaluation = _load(public, LEGACY_EVALUATION, root)
        if evaluation is not None and apply:
            if store.has_evaluation():
                store.evaluation()
            else:
                store.save_evaluation(evaluation)
                if store.evaluation() != evaluation:
                    raise RuntimeError("the review ledger did not read back unchanged")

        # Last: the registry is what tells the lanes the private store is ready.
        registry = _load(public, LEGACY_REGISTRY, root)
        if registry is not None:
            report["duplicate_attendance_dropped"] = dedupe_attendance(registry)
        if apply:
            if store.has_registry():
                store.registry()
            else:
                registry = {**empty_registry(), **(registry or {})}
                store.save_registry(registry)
                if store.registry() != registry:
                    raise RuntimeError("the registry did not read back unchanged")

    if delete_public:
        for name in (LEGACY_TURN_EVIDENCE, LEGACY_EVALUATION, LEGACY_REGISTRY):
            public.delete(f"{STATE_PREFIX}/{name}")
        report["deleted_public"] = True
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write to the private bucket")
    parser.add_argument(
        "--delete-public",
        action="store_true",
        help="after a verified --apply, delete the three public copies",
    )
    parser.add_argument("--site-config", default="config/site_config.yml")
    parser.add_argument("--output-dir", default="docs")
    args = parser.parse_args(argv)
    if args.delete_public and not args.apply:
        parser.error("--delete-public needs --apply")

    site = load_site_config(args.site_config)
    public = make_storage(site, site.get("base_url", ""), Path(args.output_dir))
    private = private_b2_from_env()
    if public is None or private is None:
        print("error: both the public storage and the private bucket must be configured")
        return 1
    report = migrate(public, private, apply=args.apply, delete_public=args.delete_public)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
