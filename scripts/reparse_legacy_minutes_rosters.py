#!/usr/bin/env python
"""Re-apply the current minutes-roster parser to records carrying an older parser status.

This maintenance tool repairs persisted records that still hold an explicit old
``minutes_roster.status`` (for example ``parsed@4``) but are not reached by the normal Audio lane:
persisted meetings outside the current live listing, or live records whose fresh roster push was
reverted by a stale planning snapshot. It applies the same archive repair as
``MinutesTextStage``'s stale-roster loop:

  * use only the stored ``minutes-text`` artifact (no provider fetch and no OCR);
  * if the current extractor's text is usable, re-parse roster and votes and store new sidecars;
  * otherwise clear stale roster and votes and mark the roster ``unverified@<version>``.

The completion marker is restamped at the current stage version so the record becomes clean.
Dry-run by default; ``--apply`` re-reads each touched source under the per-source record write
lock, writes the updated records, and updates ``catalog/manifest.json``.

Usage:
    PYTHONPATH=. python scripts/reparse_legacy_minutes_rosters.py
    PYTHONPATH=. python scripts/reparse_legacy_minutes_rosters.py --source fc47050be7d7 --apply
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from citypods.agenda_text import parse_roster, parse_votes
from citypods.config import load_city_configs, load_site_config
from citypods.records import (
    load_records,
    record_to_episode,
    records_path,
    save_records,
    source_key,
)
from citypods.stages import (
    MINUTES_ROSTER_PARSER_VERSION,
    MINUTES_ROSTER_PIPELINE_VERSION,
    MINUTES_TEXT_PIPELINE_VERSION,
    MINUTES_VOTES_PIPELINE_VERSION,
    MinutesTextStage,
    _document_key,
    _stored_minutes,
    stage_input_fingerprint,
)
from citypods.statesync import (
    STATE_PREFIX,
    fetch_remote_records,
    publish_manifest_entries,
    pull_state,
    record_write_lock,
)
from citypods.storage import make_storage


@dataclass(frozen=True)
class PlannedUpdate:
    """One record repair applied by this tool."""

    source: str
    uid: str
    old_status: str
    new_status: str
    action: str
    roster_count: int


def legacy_status(rec: Mapping) -> str | None:
    """Return an explicit older roster parser status for a record with a minutes link."""
    status = (rec.get("minutes_roster") or {}).get("status")
    if not isinstance(status, str) or "@" not in status:
        return None
    if status.rsplit("@", 1)[1] == MINUTES_ROSTER_PARSER_VERSION:
        return None
    if not (rec.get("links") or {}).get("minutes"):
        return None
    return status


def parse_minutes_document(minutes_url: str, text: str) -> tuple[list[dict], list[dict]]:
    """Parse roster and grouped votes exactly as ``MinutesTextStage.persist`` does."""
    roster = parse_roster(text)
    raw_votes = parse_votes(text, roster=roster)
    grouped: dict[str | None, list[dict]] = {}
    for vote in raw_votes:
        grouped.setdefault(vote.get("agenda_item"), []).append(
            {
                "member": vote.get("member"),
                "vote": vote.get("value", "unknown"),
                "evidence": vote.get("evidence"),
            }
        )
    votes = [
        {
            "agenda_item": item,
            "chapter_index": None,
            "votes": members,
            "outcome": None,
            "source_url": minutes_url,
            "method": "deterministic",
        }
        for item, members in grouped.items()
    ]
    return roster, votes


def _encoded(payload: Mapping) -> bytes:
    return json.dumps(payload, sort_keys=True).encode()


def _sidecar_payloads(
    minutes_url: str,
    text: str,
    page_count: int | None,
    method: str,
    roster: list[dict],
    votes: list[dict],
) -> dict[str, bytes]:
    return {
        "minutes-votes": _encoded(
            {
                "version": MINUTES_VOTES_PIPELINE_VERSION,
                "source_url": minutes_url,
                "method": "deterministic",
                "votes": votes,
            }
        ),
        "minutes-roster": _encoded(
            {
                "version": MINUTES_ROSTER_PIPELINE_VERSION,
                "source_url": minutes_url,
                "method": "deterministic",
                "members": roster,
            }
        ),
        "minutes-text": _encoded(
            {
                "version": MINUTES_TEXT_PIPELINE_VERSION,
                "source_url": minutes_url,
                "page_count": page_count,
                "method": method,
                "text": text,
            }
        ),
    }


def _put_sidecar(
    storage,
    *,
    source: str,
    uid: str,
    kind: str,
    payload: bytes,
    publish: bool,
) -> str:
    key = _document_key(source, uid, kind, payload)
    if not publish:
        public_url = getattr(storage, "public_url", None)
        return public_url(key) if callable(public_url) else ""
    if storage.exists(key):
        return storage.public_url(key)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / kind
        path.write_bytes(payload)
        return storage.put_file(key, path, "application/json")


def plan_record_update(
    rec: Mapping,
    *,
    stored: tuple[str, int | None, str] | None,
    source: str,
    uid: str,
    city,
    storage,
    publish: bool,
    now: datetime,
) -> tuple[dict, PlannedUpdate]:
    """Return the updated record and its plan entry for one old-status record."""
    old_status = legacy_status(rec)
    if old_status is None:
        raise ValueError(f"{source}/{uid} does not need a roster reparse")
    updated = copy.deepcopy(dict(rec))
    updated["uid"] = updated.get("uid") or uid
    minutes_url = (updated.get("links") or {})["minutes"]
    if stored is None:
        votes_block = dict(updated.get("minutes_votes") or {})
        votes_block["items"] = []
        if votes_block.get("url") or votes_block.get("items"):
            updated["minutes_votes"] = votes_block
        else:
            updated.pop("minutes_votes", None)
        roster_block = dict(updated.get("minutes_roster") or {})
        roster_block["members"] = []
        roster_block["status"] = f"unverified@{MINUTES_ROSTER_PARSER_VERSION}"
        updated["minutes_roster"] = roster_block
        roster_count = 0
        action = "unverified"
    else:
        text, page_count, method = stored
        roster, votes = parse_minutes_document(minutes_url, text)
        payloads = _sidecar_payloads(minutes_url, text, page_count, method, roster, votes)
        votes_url = _put_sidecar(
            storage,
            source=source,
            uid=uid,
            kind="minutes-votes",
            payload=payloads["minutes-votes"],
            publish=publish,
        )
        roster_url = _put_sidecar(
            storage,
            source=source,
            uid=uid,
            kind="minutes-roster",
            payload=payloads["minutes-roster"],
            publish=publish,
        )
        artifact_url = _put_sidecar(
            storage,
            source=source,
            uid=uid,
            kind="minutes-text",
            payload=payloads["minutes-text"],
            publish=publish,
        )
        links = dict(updated.get("links") or {})
        links["minutes_text_artifact"] = artifact_url
        links["minutes_text_artifact_key"] = _document_key(
            source, uid, "minutes-text", payloads["minutes-text"]
        )
        updated["links"] = links
        minutes_text = dict(updated.get("minutes_text") or {})
        minutes_text.update({"url": minutes_url, "attempts": 0, "last_attempt": now.isoformat()})
        updated["minutes_text"] = minutes_text
        updated["minutes_votes"] = {"url": votes_url, "items": votes}
        updated["minutes_roster"] = {
            "url": roster_url,
            "members": roster,
            "status": f"{'parsed' if roster else 'empty'}@{MINUTES_ROSTER_PARSER_VERSION}",
        }
        roster_count = len(roster)
        action = "parsed" if roster else "empty"

    ep = record_to_episode(updated)
    fingerprint = stage_input_fingerprint(MinutesTextStage(), ep, city)
    completion = dict(updated.get("stage_completion") or {})
    marker = dict(completion.get("minutes_text") or {})
    marker.update(
        {
            "state": "complete-empty",
            "version": MinutesTextStage.version,
            "input_fingerprint": fingerprint,
            "output": None,
            "completed_at": now.isoformat(),
        }
    )
    completion["minutes_text"] = marker
    updated["stage_completion"] = completion
    plan = PlannedUpdate(
        source=source,
        uid=uid,
        old_status=old_status,
        new_status=updated["minutes_roster"]["status"],
        action=action,
        roster_count=roster_count,
    )
    return updated, plan


def _stored_for_record(rec: Mapping, *, uid: str, storage) -> tuple[str, int | None, str] | None:
    # Storage read failures raise (StorageReadUnavailable) and abort the record/source; None means
    # the artifact is absent, outdated, or unusable text, which is the clearing condition.
    ep = record_to_episode({**rec, "uid": rec.get("uid") or uid})
    minutes_url = (rec.get("links") or {}).get("minutes")
    if not isinstance(minutes_url, str) or not minutes_url:
        return None
    ctx = SimpleNamespace(storage=storage)
    return _stored_minutes(ctx, ep, expected_url=minutes_url)


def _clean_filter(values: list[str]) -> set[str] | None:
    cleaned = {value.strip() for value in values}
    cleaned.discard("")
    return cleaned or None


def plan_source(
    records: Mapping[str, dict],
    *,
    source: str,
    city,
    storage,
    uids: set[str] | None,
    publish: bool,
    now: datetime,
) -> list[tuple[str, dict, PlannedUpdate]]:
    """Plan every matching old-status record for one source without mutating ``records``."""
    plans: list[tuple[str, dict, PlannedUpdate]] = []
    for uid, rec in sorted(records.items()):
        if uids is not None and uid not in uids:
            continue
        if legacy_status(rec) is None:
            continue
        stored = _stored_for_record(rec, uid=uid, storage=storage)
        updated, plan = plan_record_update(
            rec,
            stored=stored,
            source=source,
            uid=uid,
            city=city,
            storage=storage,
            publish=publish,
            now=now,
        )
        plans.append((uid, updated, plan))
    return plans


def _print_plan(plan: PlannedUpdate) -> None:
    print(
        f"source {plan.source}: {plan.uid} {plan.old_status} -> {plan.new_status} "
        f"({plan.action}, roster={plan.roster_count})"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/site_config.yml")
    parser.add_argument("--cities-dir", default="config")
    parser.add_argument("--source", action="append", default=[], help="Filter to source key(s)")
    parser.add_argument("--uid", action="append", default=[], help="Filter to record UID(s)")
    parser.add_argument("--apply", action="store_true", help="Mutate remote state (else dry-run)")
    args = parser.parse_args(argv)

    source_filter = _clean_filter(args.source)
    uid_filter = _clean_filter(args.uid)
    site_cfg = load_site_config(args.config)
    cities = load_city_configs(args.cities_dir, site_cfg.get("defaults", {}))
    cities_by_sk: dict[str, list] = {}
    for city in cities:
        cities_by_sk.setdefault(source_key(city), []).append(city)
    storage = make_storage(site_cfg, "https://example.invalid", "docs")
    if storage is None:
        print("storage is not configured", file=sys.stderr)
        return 1

    total = 0
    failed = False
    with tempfile.TemporaryDirectory() as state_tmp:
        state_dir = Path(state_tmp)
        pull_state(storage, state_dir, only_prefixes=["sources/"], log=print)
        for sk, sk_cities in sorted(cities_by_sk.items(), key=lambda kv: kv[1][0].slug):
            if source_filter and sk not in source_filter:
                continue
            city = sk_cities[0]
            now = datetime.now(UTC)
            if not args.apply:
                plans = plan_source(
                    load_records(state_dir, sk),
                    source=sk,
                    city=city,
                    storage=storage,
                    uids=uid_filter,
                    publish=False,
                    now=now,
                )
                for _, _, plan in plans:
                    _print_plan(plan)
                total += len(plans)
                continue
            try:
                with record_write_lock(storage, sk, log=print) as assert_held:
                    remote = fetch_remote_records(storage, sk)
                    if remote is None:
                        print(
                            f"ERROR: remote record unreadable for {sk}; skipping",
                            file=sys.stderr,
                        )
                        failed = True
                        continue
                    plans = plan_source(
                        remote,
                        source=sk,
                        city=city,
                        storage=storage,
                        uids=uid_filter,
                        publish=True,
                        now=now,
                    )
                    if not plans:
                        continue
                    for uid, updated, plan in plans:
                        remote[uid] = updated
                        _print_plan(plan)
                    rel = f"sources/{sk}/episodes.json"
                    assert_held()
                    with tempfile.TemporaryDirectory() as scratch:
                        scratch_dir = Path(scratch)
                        save_records(scratch_dir, sk, remote)
                        staged = records_path(scratch_dir, sk)
                        assert_held()
                        storage.put_file(f"{STATE_PREFIX}/{rel}", staged, "application/json")
                    # publish_manifest_entries hashes the local copy, not the uploaded file.
                    save_records(state_dir, sk, remote)
                    if not publish_manifest_entries(storage, state_dir, [rel], log=print):
                        print(
                            f"ERROR: failed to update catalog/manifest.json for {sk}; "
                            "recover with: python scripts/prune_duplicate_uids.py "
                            f"--source {sk} --sync-manifest --apply",
                            file=sys.stderr,
                        )
                        failed = True
                    total += len(plans)
                    print(f"source {sk}: updated {len(plans)} record(s)")
            except Exception as exc:  # noqa: BLE001 -- report the source and continue
                print(f"ERROR: source {sk}: {exc}", file=sys.stderr)
                failed = True

    mode = "applied" if args.apply else "dry-run"
    print(f"Summary ({mode}): planned={total}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
