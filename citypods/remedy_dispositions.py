"""Durable, source-scoped maintainer dispositions for unexpected provider labels.

The audit lists provider body labels that no feed selector claims. A maintainer can record a
decision for one label on one source in ``config/remedy_dispositions.yml``. The remedy flow
reads that file twice:

* the evidence bundle and classifier skip labels whose latest decision is blocking, so an
  already-decided exclusion is not proposed again;
* validation rejects any proposal for a label with a blocking disposition, so a model answer
  cannot override the record.

The file is append-only history. The newest ``decided_at`` for one source and normalized label
wins, so a later ``assigned`` decision can supersede an older ``not_pursued`` decision while
both stay visible to reviewers.

``rules`` record a standing decision about a whole class of labels, such as a language a city's
feeds do not carry. A rule's ``pattern`` is a case-insensitive regular expression searched in
the label. It covers past and future recordings, and applies only to a label with no decision of
its own.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from citypods.bodies import body_key

DISPOSITIONS_PATH = Path("config") / "remedy_dispositions.yml"
BLOCKING_DISPOSITIONS = frozenset({"excluded", "not_pursued", "archive_only"})
ALLOWED_DISPOSITIONS = BLOCKING_DISPOSITIONS | frozenset({"watch", "assigned"})
REQUIRED_FIELDS = frozenset(
    {"source_key", "body", "disposition", "decided_at", "rationale", "approval_ref"}
)


def label_key(body: str) -> str:
    """Normalize a provider label and collapse a repeated phrase.

    Fort Worth Granicus labels often repeat the whole title twice. A rule or disposition
    recorded for one copy must match the other copy too.
    """
    words = body_key(body).split()
    if not words:
        return ""
    count = len(words)
    for size in range(1, count // 2 + 1):
        if count % size == 0 and words == words[:size] * (count // size):
            return " ".join(words[:size])
    return " ".join(words)


@dataclass(frozen=True)
class RecordedDisposition:
    source_key: str
    body: str
    disposition: str
    decided_at: date
    rationale: str
    approval_ref: str
    standing: bool = False

    def as_evidence(self) -> dict[str, str]:
        return {
            "disposition": self.disposition,
            "decided_at": self.decided_at.isoformat(),
            "rationale": self.rationale,
            "approval_ref": self.approval_ref,
        }


@dataclass(frozen=True)
class DispositionIndex:
    """History per ``(source_key, label_key)``, oldest decision first."""

    entries: dict[tuple[str, str], tuple[RecordedDisposition, ...]]
    rules: tuple[RecordedDisposition, ...] = ()

    def history(self, source_key: str, label: str) -> tuple[RecordedDisposition, ...]:
        key = label_key(label)
        if not key:
            return ()
        if (source_key, key) in self.entries:
            return self.entries[(source_key, key)]
        return tuple(
            rule
            for rule in self.rules
            if rule.source_key == source_key
            # The collapsed form too, so a doubled label matches like a single one.
            and any(re.search(rule.body, text, re.IGNORECASE) for text in (label, key))
        )

    def latest(self, source_key: str, label: str) -> RecordedDisposition | None:
        history = self.history(source_key, label)
        return history[-1] if history else None


def _parse_entry(item: Any, position: int) -> RecordedDisposition:
    if not isinstance(item, dict):
        raise ValueError(f"dispositions[{position}] must be a mapping")
    keys = set(item)
    if keys != REQUIRED_FIELDS:
        missing = sorted(REQUIRED_FIELDS - keys)
        extra = sorted(keys - REQUIRED_FIELDS)
        raise ValueError(
            f"dispositions[{position}] fields mismatch; missing={missing} extra={extra}"
        )
    values: dict[str, str] = {}
    for field in sorted(REQUIRED_FIELDS):
        value = item[field]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"dispositions[{position}].{field} must be a non-empty string")
        values[field] = value.strip()
    if values["disposition"] not in ALLOWED_DISPOSITIONS:
        raise ValueError(
            f"dispositions[{position}].disposition {values['disposition']!r} is not valid"
        )
    try:
        decided_at = date.fromisoformat(values["decided_at"])
    except ValueError as exc:
        raise ValueError(
            f"dispositions[{position}].decided_at must be YYYY-MM-DD, got {values['decided_at']!r}"
        ) from exc
    if not label_key(values["body"]):
        raise ValueError(f"dispositions[{position}].body normalizes to an empty label")
    return RecordedDisposition(
        source_key=values["source_key"],
        body=values["body"],
        disposition=values["disposition"],
        decided_at=decided_at,
        rationale=values["rationale"],
        approval_ref=values["approval_ref"],
    )


def _parse_rule(item: Any, position: int) -> RecordedDisposition:
    fields = (REQUIRED_FIELDS - {"body"}) | {"pattern"}
    if not isinstance(item, dict) or set(item) != fields:
        raise ValueError(f"rules[{position}] must have exactly {sorted(fields)}")
    if not all(isinstance(item[name], str) and item[name].strip() for name in fields):
        raise ValueError(f"rules[{position}] values must be non-empty strings")
    if item["disposition"] not in BLOCKING_DISPOSITIONS:
        raise ValueError(f"rules[{position}].disposition must be one that blocks")
    try:
        re.compile(item["pattern"])
        decided_at = date.fromisoformat(item["decided_at"])
    except (re.error, ValueError) as exc:
        raise ValueError(f"rules[{position}] has a bad pattern or date: {exc}") from exc
    return RecordedDisposition(
        source_key=item["source_key"],
        body=item["pattern"],
        disposition=item["disposition"],
        decided_at=decided_at,
        rationale=item["rationale"],
        approval_ref=item["approval_ref"],
        standing=True,
    )


def load_dispositions(repo_root: str | Path = ".") -> DispositionIndex:
    """Load the recorded disposition history. A missing file means no prior decisions."""
    path = Path(repo_root) / DISPOSITIONS_PATH
    if not path.exists():
        return DispositionIndex({})
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw) - {"rules"} != {"version", "dispositions"}:
        raise ValueError(f"{path} takes only 'version', 'dispositions' and optional 'rules' keys")
    if raw["version"] != 1:
        raise ValueError(f"{path} version must be 1, got {raw['version']!r}")
    items = raw["dispositions"]
    if not isinstance(items, list):
        raise ValueError(f"{path} dispositions must be a list")
    rules = raw.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError(f"{path} rules must be a list")
    grouped: dict[tuple[str, str], list[RecordedDisposition]] = {}
    seen: set[tuple[str, str, date]] = set()
    for position, item in enumerate(items):
        entry = _parse_entry(item, position)
        key = (entry.source_key, label_key(entry.body))
        identity = (key[0], key[1], entry.decided_at)
        if identity in seen:
            raise ValueError(
                f"{path} has two dispositions for {key!r} on {entry.decided_at.isoformat()}"
            )
        seen.add(identity)
        grouped.setdefault(key, []).append(entry)
    ordered = {
        key: tuple(sorted(entries, key=lambda entry: entry.decided_at))
        for key, entries in grouped.items()
    }
    return DispositionIndex(
        ordered,
        tuple(
            sorted(
                (_parse_rule(item, position) for position, item in enumerate(rules)),
                key=lambda rule: rule.decided_at,
            )
        ),
    )


def blocking_disposition(
    index: DispositionIndex | None, source_key: str, label: str
) -> RecordedDisposition | None:
    """Return the latest decision when it blocks a new proposal; otherwise None."""
    if index is None:
        return None
    latest = index.latest(source_key, label)
    if latest is None or latest.disposition not in BLOCKING_DISPOSITIONS:
        return None
    return latest


def split_blocked_findings(
    findings: list[dict[str, Any]],
    index: DispositionIndex | None,
    source_key: str,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], RecordedDisposition]]]:
    """Split findings into open ones and ones with a blocking recorded disposition."""
    open_findings: list[dict[str, Any]] = []
    blocked: list[tuple[dict[str, Any], RecordedDisposition]] = []
    for finding in findings:
        label = str(finding.get("unexpected_body", ""))
        decision = blocking_disposition(index, source_key, label)
        if decision is None:
            open_findings.append(finding)
        else:
            blocked.append((finding, decision))
    return open_findings, blocked
