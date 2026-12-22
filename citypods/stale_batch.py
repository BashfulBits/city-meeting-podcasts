"""One issue per batch of stale-feed incidents: its hidden state, and the markers that find it.

Shared by the audit, which writes the issue, and ``scripts/stale_commands.py``, which reads it.
"""

from __future__ import annotations

import json
import re

MARKER = "<!-- citypods:stale-batch:v2 -->"
CAPACITY = 40  # keeps the worst-case body under GitHub's 65,536-character limit
_STATE_RE = re.compile(r"<!-- citypods:stale-batch-state\n(.*?)\n-->", re.DOTALL)
CHECKS = ("stale", "dormant-resumed")
SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def state_block(incidents: list[dict]) -> str:
    payload = json.dumps(incidents, sort_keys=True).replace("-->", "--\\u003e")
    return f"<!-- citypods:stale-batch-state\n{payload}\n-->"


def parse_incidents(body: str) -> list[dict]:
    """The incidents a batch issue records; rows that are not well-formed are dropped."""
    match = _STATE_RE.search(body or "")
    if MARKER not in (body or "") or not match:
        return []
    try:
        rows = json.loads(match.group(1))
    except ValueError:
        return []
    return [
        row
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and row.get("check") in CHECKS
        and SLUG_RE.fullmatch(str(row.get("slug") or ""))
    ]
