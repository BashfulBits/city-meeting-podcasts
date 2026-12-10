"""Make a request that is too large to submit visible (``scripts/oversize_issue.py``).

Every producer that holds or drops work because it exceeds the token limits records it here. The
lane workflow turns each row into one warning issue.
"""

from __future__ import annotations

import json
import os
from typing import Any

REPORT_ENV = "CITYPODS_OVERSIZE_REPORT"
REPORT_FILE = "llm-oversize-events.jsonl"


def report_path() -> str:
    """The configured file, else the runner's temp directory, else nowhere (print only)."""
    path = os.environ.get(REPORT_ENV, "").strip()
    runner_temp = os.environ.get("RUNNER_TEMP", "").strip()
    return path or (os.path.join(runner_temp, REPORT_FILE) if runner_temp else "")


def record_oversize(
    *,
    lane: str,
    reason: str,
    uid: str | None = None,
    input_tokens: int | None = None,
    limit: int | None = None,
    **details: Any,
) -> None:
    """Warn and record one request that cannot be submitted. Never raises."""
    event = {
        "lane": lane,
        "reason": reason,
        "uid": uid,
        "input_tokens": input_tokens,
        "limit": limit,
        **details,
    }
    message = (
        f"{lane} {uid or details.get('recipe_hash')}: "
        f"{input_tokens} estimated tokens, limit {limit} ({reason})"
    )
    # Escaped so provider-influenced text cannot start a second workflow command.
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::warning title=LLM request too large::{message}", flush=True)
    path = report_path()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True, default=str) + "\n")
    except OSError as exc:
        print(f"llm oversize report: could not record the event ({exc})", flush=True)
