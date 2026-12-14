"""Confirm-before-open gate for feed-health findings (self-heal, GH#3037 follow-up).

A transient provider blip fires some checks on the first bad run and files an issue that the next
run would have closed. For the *transient-prone* checks below, a finding only reaches issue
filing once the same ``(check, feed)`` has also been bad on an earlier run at least
``MIN_AGE_HOURS`` ago (so two audits minutes apart do not count as "two runs").

The gate never suppresses findings for a check that already has an open issue: dropping a row
from an open issue would close it, so existing issues keep updating exactly as before.

State is a tiny JSON map ``{"<check>|<slug>": "<first-bad ISO timestamp>"}`` that the workflow
persists between daily runs with ``actions/cache``. A missing or corrupt file means "nothing seen
yet" (fail-quiet: at worst an issue opens one run later).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta
from pathlib import Path

from citypods.audit import Finding

# Checks that fire on a single bad observation and routinely clear by themselves.
CONFIRM_CHECKS = frozenset(
    {
        "dead-enclosure",
        "drift",
        "view-cap",
        "media-too-large",
        "roster-quality",
        "meetings-url-dead",
    }
)
MIN_AGE_HOURS = 12


def _key(check: str, slug: str) -> str:
    return f"{check}|{slug}"


def load_pending(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def save_pending(path: Path, pending: dict[str, str]) -> None:
    path.write_text(json.dumps(dict(sorted(pending.items())), indent=0) + "\n")


def _age_ok(first_seen: str | None, now: datetime) -> bool:
    if not first_seen:
        return False
    try:
        seen = datetime.fromisoformat(first_seen)
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=now.tzinfo)
    return now - seen >= timedelta(hours=MIN_AGE_HOURS)


def apply_confirmation(
    findings: Iterable[Finding],
    pending: dict[str, str],
    *,
    now: datetime,
    checks_with_open_issue: Collection[str] = (),
) -> tuple[list[Finding], dict[str, str], list[Finding]]:
    """Return ``(findings_to_file, new_pending, held)``.

    ``new_pending`` records every currently-bad gated ``(check, feed)`` (keeping its original
    first-seen time) and forgets the ones that cleared, so a recurring blip restarts its clock."""
    passed: list[Finding] = []
    held: list[Finding] = []
    new_pending: dict[str, str] = {}
    for f in findings:
        if f.check not in CONFIRM_CHECKS:
            passed.append(f)
            continue
        key = _key(f.check, f.slug)
        first = pending.get(key)
        new_pending[key] = first or now.isoformat()
        if f.check in checks_with_open_issue or _age_ok(first, now):
            passed.append(f)
        else:
            held.append(f)
    return passed, new_pending, held
