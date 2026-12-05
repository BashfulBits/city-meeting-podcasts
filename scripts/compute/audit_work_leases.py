"""Manual audit of the Stage-2 work-lease ledger (GH#706 §6(b) close-out).

``citypods compute reconcile`` never lists the raw ``work-leases/`` prefix (by design — review/18
§4.6 lever 1, to keep the sweep at ~1 Class-A op per completed transcript): it only revisits leases
for episodes that are still *candidates* — ``transcript-asr`` items freshly computed from the
current records as not-yet-``done`` (see ``report_workers.py``/``dispatch.reconcile_compute``).

While chasing down whether a specific stray/orphaned lease (from an accidental Modal/Beam
cancellation) was ever actually reaped, every scheduled ``compute reconcile`` run — before and
after the lease's ~20h TTL should have elapsed — reported ``0 in-flight`` for work-leases, which
would only happen if the candidate-derived sweep never saw it as ``leased`` at all. That's either
reassuring (it really is gone) or a sign the candidate list is missing an episode that should be
in it. This script lists the ledger directly, bypassing the candidate filter, to tell the two
apart. Not meant to run on a schedule — a manual, occasional diagnostic only.

``--states done`` (R2B-02 follow-up, 2026-12-04) answers a different question: why ~1,167 episodes
that the discovery manifest still lists as *queued* carry a terminal ``done`` lease. A ``done``
lease stops ``work_leases.claim`` from ever claiming the item again while the manifest keeps it in
the candidate set, so each such item costs a refused probe on every scan and can only be unstuck by
hand. The census cross-tabs each terminal lease against the three facts that can disagree:

* the manifest's own state for the item (``done`` = consistent residue; ``queued`` = stuck),
* whether a transcript artifact for it is in the bucket (what the reaper infers ``done`` from),
* whether the record already carries the transcript the manifest would need to call it done.

Artifact presence here is a *listing* check (a ``<uid>-asr-*.vtt`` plus its ``.words.json``
sidecar exist), not the reaper's byte-level word-timing validation, so treat a small gap against
``reconcile``'s own counts as expected.
"""

from __future__ import annotations

import argparse
import json
import tempfile
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from citypods.config import load_city_configs, load_site_config
from citypods.ops.work_leases import LEASE_PREFIX, WorkLease
from citypods.ops.workqueue import (
    build_manifest,
    load_manifest,
    overlay_persisted_operational_state,
)
from citypods.records import load_records, source_key
from citypods.statesync import pull_state
from citypods.storage import make_storage

_TRANSCRIPT_PREFIX = "transcripts/"
_RECIPE_PREFIXES = {
    "transcript-asr": "-asr-",
    "transcript-asr-comparison": "-asr-",
    "provider-transcript-align": "-provider-align-",
}


def _artifact_index(storage, source_keys: list[str]) -> dict[tuple[str, str], list[str]]:
    """Map ``(source_key, uid)`` to the transcript ``.vtt`` keys present, from one listing pass.

    Listing ``transcripts/<source>/`` once per source keeps the audit to ~42 Class-A ops instead of
    one per ledger object. Only presence is recorded here (see the module docstring on word-timing
    validation).
    """
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    for src in source_keys:
        try:
            keys = [key for key, _ in storage.list_objects(f"{_TRANSCRIPT_PREFIX}{src}/")]
        except Exception:  # noqa: BLE001 — a listing failure must not sink the whole audit
            continue
        present = set(keys)
        for key in keys:
            if not key.endswith(".vtt"):
                continue
            fname = key.rsplit("/", 1)[-1]
            uid = fname.split("-asr-")[0].split("-provider-align-")[0]
            if f"{key[:-4]}.words.json" not in present:
                continue
            found[(src, uid)].append(fname)
    return found


def _record_transcript(records: dict, uid: str) -> dict:
    rec = records.get(uid) or {}
    return rec.get("transcript") or {}


def _class_for(manifest_by_key: dict, src: str, uid: str) -> str | None:
    item = manifest_by_key.get((src, uid))
    return item.work_class if item is not None else None


def _current_recipe(cls: str | None) -> str | None:
    """The recipe string a lease written today would carry for ``cls``.

    Same mapping as ``external_worker._lease_pipeline_version``, imported lazily so this diagnostic
    still runs on a lane that installed only the storage extra (the worker module pulls the ASR
    stage stack).
    """
    if not cls:
        return None
    try:
        from citypods.stages import ASR_PIPELINE_VERSION
        from citypods.transcript_versions import PROVIDER_ALIGN_PIPELINE_VERSION
    except Exception:  # noqa: BLE001 — recipe comparison is a bonus, never a gate here
        return None
    if cls == "provider-transcript-align":
        return f"provider-align:{PROVIDER_ALIGN_PIPELINE_VERSION}"
    return ASR_PIPELINE_VERSION


