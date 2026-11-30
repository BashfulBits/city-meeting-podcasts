"""Joint-meeting participant-membership ledger: schema, loader and validator (review/63).

Inert in this step: nothing in search, feeds or the pipeline imports this module. A ledger row
records which bodies officially took part in one stable episode UID, backed by allow-listed
evidence. It is kept separate from the official label (raw ``body``) and from canonical page
ownership, and it is never inferred from labels, agenda topics, rosters, selectors or bundled
proceedings. A UID without a row has no participant data.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = 1
LEDGER_DIR = Path(__file__).resolve().parent.parent / "config" / "joint-participants"
STATUSES = frozenset({"proven", "unproven"})
EVIDENCE_KINDS = frozenset({"agenda_header", "minutes_roll_call", "clerk_notice", "provider_title"})
DECIDERS = frozenset({"maintainer", "reviewed-pr"})
ROW_FIELDS = frozenset(
    "schema uid participants official_label decided_by seq supersedes recorded".split()
)
PARTICIPANT_FIELDS = frozenset("body_id label status evidence note".split())
EVIDENCE_FIELDS = frozenset("kind ref quote_hash captured".split())
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SOURCE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class LedgerError(ValueError):
    """A ledger file or row violates the review/63 contract."""


@dataclass(frozen=True)
class Evidence:
    kind: str
    ref: str
    quote_hash: str
    captured: str


@dataclass(frozen=True)
class Participant:
    body_id: str
    label: str
    status: str
    evidence: tuple[Evidence, ...]
    note: str | None = None


@dataclass(frozen=True)
class LedgerRow:
    uid: str
    participants: tuple[Participant, ...]
    official_label: str
    decided_by: str
    seq: int
    supersedes: int | None
    recorded: str


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LedgerError(f"{name}: expected nonempty string")
    return value


def _date(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise LedgerError(f"{name}: expected YYYY-MM-DD")
    return value


def _unknown(obj: Mapping[str, Any], allowed: frozenset[str], name: str) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        raise LedgerError(f"{name}: unexpected field(s) {extra}")


def _evidence(raw: Any, name: str) -> Evidence:
    if not isinstance(raw, Mapping):
        raise LedgerError(f"{name}: expected object")
    _unknown(raw, EVIDENCE_FIELDS, name)
    kind = _text(raw.get("kind"), f"{name}.kind")
    if kind not in EVIDENCE_KINDS:
        raise LedgerError(f"{name}.kind: {kind!r} not in {sorted(EVIDENCE_KINDS)}")
    quote_hash = raw.get("quote_hash")
    if not isinstance(quote_hash, str) or not _SHA256.fullmatch(quote_hash):
        raise LedgerError(f"{name}.quote_hash: expected lowercase SHA256")
    return Evidence(
        kind,
        _text(raw.get("ref"), f"{name}.ref"),
        quote_hash,
        _date(raw.get("captured"), f"{name}.captured"),
    )


def _participant(raw: Any, name: str, body_ids: Collection[str] | None) -> Participant:
    if not isinstance(raw, Mapping):
        raise LedgerError(f"{name}: expected object")
    _unknown(raw, PARTICIPANT_FIELDS, name)
    body_id = _text(raw.get("body_id"), f"{name}.body_id")
    if body_ids is not None and body_id not in body_ids:
        raise LedgerError(f"{name}.body_id: unknown body {body_id!r}")
    status = raw.get("status")
    if not isinstance(status, str) or status not in STATUSES:
        raise LedgerError(f"{name}.status: expected one of {sorted(STATUSES)}")
    evidence = raw.get("evidence", [])
    if not isinstance(evidence, list):
        raise LedgerError(f"{name}.evidence: expected list")
    items = tuple(_evidence(e, f"{name}.evidence[{i}]") for i, e in enumerate(evidence))
    if status == "proven" and not items:
        raise LedgerError(f"{name}: proven participant requires evidence")
    note = raw.get("note")
    if note is not None:
        note = _text(note, f"{name}.note")
    if status == "unproven" and not items and note is None:
        raise LedgerError(f"{name}: unproven participant requires evidence or a note")
    return Participant(body_id, _text(raw.get("label"), f"{name}.label"), status, items, note)


def parse_row(raw: Any, name: str = "row", *, body_ids: Collection[str] | None = None) -> LedgerRow:
    """Validate one decoded JSON object; ``body_ids`` (when given) is the city's body registry."""
    if not isinstance(raw, Mapping):
        raise LedgerError(f"{name}: expected object")
    _unknown(raw, ROW_FIELDS, name)
    schema = raw.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != SCHEMA:
        raise LedgerError(f"{name}.schema: expected {SCHEMA}")
    parts = raw.get("participants")
    if not isinstance(parts, list) or not parts:
        raise LedgerError(f"{name}.participants: expected nonempty list")
    participants = tuple(
        _participant(p, f"{name}.participants[{i}]", body_ids) for i, p in enumerate(parts)
    )
    ids = [p.body_id for p in participants]
    if len(set(ids)) != len(ids):
        raise LedgerError(f"{name}.participants: duplicate body_id")
    seq, sup = raw.get("seq"), raw.get("supersedes")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise LedgerError(f"{name}.seq: expected integer >= 1")
    if sup is not None and (isinstance(sup, bool) or not isinstance(sup, int)):
        raise LedgerError(f"{name}.supersedes: expected integer or null")
    decided_by = raw.get("decided_by")
    if not isinstance(decided_by, str) or decided_by not in DECIDERS:
        raise LedgerError(f"{name}.decided_by: expected one of {sorted(DECIDERS)}")
    return LedgerRow(
        _text(raw.get("uid"), f"{name}.uid"),
        participants,
        _text(raw.get("official_label"), f"{name}.official_label"),
        decided_by,
        seq,
        sup,
        _date(raw.get("recorded"), f"{name}.recorded"),
    )


