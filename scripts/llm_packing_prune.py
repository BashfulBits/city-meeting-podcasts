#!/usr/bin/env python3
"""Delete packet records more than 30 days old (review/78 §10.5). Dry run unless ``--apply``.

Only ``llm_packing/<YYYY-MM-DD>/<name>.jsonl`` objects are ever deleted; anything else under the
prefix is reported and kept. A B2 lifecycle rule cannot do this: it would overlap the bucket-wide
version-retention rule, which B2 rejects. Deleted versions stay recoverable for that rule's window.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from citypods.compute.llm_packing import PREFIX  # noqa: E402

KEEP_DAYS = 30
_KEY = re.compile(re.escape(PREFIX) + r"(\d{4}-\d{2}-\d{2})/[^/]+\.jsonl")


def expired(keys: Iterable[str], today: date) -> tuple[list[str], list[str]]:
    """``(keys to delete, unrecognised keys kept)``."""
    cutoff = today - timedelta(days=KEEP_DAYS)
    old: list[str] = []
    odd: list[str] = []
    for key in keys:
        match = _KEY.fullmatch(key)
        try:
            day = date.fromisoformat(match.group(1)) if match else None
        except ValueError:
            day = None
        if day is None:
            odd.append(key)
        elif day < cutoff:
            old.append(key)
    return old, odd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="delete (default: only report)")
    args = parser.parse_args(argv)

    from citypods.storage.s3 import b2_from_env

    storage = b2_from_env()
    if storage is None:
        print("B2 environment absent: nothing to prune.")
        return 0
    keys = [key for key, _modified in storage.list_objects(PREFIX)]
    old, odd = expired(keys, datetime.now(UTC).date())
    if odd:
        print(f"::warning::{len(odd)} unrecognised object(s) under {PREFIX} were kept.")
    if args.apply:
        for key in old:
            storage.delete(key)
    verb = "Deleted" if args.apply else "Would delete"
    print(f"{verb} {len(old)} of {len(keys)} packet record object(s) over {KEEP_DAYS} days old.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
