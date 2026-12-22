#!/usr/bin/env python
"""Remove stale mismatched records and orphaned duplicate-GUID UIDs from state.

Why this exists (GH#3054 follow-up):
  1. Three Fort Worth records remained mismatched (``built_from_other_video``) because the
     provider listing now maps each recording to a newer UID, so normal runs never rebuild the
     old UID while ``Build & Deploy`` still renders it from ``episodes.json``.
  2. Pre-#3064 UID drift (provider body renames, 1-day date shifts, or same-day session
     reordering) left ~235 ``provider_guid`` values with two non-suppressed UIDs in
     ``episodes.json``: one live UID returned by the provider listing, and one orphaned old UID.
  3. Granicus lists one recording under several ``view_id`` URLs with different full GUIDs,
     so the same clip can persist under two UIDs that name the same recording (GH#3399).

For each affected source, this script:
  * Fetches the live provider listing and runs ``assign_uids`` + ``pin_persisted_uids`` for
    every feed that shares the source key (several feeds can write one record store), to
    identify the live UIDs.
  * Plans removals for:
    - mismatched records (``built_from_other_video``) that have a valid same-video counterpart;
    - orphaned duplicate UIDs where a recording (``provider_guid`` or its clip identity) has
      >1 non-suppressed UID and **exactly one** of them is in the live listing (never guessing
      when 0 or >1 are live).
  * Under ``--apply``, acquires ``record_write_lock`` per source, re-fetches remote records,
    re-computes removals against the fresh snapshot, and uploads the updated ``episodes.json``.
"""

from __future__ import annotations

import argparse
import collections
import copy
import json
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from citypods.config import load_city_configs, load_site_config
from citypods.providers import get_provider
from citypods.records import (
    _video_identity,
    assign_uids,
    built_from_other_video,
    load_records,
    pin_persisted_uids,
    records_path,
    save_records,
    source_key,
)
from citypods.statesync import (
    STATE_PREFIX,
    _digest,
    _load_manifest,
    fetch_remote_records,
    publish_manifest_entries,
    pull_state,
    record_write_lock,
)
from citypods.storage import make_storage


@dataclass(frozen=True)
class PlannedRemoval:
    """One stale or orphaned record UID slated for removal."""

    uid: str
    reason: str
    kept_uids: tuple[str, ...]
    published: str
    body: str


def _recording_identity(guid: object) -> object:
    """Recording identity for a GUID/URL: ``(host, clip_id)`` where it names one, else the GUID."""
    return _video_identity(guid) or guid


def _record_recording_identity(rec: Mapping) -> object:
    """Recording identity for a stored record, preferring a provider GUID's clip identity."""
    guid = rec.get("provider_guid")
    for value in (guid, rec.get("video_url")):
        identity = _video_identity(value)
        if identity:
            return identity
    return guid or rec.get("video_url")


def has_duplicate_candidates(records: dict) -> bool:
    """True when ``records`` has a mismatched record or a recording with more than one UID."""
    recordings: dict[object, int] = collections.Counter()
    for rec in records.values():
        if not isinstance(rec, dict):
            continue
        if built_from_other_video(rec, rec.get("video_url")):
            return True
        if (rec.get("integrity") or {}).get("aggregate_suppressed"):
            continue
        key = _record_recording_identity(rec)
        if key is not None:
            recordings[key] += 1
            if recordings[key] > 1:
                return True
    return False