def validate_rows(
    rows: list[LedgerRow],
    *,
    known_uids: Collection[str] | None = None,
) -> None:
    """Cross-row rules: unknown UID, seq gaps, and ``supersedes`` targets (per UID)."""
    by_uid: dict[str, list[LedgerRow]] = {}
    for row in rows:
        if known_uids is not None and row.uid not in known_uids:
            raise LedgerError(f"uid {row.uid!r}: unknown episode UID")
        by_uid.setdefault(row.uid, []).append(row)
    for uid, group in by_uid.items():
        for index, row in enumerate(group, start=1):
            if row.seq != index:
                raise LedgerError(f"uid {uid!r}: seq must be 1..N in file order (got {row.seq})")
            if index == 1 and row.supersedes is not None:
                raise LedgerError(f"uid {uid!r}: first row cannot supersede")
            if index > 1 and (row.supersedes is None or not 1 <= row.supersedes < row.seq):
                raise LedgerError(f"uid {uid!r} seq {row.seq}: supersedes must name an earlier seq")


def parse_ledger(
    text: str,
    *,
    body_ids: Collection[str] | None = None,
    known_uids: Collection[str] | None = None,
) -> list[LedgerRow]:
    """Parse and validate a whole ledger file's text (blank lines are ignored)."""
    rows: list[LedgerRow] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerError(f"line {number}: invalid JSON ({exc.msg})") from exc
        rows.append(parse_row(raw, f"line {number}", body_ids=body_ids))
    validate_rows(rows, known_uids=known_uids)
    return rows


def effective_rows(rows: list[LedgerRow]) -> dict[str, LedgerRow]:
    """Latest non-superseded row per UID (the one that wins)."""
    latest: dict[str, LedgerRow] = {}
    for row in rows:
        latest[row.uid] = row
    return latest


def proven_participants(rows: list[LedgerRow]) -> dict[str, tuple[Participant, ...]]:
    """Per-UID proven participants of the winning row, sorted by ``body_id``.

    ``unproven`` participants are never returned; a UID with no proven participant is absent.
    """
    out: dict[str, tuple[Participant, ...]] = {}
    for uid, row in effective_rows(rows).items():
        proven = tuple(sorted((p for p in row.participants if p.status == "proven"), key=_id))
        if proven:
            out[uid] = proven
    return out


def _id(participant: Participant) -> str:
    return participant.body_id


def load_source_ledger(
    source_key: str,
    ledger_dir: Path = LEDGER_DIR,
    *,
    body_ids: Collection[str] | None = None,
    known_uids: Collection[str] | None = None,
) -> list[LedgerRow]:
    """Load one source's ledger; a missing file is an empty ledger (no participant data)."""
    if not _SOURCE_KEY.fullmatch(source_key):
        raise LedgerError(f"source_key {source_key!r}: invalid")
    path = ledger_dir / f"{source_key}.jsonl"
    if not path.is_file():
        return []
    try:
        return parse_ledger(
            path.read_text(encoding="utf-8"), body_ids=body_ids, known_uids=known_uids
        )
    except LedgerError as exc:
        raise LedgerError(f"{path}: {exc}") from exc
