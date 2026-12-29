#!/usr/bin/env python3
"""Finish timed-out interactive unexpected-body classifications from durable requests.

The original workflow stores the exact evidence batch before it waits for the priority-0 Worker
job. This command reports ready requests (``--check``) or runs the original script for each one
(``--run``) once the deferred registry holds a completed result. It never submits a second model
call while the original job is still pending.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from citypods.config import load_site_config
from citypods.remedy_interactive_recovery import (
    delete_recovery_request,
    load_recovery_requests,
    mark_recovery_attempt,
    prune_expired_recovery_requests,
    ready_recovery_requests,
)
from citypods.storage import make_storage


def _storage(repo_root: Path):
    site_config = load_site_config(repo_root / "config" / "site_config.yml")
    output_dir = repo_root / site_config.get("output_dir", "docs")
    return make_storage(site_config, site_config.get("base_url", ""), output_dir)


def _recover_one(storage, record: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="citypods-remedy-recovery-run-") as directory:
        evidence_path = Path(directory) / "evidence.json"
        payload: dict[str, Any] = {"sources": [record["evidence"]]}
        if isinstance(record.get("digest"), str):
            payload["digest"] = record["digest"]
        evidence_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        command = [
            sys.executable,
            str(repo_root / "scripts" / "remedy_unexpected_bodies.py"),
            "--evidence-file",
            str(evidence_path),
            "--batch-evidence",
            "--repo-root",
            str(repo_root),
            "--output",
            str(Path(directory) / "report.md"),
        ]
        if record.get("issue"):
            command.extend(["--issue", str(record["issue"])])
        if record.get("apply"):
            command.append("--apply")
        env = {**os.environ, "PYTHONPATH": str(repo_root)}
        completed = subprocess.run(command, cwd=repo_root, env=env, check=False)
    if completed.returncode == 0:
        delete_recovery_request(
            storage,
            key=record.get("key"),
            base_recipe_hash=record["base_recipe_hash"],
            issue=record.get("issue"),
            apply=bool(record.get("apply")),
        )
    else:
        try:
            mark_recovery_attempt(storage, record)
        except Exception:  # noqa: BLE001 -- keep the request even if the rotation marker fails
            pass
    return {
        "base_recipe_hash": record["base_recipe_hash"],
        "returncode": completed.returncode,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Report ready recovery requests")
    mode.add_argument("--run", action="store_true", help="Run ready recovery requests")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    storage = _storage(repo_root)
    if storage is None or not getattr(storage, "cas_capable", False):
        print(
            "remedy-interactive-recovery: CAS-capable storage is required",
            file=sys.stderr,
            flush=True,
        )
        return 1
    records = load_recovery_requests(storage)
    if args.check:
        ready = ready_recovery_requests(storage, records=records)
        summary = {
            "recovery_records": len(records),
            "ready": len(ready),
            "keys": [record["base_recipe_hash"] for record in ready],
        }
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8")
        print(json.dumps(summary, sort_keys=True), flush=True)
        return 0
    pruned = prune_expired_recovery_requests(storage, records)
    if pruned:
        records = load_recovery_requests(storage)
    ready = ready_recovery_requests(storage, records=records)
    ready.sort(key=lambda record: (record.get("last_attempt_at") or "", record.get("key") or ""))
    selected = ready[:1]
    outcomes = [_recover_one(storage, record, repo_root) for record in selected]
    summary = {
        "recovery_records": len(records),
        "ready": len(ready),
        "attempted": len(selected),
        "remaining_ready": len(ready) - len(selected),
        "pruned": pruned,
        "outcomes": outcomes,
    }
    print(json.dumps(summary, sort_keys=True), flush=True)
    return 1 if any(outcome["returncode"] != 0 for outcome in outcomes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
