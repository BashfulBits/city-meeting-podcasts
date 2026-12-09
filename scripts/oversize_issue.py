#!/usr/bin/env python
"""File one warning issue per request that was too large to submit.

Reads the JSON-lines rows ``citypods.compute.oversize_report`` wrote. A row already covered by an
issue (open or closed) files nothing, so a held meeting does not repeat every run. Needs ``gh``
with ``issues: write``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

Runner = Callable[[Sequence[str]], str]
# A catalog fault could refuse a whole backlog at once; file a few and say how many were left.
MAX_NEW_ISSUES = 10


def _gh(args: Sequence[str]) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def _plain(value: object) -> str:
    """Provider-derived text, kept from mentioning anyone or leaving its code block."""
    return str(value).replace("@", "@​").replace("```", "'''")


def distinct_events(lines: Sequence[str]) -> list[dict[str, Any]]:
    """One event per lane, subject and reason; unreadable lines are skipped."""
    events: dict[str, dict[str, Any]] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or not event.get("lane"):
            continue
        subject = event.get("uid") or event.get("recipe_hash")
        identity = json.dumps([event["lane"], subject, event.get("reason")])
        event["digest"] = hashlib.sha256(identity.encode()).hexdigest()[:10]
        events[event["digest"]] = event
    return list(events.values())


def issue_title(event: dict[str, Any]) -> str:
    subject = event.get("uid") or event.get("recipe_hash")
    return _plain(f"Warning: LLM request too large: {event['lane']} {subject} [{event['digest']}]")


def issue_body(event: dict[str, Any], run_url: str) -> str:
    return f"""A request was not submitted because it exceeds the token limits. It stays held until
the packet shrinks or a route that fits it appears.

| Field | Value |
|---|---|
| Lane | {_plain(event.get("lane"))} |
| UID | `{_plain(event.get("uid"))}` |
| Estimated input tokens (chars/4) | {event.get("input_tokens")} |
| Limit | {event.get("limit")} |
| Reason | {_plain(event.get("reason"))} |
| Run | {run_url} |

```json
{_plain(json.dumps(event, indent=2, sort_keys=True))}
```
"""


def report(events: Sequence[dict[str, Any]], run_url: str, gh: Runner = _gh) -> None:
    created = 0
    for event in events:
        search = f'in:title "{event["digest"]}"'
        found = gh(["issue", "list", "--state", "all", "--search", search, "--json", "number"])
        if json.loads(found or "[]"):
            continue
        if created == MAX_NEW_ISSUES:
            print(f"::warning::more than {MAX_NEW_ISSUES} oversize requests; the rest are in logs")
            return
        gh(["issue", "create", "--title", issue_title(event), "--body", issue_body(event, run_url)])
        created += 1


def main() -> int:
    path = os.environ.get("CITYPODS_OVERSIZE_REPORT") or os.path.join(
        os.environ.get("RUNNER_TEMP", ""), "llm-oversize-events.jsonl"
    )
    if not Path(path).is_file():
        print("no oversize requests to report")
        return 0
    events = distinct_events(Path(path).read_text(encoding="utf-8").splitlines())
    report(events, os.environ.get("RUN_URL", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
