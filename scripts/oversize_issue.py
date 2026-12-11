#!/usr/bin/env python
"""File one warning tracker issue per oversize failure type.

Reads the JSON-lines rows ``citypods.compute.oversize_report`` wrote and groups them by
``(lane, reason)``. An open tracker for the group files nothing, so a held backlog does not
repeat every run. A closed tracker is never reopened: new events after closure file a dated
follow-up tracker that links the prior digest. Needs ``gh`` with ``issues: write``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

Runner = Callable[[Sequence[str]], str]
# A catalog fault could refuse a whole backlog at once; file a few trackers and say if any
# were left out.
MAX_NEW_ISSUES = 10
# Rows per tracker sample table; enough to show the shape without pasting the whole backlog.
SAMPLE_ROWS = 5

REASON_DESCRIPTIONS = {
    "refused_by_worker": (
        "The dispatch Worker recorded an `unadmissible` terminal: under its live admission it "
        "found no eligible route for the recipe. A request accepted on any route is not filed "
        "here; only a refusal on every eligible route reaches this tracker."
    ),
    "over_input_cap": (
        "The producer held a packet above its configured overflow/input cap before submission."
    ),
    "over_route_context": (
        "A direct call exceeded one physical route's context window before any provider call."
    ),
}

REASON_ACTIONS = {
    "refused_by_worker": (
        "Check the Worker's route stats/calibration for this lane: live prompt caps, learned "
        "accepted/rejected sizes, per-minute input quota limits, and backup-model thresholds. "
        "Then shrink/split the packet, fix the lane's packing ceiling, or add a fitting route. "
        "Do not reopen one issue per UID."
    ),
    "over_input_cap": (
        "Split or shrink the packet below the lane's overflow cap; if the cap itself is wrong, "
        "fix the producer's packing ceiling."
    ),
    "over_route_context": (
        "Send the direct call on a larger route or shrink the prompt below that route's limits."
    ),
}


def _gh(args: Sequence[str]) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def _plain(value: object) -> str:
    """Provider-derived text, kept from mentioning anyone or leaving its code block."""
    return str(value).replace("@", "@​").replace("```", "'''")


def load_events(lines: Sequence[str]) -> list[dict[str, Any]]:
    """All usable rows; unreadable rows and rows without lane/reason are skipped."""
    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or not event.get("lane") or not event.get("reason"):
            continue
        events.append(event)
    return events


def group_digest(lane: object, reason: object) -> str:
    """Stable id for one failure type; embedded in the tracker title for later dedupe."""
    identity = json.dumps([lane, reason])
    return hashlib.sha256(identity.encode()).hexdigest()[:10]


def group_events(events: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Group rows by ``(lane, reason)``, preserving first-seen order."""
    groups: dict[str, dict[str, Any]] = {}
    for event in events:
        lane, reason = event.get("lane"), event.get("reason")
        digest = group_digest(lane, reason)
        group = groups.setdefault(
            digest, {"lane": lane, "reason": reason, "digest": digest, "events": []}
        )
        group["events"].append(event)
    return groups


def _ints(values: Sequence[object]) -> list[int]:
    return [value for value in values if isinstance(value, int) and not isinstance(value, bool)]


def _describe_range(values: Sequence[int]) -> str:
    if not values:
        return "unknown"
    if len(values) == 1:
        return f"{values[0]:,}"
    return f"{min(values):,}..{max(values):,}"


def group_stats(group: dict[str, Any]) -> dict[str, Any]:
    """Counts and token ranges for one tracker body."""
    events = group["events"]
    uids = {str(event.get("uid")) for event in events if event.get("uid") is not None}
    recipes = {
        str(event.get("recipe_hash")) for event in events if event.get("recipe_hash") is not None
    }
    inputs = _ints([event.get("input_tokens") for event in events])
    outputs = _ints([event.get("output_budget") for event in events])
    static_known = [event for event in events if isinstance(event.get("static_fit"), bool)]
    static_fit = sum(1 for event in static_known if event.get("static_fit") is True)
    return {
        "events": len(events),
        "unique_uids": len(uids),
        "unique_recipes": len(recipes),
        "input_range": _describe_range(inputs),
        "output_range": _describe_range(outputs),
        "static_fit": f"{static_fit}/{len(static_known)}" if static_known else "unknown",
    }


def issue_title(group: dict[str, Any]) -> str:
    lane, reason = _plain(group["lane"]), _plain(group["reason"])
    return f"Warning: LLM request too large: {lane} ({reason}) tracker [{group['digest']}]"


def followup_title(group: dict[str, Any], today: str) -> str:
    """A dated follow-up tracker for a group whose prior tracker already closed.

    The digest stays in the title so the lineage is searchable; the date keeps each
    reoccurrence distinct. Closed trackers are never reopened.
    """
    lane, reason = _plain(group["lane"]), _plain(group["reason"])
    return (
        f"Warning: LLM request too large: {lane} ({reason}) follow-up {today} [{group['digest']}]"
    )