def plan_removals(
    records: dict,
    live_guids_by_uid: Mapping[str, str] | None,
    *,
    include_mismatched: bool = True,
    include_orphaned_dups: bool = True,
    protected: frozenset[str] = frozenset(),
) -> list[PlannedRemoval]:
    """Identify stale mismatched records and orphaned duplicate-GUID UIDs (pure, no I/O)."""
    removals: dict[str, PlannedRemoval] = {}

    if include_mismatched:
        valid_by_vid: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
        for uid, rec in records.items():
            if not isinstance(rec, dict):
                continue
            vid = _video_identity(rec.get("video_url"))
            if vid and not built_from_other_video(rec, rec.get("video_url")):
                valid_by_vid[vid].append(uid)

        for uid, rec in sorted(records.items()):
            if not isinstance(rec, dict):
                continue
            if not built_from_other_video(rec, rec.get("video_url")):
                continue
            vid = _video_identity(rec.get("video_url"))
            counterparts = tuple(sorted(k for k in valid_by_vid.get(vid, ()) if k != uid))
            if not counterparts:
                continue
            removals[uid] = PlannedRemoval(
                uid=uid,
                reason="mismatched-duplicate",
                kept_uids=counterparts,
                published=str(rec.get("published") or "")[:10],
                body=str(rec.get("body") or ""),
            )

    if include_orphaned_dups and live_guids_by_uid is not None:
        by_recording: dict[object, list[tuple[str, dict]]] = collections.defaultdict(list)
        for uid, rec in records.items():
            if not isinstance(rec, dict) or uid in removals:
                continue
            if (rec.get("integrity") or {}).get("aggregate_suppressed"):
                continue
            key = _record_recording_identity(rec)
            if key is not None:
                by_recording[key].append((uid, rec))

        for _, items in sorted(by_recording.items(), key=lambda kv: str(kv[0])):
            if len(items) < 2:
                continue
            live_hits = []
            for uid, rec in items:
                live_guid = live_guids_by_uid.get(uid)
                if live_guid is None:
                    continue
                # An exact GUID match covers providers whose GUID is opaque (Swagit's "701").
                if rec.get("provider_guid") == live_guid or (
                    _record_recording_identity(rec) == _recording_identity(live_guid)
                ):
                    live_hits.append(uid)
            if len(live_hits) != 1:
                continue
            keep_uid = live_hits[0]
            keep_guid = next(rec.get("provider_guid") for uid, rec in items if uid == keep_uid)
            kept = (keep_uid,)
            for uid, rec in sorted(items):
                if uid == keep_uid:
                    continue
                same_guid = rec.get("provider_guid") == keep_guid
                removals[uid] = PlannedRemoval(
                    uid=uid,
                    reason=(
                        "orphaned-duplicate-guid" if same_guid else "orphaned-duplicate-recording"
                    ),
                    kept_uids=kept,
                    published=str(rec.get("published") or "")[:10],
                    body=str(rec.get("body") or ""),
                )

    # A UID that feeds disagree about may still be in use, so it is never removed.
    return [removals[uid] for uid in sorted(removals) if uid not in protected]


