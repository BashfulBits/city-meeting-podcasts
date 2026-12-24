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

from citypods.audit import Finding, is_stored_data_check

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


def _parse(first_seen: str | None, now: datetime) -> datetime | None:
    if not first_seen:
        return None
    try:
        seen = datetime.fromisoformat(first_seen)
    except ValueError:
        return None
    return seen if seen.tzinfo else seen.replace(tzinfo=now.tzinfo)


def apply_confirmation(
    findings: Iterable[Finding],
    pending: dict[str, str],
    *,
    now: datetime,
    checks_with_open_issue: Collection[str] = (),
    audited_slugs: Collection[str] | None = None,
    skipped_checks: Collection[str] = (),
    unevaluated_slugs: Collection[str] = (),
    stored_checked_slugs: Collection[str] = (),
) -> tuple[list[Finding], dict[str, str], list[Finding]]:
    """Return ``(findings_to_file, new_pending, held)``.

    ``new_pending`` records every currently-bad gated ``(check, feed)`` (keeping its original
    first-seen time) and forgets the ones that cleared, so a recurring blip restarts its clock.

    Entries this run could not have observed are carried over untouched: checks in
    ``skipped_checks`` (e.g. ``dead-enclosure`` on a run without ``--enclosures``), feeds
    outside ``audited_slugs`` (a ``--city`` scoped run) and ``unevaluated_slugs`` (the provider
    fetch failed). Stored-data checks did run for ``stored_checked_slugs``, so theirs are not
    carried; ``view-cap`` rows are keyed by provider and are carried whenever any fetch failed.
    An unparseable stored timestamp is replaced with ``now`` rather than kept forever."""
    passed: list[Finding] = []
    held: list[Finding] = []
    skipped = set(skipped_checks)
    new_pending: dict[str, str] = {}
    for key, value in pending.items():
        check, _, slug = key.partition("|")
        unevaluated = not (is_stored_data_check(check) and slug in stored_checked_slugs) and (
            slug in unevaluated_slugs or (check == "view-cap" and unevaluated_slugs)
        )
        if (
            check in skipped
            or unevaluated
            or (audited_slugs is not None and slug not in audited_slugs)
        ):
            new_pending[key] = value
    for f in findings:
        if f.check not in CONFIRM_CHECKS:
            passed.append(f)
            continue
        key = _key(f.check, f.slug)
        seen = _parse(pending.get(key), now)
        new_pending[key] = seen.isoformat() if seen else now.isoformat()
        if f.check in checks_with_open_issue or (
            seen is not None and now - seen >= timedelta(hours=MIN_AGE_HOURS)
        ):
            passed.append(f)
        else:
            held.append(f)
    return passed, new_pending, held