def _fitting_cell(event: dict[str, Any], reason: object) -> str:
    """The sample's fitting routes; worker refusals pair each route with its static cap."""
    fitting = event.get("fitting_routes")
    caps = event.get("effective_input_caps")
    if reason == "refused_by_worker" and isinstance(caps, Mapping):
        if not isinstance(fitting, list):
            return "unknown"
        if not fitting:
            return "none"
        return ", ".join(f"{_plain(route)} ({caps.get(route)})" for route in fitting)
    return str(len(fitting)) if isinstance(fitting, list) else "unknown"


def _sample_table(group: dict[str, Any]) -> str:
    rows = ["| Sample | Input tokens | Limit | Output budget | Fitting routes | Static fit |"]
    rows.append("|---|---|---|---|---|---|")
    for event in group["events"][:SAMPLE_ROWS]:
        subject = event.get("uid") or event.get("recipe_hash") or "(unknown)"
        rows.append(
            f"| `{_plain(subject)}` | {event.get('input_tokens')} | "
            f"{event.get('limit')} | {event.get('output_budget')} | "
            f"{_fitting_cell(event, group.get('reason'))} | {event.get('static_fit')} |"
        )
    if len(group["events"]) > SAMPLE_ROWS:
        rows.append(f"| _+{len(group['events']) - SAMPLE_ROWS} more in logs_ | | | | | |")
    return "\n".join(rows)


def issue_body(group: dict[str, Any], run_url: str) -> str:
    lane, reason = _plain(group["lane"]), _plain(group["reason"])
    stats = group_stats(group)
    description = REASON_DESCRIPTIONS.get(
        str(group["reason"]),
        "Held or dropped work that exceeded the token limits for this lane and reason.",
    )
    action = REASON_ACTIONS.get(
        str(group["reason"]), "Shrink/split the packet or add a route that fits it."
    )
    return f"""Repeated oversize reports for one failure type. Per-request issues for this group
are consolidated here; new occurrences update the logs, not the issue count.

{description}

The reported static limit is output-aware (input plus output budget against each allowed
route's context/output ceilings), but it is still static: it excludes the Worker's live
admission state such as counted tokenizer ratios, learned prompt caps, learned
accepted/rejected sizes, per-minute input quota limits, and backup-model thresholds. A
refusal below the static cap can therefore still be genuine.

| Field | Value |
|---|---|
| Lane | {lane} |
| Reason | {reason} |
| Group digest | `{group["digest"]}` |
| Events in this report | {stats["events"]} |
| Unique UIDs | {stats["unique_uids"]} |
| Unique recipes | {stats["unique_recipes"]} |
| Estimated input tokens (chars/4) | {stats["input_range"]} |
| Output budget tokens | {stats["output_range"]} |
| Events with a statically fitting route | {stats["static_fit"]} |
| Run | {run_url} |

{_sample_table(group)}

Suggested action: {action}
"""


def report(events: Sequence[dict[str, Any]], run_url: str, gh: Runner = _gh) -> None:
    from datetime import UTC, datetime

    created = 0
    for group in group_events(events).values():
        search = f'in:title "{group["digest"]}"'
        open_found = gh(
            ["issue", "list", "--state", "open", "--search", search, "--json", "number"]
        )
        if json.loads(open_found or "[]"):
            # An open tracker already covers this failure type: log, do not duplicate.
            continue
        closed_found = gh(
            ["issue", "list", "--state", "closed", "--search", search, "--json", "number"]
        )
        closed = json.loads(closed_found or "[]")
        if created == MAX_NEW_ISSUES:
            print(f"::warning::more than {MAX_NEW_ISSUES} oversize groups; rest are in logs")
            return
        if closed:
            # Never reopen: a reoccurrence after closure files a dated follow-up.
            today = datetime.now(UTC).date().isoformat()
            body = issue_body(group, run_url) + (
                "\nPrior tracker for this failure type already closed; "
                "this follow-up continues it without reopening.\n"
            )
            gh(
                [
                    "issue",
                    "create",
                    "--title",
                    followup_title(group, today),
                    "--body",
                    body,
                ]
            )
        else:
            gh(
                [
                    "issue",
                    "create",
                    "--title",
                    issue_title(group),
                    "--body",
                    issue_body(group, run_url),
                ]
            )
        created += 1


def main() -> int:
    path = os.environ.get("CITYPODS_OVERSIZE_REPORT") or os.path.join(
        os.environ.get("RUNNER_TEMP", ""), "llm-oversize-events.jsonl"
    )
    if not Path(path).is_file():
        print("no oversize requests to report")
        return 0
    events = load_events(Path(path).read_text(encoding="utf-8").splitlines())
    report(events, os.environ.get("RUN_URL", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
