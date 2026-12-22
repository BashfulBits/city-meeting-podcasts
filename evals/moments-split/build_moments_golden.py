#!/usr/bin/env python3
"""Build the moments-split golden set from production state (review/68 section 8.1).

Reads episode records from the B2 state bucket (read-only): per-source
``episodes.json`` rows carry chapters, agenda, and a transcript object key.
Transcript bytes are fetched from the bucket and parsed with the production
segment parser, so golden segments match what the stage sends the model.

Inputs (all read-only):
  /tmp/tracker.json        [{issue, uid, chars4}] refused large episodes (#3223)
  /tmp/found_sources.json  {uid: "state/sources/<key>/"}

Selection, per the maintainer decision (choice 2 B+D):
  * 20 largest refused episodes (by transcript chars), and
  * a deterministic mix of small episodes that already have stored moments
    payload rows, sampled by sorted uid.
Episodes are split by whole episode dev/validation/test 50/25/25 and frozen
with content hashes in ``evals/moments-split/sets.json``; episode inputs go to
``evals/moments-split/golden/episodes.json``. Refused episodes have no stored
unsplit payload (they were refused): their ``unsplit`` is null and the scorer
compares split output against fresh unsplit + judge arms instead.

Run under the env wrapper that carries B2 read credentials:
    /usr/local/bin/citypods-env python3 evals/moments-split/build_moments_golden.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

OUT_DIR = HERE / "golden"
SETS_PATH = HERE / "sets.json"
LARGE_N = 20
SMALL_N = 12


def _content_hash(episode: dict) -> str:
    blob = json.dumps(episode, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


def _unsplit_from_record(record: dict) -> dict | None:
    moments = record.get("moments")
    if not isinstance(moments, dict):
        return None
    payload = {
        "summary_points": moments.get("summary_candidates") or [],
        "pull_quotes": moments.get("pullquote_candidates") or [],
        "decisions": moments.get("decision_candidates") or [],
    }
    if not any(payload.values()):
        return None
    return payload


def _episode_input(record: dict, s3, bucket: str, kind: str, issue: str | None) -> dict | None:
    from citypods.moments import parse_transcript_segments

    transcript = record.get("transcript") or {}
    key = transcript.get("key")
    if not key:
        return None
    raw = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    fmt = transcript.get("format") or "vtt"
    segments = parse_transcript_segments(raw, fmt)
    if not segments:
        return None
    chapters = []
    for index, row in enumerate(record.get("chapters") or []):
        chapters.append(
            {
                "chapter_id": str(index),
                "title": row.get("title") or "",
                "start": row.get("start"),
                "end": row.get("end"),
            }
        )
    if not chapters:
        chapters = [{"chapter_id": "0", "title": record.get("title") or "", "start": 0.0}]
    agenda = record.get("agenda_text") or {}
    agenda_text = ""
    if isinstance(agenda, dict):
        agenda_text = str(agenda.get("text") or agenda.get("native_text") or "")
    elif isinstance(agenda, str):
        agenda_text = agenda
    episode = {
        "episode_uid": record["uid"],
        "title": record.get("title") or "",
        "kind": kind,
        "issue": issue,
        "chapters": chapters,
        "segments": segments,
        "agenda_text": agenda_text,
        "unsplit": _unsplit_from_record(record),
        "chars4": sum(len(str(row.get("text") or "")) for row in segments) // 4,
    }
    episode["content_hash"] = _content_hash(episode)
    return episode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tracker", type=Path, default=Path("/tmp/tracker.json"))
    parser.add_argument("--sources", type=Path, default=Path("/tmp/found_sources.json"))
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    parser.add_argument("--sets", type=Path, default=SETS_PATH)
    args = parser.parse_args()

    import boto3

    tracker = {row["uid"]: row for row in json.loads(args.tracker.read_text())}
    found = json.loads(args.sources.read_text())
    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["B2_ENDPOINT"],
        aws_access_key_id=os.environ["B2_KEY_ID"],
        aws_secret_access_key=os.environ["B2_APP_KEY"],
        region_name="us-west-002",
    )
    bucket = os.environ["B2_BUCKET"]

    by_source: dict[str, dict] = {}
    for _uid, prefix in found.items():
        if prefix not in by_source:
            by_source[prefix] = json.loads(
                s3.get_object(Bucket=bucket, Key=prefix + "episodes.json")["Body"].read()
            ).get("episodes", {})
    large_records = []
    for uid, prefix in found.items():
        record = by_source[prefix].get(uid)
        if record is not None:
            large_records.append(record)
    print(f"refused records located: {len(large_records)}")

    # Size the refused episodes by transcript chars without downloading all VTTs:
    # use served duration as the ordering proxy, then fetch only the chosen 20.
    large_records.sort(key=lambda row: -(row.get("served_duration_seconds") or 0))
    large = []
    for record in large_records[:LARGE_N]:
        row = tracker.get(record["uid"]) or {}
        episode = _episode_input(record, s3, bucket, "large-refused", row.get("issue"))
        if episode is not None:
            large.append(episode)
            print(f"large {episode['episode_uid']} chars4={episode['chars4']}")

    # Small mix: episodes with a stored unsplit payload, shortest transcripts first
    # by duration, deterministic by uid; scan the same sources already loaded.
    small_candidates = []
    for _prefix, episodes in by_source.items():
        for uid, record in episodes.items():
            if uid in tracker:
                continue
            if _unsplit_from_record(record) is None:
                continue
            small_candidates.append(record)
    small_candidates.sort(key=lambda row: row["uid"])
    small = []
    for record in small_candidates:
        if len(small) >= SMALL_N:
            break
        episode = _episode_input(record, s3, bucket, "small-stored", None)
        if episode is not None and episode["chars4"] <= 60_000:
            small.append(episode)
            print(f"small {episode['episode_uid']} chars4={episode['chars4']}")
    print(f"small candidates with stored payload: {len(small_candidates)}")

    episodes = large + small
    episodes.sort(key=lambda row: row["episode_uid"])
    n_dev = round(len(episodes) * 0.5)
    n_val = round(len(episodes) * 0.25)
    sets = {
        "version": "v1",
        "note": (
            "Built by evals/moments-split/build_moments_golden.py from production B2 state "
            "(read-only): 20 largest refused r6-moments episodes from tracker "
            "#3223 plus stored-moments small mix. Split by whole episode "
            "50/25/25. Refused episodes carry unsplit=null (no stored payload "
            "exists); small episodes carry the stored payload as reference."
        ),
        "dev": [row["episode_uid"] for row in episodes[:n_dev]],
        "validation": [row["episode_uid"] for row in episodes[n_dev : n_dev + n_val]],
        "test": [row["episode_uid"] for row in episodes[n_dev + n_val :]],
        "set_hash": hashlib.sha256(
            json.dumps([row["content_hash"] for row in episodes]).encode()
        ).hexdigest()[:24],
        "counts": {"large": len(large), "small": len(small), "total": len(episodes)},
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "episodes.json").write_text(
        json.dumps(episodes, ensure_ascii=False), encoding="utf-8"
    )
    args.sets.write_text(json.dumps(sets, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {args.out_dir / 'episodes.json'} ({len(episodes)} episodes)")
    print(
        f"sets: dev={len(sets['dev'])} validation={len(sets['validation'])} "
        f"test={len(sets['test'])} set_hash={sets['set_hash']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
