#!/usr/bin/env python
"""Ask the next Audio run to re-read hosted recordings that are far shorter than declared.

The silence planner marks a recording partial (GH#851) when its decoded audio is under 90% of
what the source advertises. Episodes planned before the source cache could prove a whole file had
arrived compared the audio-only copy with itself, so they stayed ``available`` with no notice. A
finished timeline is never re-planned on its own, so this stamps the ``timeline-replan`` repair
flag on them.

If the size proof fails for a copy holding 50-90% of the declared length, the planner passes it and
the flag expires. Run the dry run again after the Audio runs to see what is still unmarked.

Named ``--uid`` records are flagged whatever their length, and a confirmed-partial verdict on one
is cleared so the recording is judged again.

The flag expires by itself once a successful fetch gives a verdict (see
``citypods.integrity``). A confirmation needs two Audio runs. Nothing is re-encoded here.

Safe by default: **dry-run unless ``--apply``**, and it needs ``--uid`` (repeatable, or
comma-separated) or ``--all``. Records carrying another active repair are left alone.

    PYTHONPATH=. python scripts/flag_short_recordings.py --all
    PYTHONPATH=. python scripts/flag_short_recordings.py --uid <uid>,<uid> --apply
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from citypods.availability import CONFIRMED_PARTIAL, WITHHELD_STATES
from citypods.config import load_city_configs, load_site_config
from citypods.integrity import (
    REPAIR_TIMELINE_REPLAN,
    SOURCE_SHORT_RECHECK,
    TIMELINE_AUDIO,
    build_timeline_audio_integrity,
)
from citypods.records import load_records, save_records, source_key
from citypods.silence import _SOURCE_TRUNCATION_MIN_RATIO
from citypods.state import resolve_state_dir
from citypods.statesync import pull_state, push_record_changes, snapshot_records
from citypods.storage import make_storage


def short_ratio(rec: dict, *, named: bool = False) -> float | None:
    """Decoded/declared length for a hosted, published record to recheck, else ``None``.

    A record the operator names is rechecked whatever its length, and even when already confirmed
    partial: a cut-off copy can lose less than the planner's ratio, or be confirmed by mistake.
    """
    declared = rec.get("duration")
    sources = rec.get("sources") or []
    # The silence planner only re-reads single-file recordings.
    if not (rec.get("audio") or {}).get("url") or not declared or len(sources) != 1:
        return None
    source = sources[0]
    if source.get("duration_basis") != "decoded" or not source.get("duration"):
        return None
    availability = rec.get("media_availability") or {}
    state = availability.get("operator_override") or availability.get("state")
    if state in WITHHELD_STATES or availability.get("operator_override"):
        return None
    ratio = source["duration"] / declared
    if named:
        return ratio
    if state == CONFIRMED_PARTIAL:
        return None
    return ratio if ratio < _SOURCE_TRUNCATION_MIN_RATIO else None


def flag_records(records: dict, *, uids: set[str] | None, cohort: str) -> list[tuple]:
    """Flag every selected short record in place; return ``(uid, ratio, outcome)`` rows."""
    rows = []
    for key, rec in records.items():
        uid = str(rec.get("uid") or key)
        if uids is not None and uid not in uids:
            continue
        ratio = short_ratio(rec, named=uids is not None)
        if ratio is None:
            continue
        integrity = dict(rec.get("integrity") or {})
        current = integrity.get(TIMELINE_AUDIO) or {}
        if current.get("repair") and current.get("status") not in ("ok", SOURCE_SHORT_RECHECK):
            rows.append((uid, ratio, f"skipped: active repair {current.get('status')}"))
            continue
        block = build_timeline_audio_integrity(
            status=SOURCE_SHORT_RECHECK,
            timeline_duration=None,
            container_duration=None,
            stream_sample_duration=None,
            repair=[REPAIR_TIMELINE_REPLAN],
        )
        block["repair_cohort"] = cohort
        integrity[TIMELINE_AUDIO] = block
        records[key] = {**rec, "integrity": integrity}
        # A confirmed verdict waits out a 30-day recheck that no repair flag bypasses, so drop it
        # and let the recording be judged again.
        if (rec.get("media_availability") or {}).get("state") == CONFIRMED_PARTIAL:
            records[key]["media_availability"] = None
            rows.append((uid, ratio, "flagged, partial verdict cleared"))
        else:
            rows.append((uid, ratio, "flagged"))
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--uid", action="append", default=[], help="record UID(s) to flag")
    ap.add_argument("--all", action="store_true", help="flag every short hosted recording")
    ap.add_argument("--cohort", default="short-recheck", help="label stamped on each flag")
    ap.add_argument("--apply", action="store_true", help="actually mutate state (default: dry-run)")
    ap.add_argument("--site-config", default="config/site_config.yml")
    ap.add_argument("--config-dir", default="config")
    ap.add_argument("--output-dir", default="docs")
    args = ap.parse_args(argv)

    uids = {u.strip() for value in args.uid for u in value.split(",") if u.strip()}
    if bool(uids) == args.all:
        ap.error("give either --uid or --all")

    site_config = load_site_config(args.site_config)
    cities = load_city_configs(args.config_dir, site_config.get("defaults", {}))
    storage = make_storage(site_config, "https://example.invalid", args.output_dir)
    state_dir = resolve_state_dir(site_config, args.output_dir)
    if args.apply and storage is None:
        print("--apply requires a configured storage backend")
        return 1
    if storage is not None:
        print(f"state: pulled {pull_state(storage, state_dir)} file(s) from durable storage")

    keys = sorted({source_key(c) for c in cities})
    baseline = tempfile.TemporaryDirectory()
    snapshot_records(state_dir, keys, Path(baseline.name))

    touched: set[str] = set()
    seen: set[str] = set()
    flagged = 0
    for key in keys:
        records = load_records(state_dir, key)
        rows = flag_records(records, uids=uids or None, cohort=args.cohort)
        for uid, ratio, outcome in rows:
            print(f"  {key} uid={uid} decoded/declared={ratio:.2f} {outcome}")
            seen.add(uid)
        count = sum(outcome.startswith("flagged") for *_, outcome in rows)
        if count:
            flagged += count
            touched.add(key)
            if args.apply:
                save_records(state_dir, key, records)

    for uid in sorted(uids - seen):
        print(f"  uid={uid} not a hosted single-file recording that can be rechecked")
    if not flagged:
        print("nothing to flag")
        return 1

    if args.apply:
        pushed = push_record_changes(storage, state_dir, Path(baseline.name), touched)
        print(f"state: pushed {pushed} of {len(touched)} source record file(s)")
        if pushed < len(touched):
            print("some sources were not pushed (see warnings); run this again")
            return 1
    verb = "flagged" if args.apply else "would be flagged (dry-run); add --apply to make changes"
    print(f"\n{flagged} record(s) {verb}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
