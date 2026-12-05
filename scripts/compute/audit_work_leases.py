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

``--only`` narrows the detail rows to bucket-key fragments (``--only "artifact=no"``), and a
detailed row also carries the facts the bucket label alone cannot show: whether the source is
still configured, whether a record exists at all, whether the record's own transcript/words keys
resolve to objects, and every transcript object the bucket holds under that uid. Two bucket labels
need those facts to be read correctly: ``MISSING_FROM_MANIFEST`` rows have no work class, so their
``artifact=no`` is structural (no recipe prefix to look for) rather than evidence, and a
provider-native transcript is stored as ``<uid>-provider-<spec>.vtt`` with a
``-provider-native-`` words sidecar, which the recipe-prefix test below does not recognize.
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


def _artifact_index(
    storage, source_keys: list[str]
) -> tuple[dict[tuple[str, str], list[str]], dict[str, list[str]]]:
    """Transcript filenames per source, plus the ``(source_key, uid)`` recipe-prefixed index.

    Listing ``transcripts/<source>/`` once per source keeps the audit to ~42 Class-A ops instead of
    one per ledger object. Only presence is recorded here (see the module docstring on word-timing
    validation). The second map keeps every ``.vtt`` filename per source so a detailed row can show
    what the bucket actually holds under its uid even when the recipe-prefix test or the uid parse
    does not recognize it.
    """
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    filenames: dict[str, list[str]] = defaultdict(list)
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
            filenames[src].append(fname)
            uid = fname.split("-asr-")[0].split("-provider-align-")[0]
            if f"{key[:-4]}.words.json" not in present:
                continue
            found[(src, uid)].append(fname)
    return found, filenames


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


def _add_detail(
    storage,
    row: dict,
    records_by_source: dict,
    city_by_source: dict,
    transcript_filenames: dict[str, list[str]],
) -> None:
    """Attach the object-level facts a bucket label cannot show, for one already-selected row.

    Only retained detail rows pay the two ``exists`` reads, so ``--max-rows`` bounds the cost of a
    run whose states hold thousands of leases.
    """
    source_key, uid = row["source_key"], row["uid"]
    record_key = str(row.get("record_transcript_key") or "")
    words_key = str(row.get("record_words_key") or "")
    row["source_configured"] = source_key in city_by_source
    row["record_exists"] = uid in records_by_source.get(source_key, {})
    row["record_key_exists"] = bool(record_key) and storage.exists(record_key)
    row["record_words_key_exists"] = bool(words_key) and storage.exists(words_key)
    row["transcript_objects_for_uid"] = [
        fname for fname in transcript_filenames.get(source_key, []) if fname.startswith(f"{uid}-")
    ][:8]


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
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated bucket-key fragments to detail (default: every bucket)",
    )
    args = parser.parse_args()

    wanted = {s.strip() for s in args.states.split(",") if s.strip()}
    only = [s.strip() for s in args.only.split(",") if s.strip()]

    site_config = load_site_config(args.site_config)
    output_dir = Path(args.output_dir)
    base_url = args.base_url or site_config.get("base_url", "")
    storage = make_storage(site_config, base_url, output_dir)
    if storage is None or not hasattr(storage, "list_objects"):
        print(json.dumps({"error": "storage unavailable or lacks list_objects"}))
        return 1

    now = datetime.now(UTC)

    # Read the ledger before the state pull: its source keys decide which transcript prefixes get
    # listed, so a lease for a source no longer in the config still has its bucket checked instead
    # of reporting ``artifact=no`` for a listing that never ran.
    state_counts: Counter[str] = Counter()
    leases: list[WorkLease] = []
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
        if lease.state in wanted:
            leases.append(lease)

    with tempfile.TemporaryDirectory() as td:
        snapshot = Path(td)
        pull_state(storage, snapshot)
        state_manifest = load_manifest(snapshot)
        city_by_source: dict[str, object] = {}
        for city in load_city_configs("config", site_config.get("defaults", {})):
            city_by_source.setdefault(source_key(city), city)
        # Records for a configured source build the manifest; a retired source's records are loaded
        # too so a detailed row can say whether the episode still exists under its old key.
        records_sources = sorted(set(city_by_source) | {lease.source_key for lease in leases})
        records_by_source = {src: load_records(snapshot, src) for src in records_sources}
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
    artifacts, transcript_filenames = _artifact_index(storage, records_sources)

    by_state: dict[str, list[dict]] = defaultdict(list)
    for lease in leases:
        cls = _class_for(manifest_by_key, lease.source_key, lease.uid)
        class_artifacts = artifacts.get((lease.source_key, lease.uid), [])
        suffix = _RECIPE_PREFIXES.get(cls or "", "")
        recipe_artifacts = [f for f in class_artifacts if suffix and suffix in f]
        item = manifest_by_key.get((lease.source_key, lease.uid))
        updated = lease.updated_at
        age_hours = (now - updated).total_seconds() / 3600 if updated else None
        transcript = _record_transcript(records_by_source.get(lease.source_key, {}), lease.uid)
        current = _current_recipe(cls)
        matches_current = lease.pipeline_version == current if current is not None else None
        bucket_key = " + ".join(
            (
                f"manifest={item.state if item is not None else 'MISSING_FROM_MANIFEST'}",
                f"artifact={'yes' if recipe_artifacts else 'no'}",
                f"recipe={'current' if matches_current else lease.pipeline_version}",
            )
        )
        row = {
            "source_key": lease.source_key,
            "uid": lease.uid,
            "state": lease.state,
            "work_class": cls,
            "manifest_state": item.state if item is not None else "MISSING_FROM_MANIFEST",
            "recipe": lease.pipeline_version,
            "matches_current_recipe": matches_current,
            "artifact_present": bool(recipe_artifacts),
            "artifact_any_class": class_artifacts[:3],
            "record_transcript_key": transcript.get("key"),
            "record_words_key": transcript.get("words_key"),
            "record_selection": transcript.get("selection"),
            "attempts": lease.attempts,
            "updated_at": updated.isoformat() if updated else None,
            "age": _age_bucket(age_hours),
            "owner": lease.owner,
            "lease_expiry": lease.lease_expiry.isoformat() if lease.lease_expiry else None,
            "bucket": bucket_key,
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
        matched = [r for r in rows if not only or any(fragment in r["bucket"] for fragment in only)]
        rows_sorted = sorted(matched, key=lambda r: r["updated_at"] or "")[: args.max_rows]
        for row in rows_sorted:
            _add_detail(storage, row, records_by_source, city_by_source, transcript_filenames)
        summary["rows"][state] = rows_sorted
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