def _live_uids_for_cities(cities: list, persisted: dict) -> tuple[dict[str, str], frozenset[str]]:
    """Map live UIDs to provider GUIDs for every feed that shares a source key.

    Feeds can share one source key while assigning different UIDs (author, ``uid_overrides``),
    so one feed cannot speak for the whole store. Fetch each distinct provider source once,
    then map it per feed. Returns ``(live, ambiguous)``: a UID the feeds map to different GUIDs
    is left out of ``live`` and named in ``ambiguous``.
    """
    fetched: dict[tuple[str, str], list] = {}
    live: dict[str, str] = {}
    ambiguous: set[str] = set()
    for city in cities:
        identity_source = {
            k: v
            for k, v in city.source.items()
            if k not in {"body", "body_any", "body_exact", "body_includes"}
        }
        cache_key = (city.provider, json.dumps(identity_source, sort_keys=True, default=str))
        episodes = fetched.get(cache_key)
        if episodes is None:
            episodes = get_provider(city.provider).fetch_episodes(city.source)
            fetched[cache_key] = episodes
        city_episodes = copy.deepcopy(episodes)
        assign_uids(city, city_episodes)
        pin_persisted_uids(city, city_episodes, persisted)
        for ep in city_episodes:
            if not ep.uid or not ep.guid:
                continue
            prior = live.get(ep.uid)
            if prior is not None and prior != ep.guid:
                ambiguous.add(ep.uid)
            else:
                live[ep.uid] = ep.guid
    for uid in ambiguous:
        live.pop(uid, None)
    return live, frozenset(ambiguous)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/site_config.yml")
    parser.add_argument("--cities-dir", default="config")
    parser.add_argument("--source", action="append", default=[], help="Filter to source key(s)")
    parser.add_argument("--skip-mismatched", action="store_true")
    parser.add_argument("--skip-orphaned-dups", action="store_true")
    parser.add_argument(
        "--sync-manifest",
        action="store_true",
        help="Also refresh catalog/manifest.json for any source whose B2 digest drifted",
    )
    parser.add_argument("--apply", action="store_true", help="Mutate remote state (else dry-run)")
    args = parser.parse_args(argv)

    source_filter = {s.strip() for s in args.source if s.strip()} or None
    site_cfg = load_site_config(args.config)
    cities = load_city_configs(args.cities_dir, site_cfg.get("defaults", {}))
    cities_by_sk: dict[str, list] = {}
    for city in cities:
        cities_by_sk.setdefault(source_key(city), []).append(city)

    storage = make_storage(site_cfg, "https://example.invalid", "docs")
    with tempfile.TemporaryDirectory() as state_tmp:
        state_dir = Path(state_tmp)
        pull_state(storage, state_dir, only_prefixes=["sources/"], log=print)

        include_mismatched = not args.skip_mismatched
        include_orphaned = not args.skip_orphaned_dups

        total_planned = 0
        total_removed = 0
        synced_rels: set[str] = set()
        manifest_failed = False
        for sk, sk_cities in sorted(cities_by_sk.items(), key=lambda kv: kv[1][0].slug):
            if source_filter and sk not in source_filter:
                continue
            city = sk_cities[0]
            persisted = load_records(state_dir, sk)
            if not persisted or not has_duplicate_candidates(persisted):
                continue

            live_uids, ambiguous = (
                _live_uids_for_cities(sk_cities, persisted)
                if include_orphaned
                else (None, frozenset())
            )
            planned = plan_removals(
                persisted,
                live_uids,
                include_mismatched=include_mismatched,
                include_orphaned_dups=include_orphaned,
                protected=ambiguous,
            )
            if not planned:
                continue

            print(f"source {sk} ({city.slug}): {len(planned)} removal(s) planned")
            for item in planned:
                print(
                    f"  - {item.uid} [{item.reason}] pub={item.published} "
                    f"body={item.body!r} -> keep={','.join(item.kept_uids)}"
                )
            total_planned += len(planned)

            if not args.apply:
                continue

            rel = f"sources/{sk}/episodes.json"
            with record_write_lock(storage, sk, log=print) as assert_held:
                remote = fetch_remote_records(storage, sk)
                if remote is None:
                    print(f"WARNING: remote record unreadable for {sk}; skipping", file=sys.stderr)
                    continue
                fresh_live, fresh_ambiguous = (
                    _live_uids_for_cities(sk_cities, remote)
                    if include_orphaned
                    else (None, frozenset())
                )
                fresh_plan = plan_removals(
                    remote,
                    fresh_live,
                    include_mismatched=include_mismatched,
                    include_orphaned_dups=include_orphaned,
                    protected=fresh_ambiguous,
                )
                if not fresh_plan:
                    print(f"source {sk}: nothing left to remove under lock")
                    continue
                for item in fresh_plan:
                    remote.pop(item.uid, None)
                with tempfile.TemporaryDirectory() as scratch:
                    scratch_dir = Path(scratch)
                    save_records(scratch_dir, sk, remote)
                    staged = records_path(scratch_dir, sk)
                    assert_held()
                    storage.put_file(
                        f"{STATE_PREFIX}/{rel}",
                        staged,
                        "application/json",
                    )
                save_records(state_dir, sk, remote)
                if not publish_manifest_entries(storage, state_dir, [rel], log=print):
                    manifest_failed = True
                synced_rels.add(rel)
                total_removed += len(fresh_plan)
                print(f"source {sk}: removed {len(fresh_plan)} record(s)")

        if args.sync_manifest:
            manifest = _load_manifest(storage, state_dir, log=print)
            manifest_objs = (manifest or {}).get("objects", {})
            for sk in sorted(cities_by_sk):
                if source_filter and sk not in source_filter:
                    continue
                rel = f"sources/{sk}/episodes.json"
                if rel in synced_rels:
                    continue
                if args.apply:
                    with record_write_lock(storage, sk, log=print):
                        remote = fetch_remote_records(storage, sk)
                        if remote is None:
                            continue
                        save_records(state_dir, sk, remote)
                        local_digest = _digest(records_path(state_dir, sk))
                        if manifest_objs.get(rel, {}).get("digest") != local_digest:
                            old_digest = manifest_objs.get(rel, {}).get("digest")
                            print(f"manifest drift: {rel} ({old_digest} -> {local_digest})")
                            if not publish_manifest_entries(storage, state_dir, [rel], log=print):
                                manifest_failed = True
                else:
                    remote = fetch_remote_records(storage, sk)
                    if remote is None:
                        continue
                    save_records(state_dir, sk, remote)
                    local_digest = _digest(records_path(state_dir, sk))
                    if manifest_objs.get(rel, {}).get("digest") != local_digest:
                        old_digest = manifest_objs.get(rel, {}).get("digest")
                        print(f"manifest drift: {rel} ({old_digest} -> {local_digest})")

        mode = "applied" if args.apply else "dry-run"
        print(f"Summary ({mode}): planned={total_planned}, removed={total_removed}")
        if manifest_failed:
            print(
                "ERROR: failed to update catalog/manifest.json; "
                "recover by running with --sync-manifest --apply",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
