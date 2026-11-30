#!/usr/bin/env python
"""Read-only recount of chapter-locator packets against the route cap (GH#2651, review/65 s2).

For every episode in a synced copy of the state tree (``sources/*/episodes.json``) that has
accepted agenda items and a transcript, build the SAME request the producer builds
(``_locator_messages`` + ``estimate_tokens``, no cap check, so over-cap packets are measured rather
than refused) from the public CDN transcript, and histogram ``input_tokens`` against the scored
ceiling (191,294), the route cap, and 2x / 3x the cap.

Read-only and offline except for public GETs of ``transcripts/...`` objects under
``--cdn-base-url``, made through ``citypods.http.make_session`` (https-only, no private/loopback
destinations, redirect and size caps: the SSRF gate). No credentials, no provider call, no write
outside ``--out`` / ``--cache-dir``.

    python scripts/locator_split_recount.py --state-dir STATE --cdn-base-url https://CDN/ \\
        --cache-dir /tmp/recount-cache --out recount.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from citypods.chapter_locator import (
    LocatorAgendaItem,
    build_locator_units,
    locator_overflow_max_input_tokens,
)
from citypods.chapter_locator import _locator_messages as locator_messages
from citypods.chapter_locator_split import SCORED_CEILING, part_budget
from citypods.compute.llm_policy import estimate_tokens

_DONE_STATUSES = {"completed", "accepted", "not_applicable"}


def band_edges(cap: int, scored: int = SCORED_CEILING) -> list[tuple[str, int | None]]:
    """Upper bounds (inclusive) of the reporting bands; ``None`` means unbounded."""
    return [
        (f"<= {scored:,} (scored)", scored),
        (f"{scored + 1:,} to {cap:,} (single unscored call)", cap),
        (f"{cap + 1:,} to {2 * cap:,} (over cap, 2x)", 2 * cap),
        (f"{2 * cap + 1:,} to {3 * cap:,} (over cap, 3x)", 3 * cap),
        (f"> {3 * cap:,} (over cap, beyond 3x)", None),
    ]


def histogram(sizes: Sequence[int], cap: int, scored: int = SCORED_CEILING) -> dict[str, Any]:
    """Counts per band plus the exact over-cap total and the split part counts."""
    edges = band_edges(cap, scored)
    counts = {label: 0 for label, _ in edges}
    for size in sizes:
        for label, upper in edges:
            if upper is None or size <= upper:
                counts[label] += 1
                break
    over = sorted(size for size in sizes if size > cap)
    budget = part_budget(cap)
    return {
        "packets": len(sizes),
        "route_cap": cap,
        "scored_ceiling": scored,
        "bands": counts,
        "over_cap": len(over),
        "over_cap_sizes": over,
        "largest": max(sizes, default=0),
        # Lower bound on parts at the part budget, ignoring agenda overhead and overlap.
        "parts_at_part_budget": [math.ceil(size / budget) for size in over],
        "parts_at_route_cap": [math.ceil(size / cap) for size in over],
    }


def agenda_items(record: Mapping[str, Any]) -> list[LocatorAgendaItem]:
    """The accepted agenda items the producer hands the locator (same field mapping)."""
    raw = record.get("generated_agenda_candidates") or {}
    items = []
    for item in raw.get("items") or []:
        if not isinstance(item, Mapping) or item.get("status") != "accepted":
            continue
        items.append(
            LocatorAgendaItem(
                index=int(item["index"]),
                title=str(item.get("title") or ""),
                evidence_text=str(item.get("evidence_text") or ""),
                locator_cues=tuple(item.get("locator_cues") or ()),
                display_ref=item.get("display_ref"),
            )
        )
    return items


def pending(record: Mapping[str, Any]) -> bool:
    status = (record.get("generated_agenda_candidates") or {}).get("locator_status")
    return status not in _DONE_STATUSES


def iter_records(state_dir: Path) -> Iterator[tuple[str, Mapping[str, Any]]]:
    for path in sorted(state_dir.glob("sources/*/episodes.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for uid, record in sorted((data.get("episodes") or {}).items()):
            if isinstance(record, Mapping):
                yield str(uid), record


def fetch_public(session, base_url: str, key: str, cache_dir: Path | None) -> bytes | None:
    """GET one public object through the guarded session (SSRF gate); cached on disk."""
    from citypods.http import fetch_document_bytes

    cached = cache_dir / key.replace("/", "__") if cache_dir else None
    if cached is not None and cached.exists():
        return cached.read_bytes()
    try:
        data, _ = fetch_document_bytes(session, f"{base_url.rstrip('/')}/{key}")
    except Exception as exc:  # noqa: BLE001 -- one unreachable object must not abort the recount
        print(f"skip {key}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    if cached is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(data)
    return data


def packet_size(record: Mapping[str, Any], words: bytes | None, vtt: bytes | None) -> int | None:
    items = agenda_items(record)
    units, _ = build_locator_units(words_data=words, vtt_data=vtt)
    if not items or not units:
        return None
    return estimate_tokens(list(locator_messages(items, units)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--cdn-base-url", required=True, help="public base URL of the CDN")
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--include-completed", action="store_true", help="also size episodes already located"
    )
    args = parser.parse_args(argv)

    from citypods.http import make_session

    session = make_session()
    cap = locator_overflow_max_input_tokens()
    sizes: dict[str, int] = {}
    skipped = 0
    for uid, record in iter_records(args.state_dir):
        if not agenda_items(record) or not (args.include_completed or pending(record)):
            continue
        transcript = record.get("transcript") or {}
        words = vtt = None
        if transcript.get("words_key"):
            words = fetch_public(
                session, args.cdn_base_url, transcript["words_key"], args.cache_dir
            )
        if not words and transcript.get("key"):
            vtt = fetch_public(session, args.cdn_base_url, transcript["key"], args.cache_dir)
        size = packet_size(record, words, vtt)
        if size is None:
            skipped += 1
            continue
        sizes[uid] = size
    report = histogram(list(sizes.values()), cap)
    report["skipped_no_transcript_or_agenda"] = skipped
    report["over_cap_uids"] = sorted(uid for uid, size in sizes.items() if size > cap)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        args.out.write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