def _age_bucket(age_hours: float | None) -> str:
    if age_hours is None:
        return "unknown"
    for bound in (24, 72, 24 * 7, 24 * 30):
        if age_hours <= bound:
            return f"<={bound}h"
    return ">30d"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--site-config", default="config/site_config.yml")
    parser.add_argument("--output-dir", default="docs")
    parser.add_argument("--base-url")
    parser.add_argument(
        "--states",
        default="done",
        help="comma-separated lease states to detail (default: done; 'leased' is the old report)",
    )
    parser.add_argument("--max-rows", type=int, default=40, help="detail rows per state to print")
    args = parser.parse_args()

    wanted = {s.strip() for s in args.states.split(",") if s.strip()}

    site_config = load_site_config(args.site_config)
    output_dir = Path(args.output_dir)
    base_url = args.base_url or site_config.get("base_url", "")
    storage = make_storage(site_config, base_url, output_dir)
    if storage is None or not hasattr(storage, "list_objects"):
        print(json.dumps({"error": "storage unavailable or lacks list_objects"}))
        return 1

    now = datetime.now(UTC)

    with tempfile.TemporaryDirectory() as td:
        snapshot = Path(td)
        pull_state(storage, snapshot)
        state_manifest = load_manifest(snapshot)
        city_by_source: dict[str, object] = {}
        for city in load_city_configs("config", site_config.get("defaults", {})):
            city_by_source.setdefault(source_key(city), city)
        records_by_source = {src: load_records(snapshot, src) for src in sorted(city_by_source)}
        # Rebuild exactly what report_workers.py counts as "pending" (records → manifest, then the
        # persisted operational overlay), so ``manifest_state`` here is the same state the census
        # prints and the discovery scan filters on.
        manifest_sources = [
            (src, city_by_source[src], records_by_source[src]) for src in sorted(city_by_source)
        ]
        manifest = overlay_persisted_operational_state(
            build_manifest(manifest_sources), state_manifest
        )
    manifest_by_key = {(wi.source_key, wi.episode_uid): wi for wi in manifest}
    artifacts = _artifact_index(storage, sorted(city_by_source))

    state_counts: Counter[str] = Counter()
    by_state: dict[str, list[dict]] = defaultdict(list)
    for key, _last_modified in storage.list_objects(f"{LEASE_PREFIX}/"):
        got = storage.get_bytes(key)
        if got is None:
            continue
        data, _etag = got
        try:
            lease = WorkLease.from_dict(json.loads(data))
        except (ValueError, TypeError, json.JSONDecodeError):
            state_counts["unparseable"] += 1
            continue
        state_counts[lease.state] += 1
        if lease.state not in wanted:
            continue
        cls = _class_for(manifest_by_key, lease.source_key, lease.uid)
        class_artifacts = artifacts.get((lease.source_key, lease.uid), [])
        suffix = _RECIPE_PREFIXES.get(cls or "", "")
        recipe_artifacts = [f for f in class_artifacts if suffix and suffix in f]
        item = manifest_by_key.get((lease.source_key, lease.uid))
        updated = lease.updated_at
        age_hours = (now - updated).total_seconds() / 3600 if updated else None
        transcript = _record_transcript(records_by_source.get(lease.source_key, {}), lease.uid)
        row = {
            "source_key": lease.source_key,
            "uid": lease.uid,
            "state": lease.state,
            "work_class": cls,
            "manifest_state": item.state if item is not None else "MISSING_FROM_MANIFEST",
            "recipe": lease.pipeline_version,
            "matches_current_recipe": (
                lease.pipeline_version == _current_recipe(cls)
                if _current_recipe(cls) is not None
                else None
            ),
            "artifact_present": bool(recipe_artifacts),
            "artifact_any_class": class_artifacts[:3],
            "record_transcript_key": transcript.get("key"),
            "record_selection": transcript.get("selection"),
            "attempts": lease.attempts,
            "updated_at": updated.isoformat() if updated else None,
            "age": _age_bucket(age_hours),
            "owner": lease.owner,
            "lease_expiry": lease.lease_expiry.isoformat() if lease.lease_expiry else None,
        }
        by_state[lease.state].append(row)

    summary: dict[str, object] = {
        "now": now.isoformat(),
        "ledger_states": dict(state_counts),
        "manifest_items": len(manifest),
        "artifacts_indexed": len(artifacts),
        "detailed_states": sorted(wanted),
        "buckets": {},
        "top_sources": {},
        "rows": {},
    }
    for state, rows in by_state.items():
        cross = Counter(
            (
                f"manifest={r['manifest_state']}",
                f"artifact={'yes' if r['artifact_present'] else 'no'}",
                f"recipe={'current' if r['matches_current_recipe'] else r['recipe']}",
            )
            for r in rows
        )
        summary["buckets"][state] = [
            {"key": " + ".join(k), "count": n} for k, n in cross.most_common(12)
        ]
        summary["top_sources"][state] = Counter(r["source_key"] for r in rows).most_common(8)
        rows_sorted = sorted(rows, key=lambda r: r["updated_at"] or "")
        summary["rows"][state] = rows_sorted[: args.max_rows]
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
