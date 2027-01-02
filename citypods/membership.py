"""Canonical city board membership: provider scraping, document evidence, and queries.

Providers opt in with the ``membership`` capability.  A city entity can configure one
legacy ``membership_provider`` / ``membership_source`` pair or an ordered
``membership_sources`` list.  Multiple sources are merged so a portal that lacks a body
(such as a Granicus boards portal without City Council) can be combined with a
Legistar API that has City Council.

All producers push observations through this module:

* :func:`sync_city_membership` fetches configured provider sources and records terms.
* :func:`ingest_document_roster` records names parsed from an agenda or minutes document.
* :func:`query_members` answers "who sat on this body on this date?" from the merged
  canonical ledger.  Consumers must use this API rather than reading the state file.

The ledger is stored at ``<state_dir>/membership/<city>.json`` and is append-only for
claims.  A claim is one source's statement about a person on a body: a provider term
(with optional start/end dates) or a dated document observation (present/absent).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import unicodedata
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from citypods.bodies import body_key, canonical_body
from citypods.models import City, MembershipRecord
from citypods.providers import get_provider
from citypods.providers.base import ProviderError

MEMBERSHIP_VERSION = 1
MEMBERSHIP_DIR = "membership"
DOCUMENT_MEMBERSHIP_LOOKBACK_DAYS = 90
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060]")
_NAME_PUNCT_RE = re.compile(r"(?:[^\w\s]|_)")
# The roll-call cross-check compares a body's listed members with who its recent minutes record as
# attending. Fewer meetings than the minimum prove nothing, and a name must attend twice (once in
# the two newest) so a guest, a mis-parsed line or a long-departed member is not taken for a member.
ROLL_CALL_WINDOW_MEETINGS = 8
ROLL_CALL_MIN_MEETINGS = 4
ROLL_CALL_MIN_ATTENDED = 2
ROLL_CALL_NEWEST_MEETINGS = 2
ROLL_CALL_MAX_AGE_DAYS = 180
# Outgoing members sit until their successors are sworn in, a meeting or so after the term ends.
DEPARTURE_GRACE_DAYS = 14
# How far back stored roll calls are copied into the ledger. Older ones cannot enter the window.
ROLL_CALL_BACKFILL_DAYS = 365
# Generational suffixes are not surnames: "Alice Adams Jr" and "Bob Baker Jr" must not share "jr".
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
_TERM_SOURCE_KINDS = frozenset({"provider", "ballotpedia"})
_SNAPSHOT_SOURCE_KINDS = frozenset({"provider_snapshot"})
ROSTER_SOURCE_KINDS = _TERM_SOURCE_KINDS | _SNAPSHOT_SOURCE_KINDS
_SOURCE_PRIORITY = {
    "provider": 0,
    "provider_snapshot": 0,
    "ballotpedia": 1,
    "minutes": 2,
    "agenda": 3,
}
_LOCKS: dict[Path, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_STATE_NAMES = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
}


def _clean_text(value: object) -> str:
    return re.sub(r"\s+", " ", _ZERO_WIDTH_RE.sub("", str(value or ""))).strip()


def _name_key(name: str) -> str:
    folded = unicodedata.normalize("NFC", _clean_text(name).casefold())
    cleaned = _NAME_PUNCT_RE.sub(" ", folded)
    return " ".join(cleaned.split())


def surname_key(name: str) -> str:
    """Surname a roster name is compared on, so name forms of one person match (#2782).

    Minutes print one member as "Robert N. Cluck", "R. Cluck" or "Mayor Cluck" from one meeting
    to the next, and lists and minutes disagree about accents.
    """
    folded = "".join(
        char for char in unicodedata.normalize("NFKD", name) if not unicodedata.combining(char)
    )
    words = [
        word
        for word in (re.sub(r"[^\w'-]", " ", token).strip(" '-") for token in folded.split())
        if len(word) > 1 and not word.isdigit() and word.casefold() not in _NAME_SUFFIXES
    ]
    return words[-1].casefold() if words else ""


@dataclass(frozen=True)
class RollCallComparison:
    """How a body's listed members differ from its recent roll calls."""

    meetings: int
    first: date
    last: date
    unlisted: tuple[str, ...]  # attend, but are not listed
    unnamed: tuple[str, ...]  # listed, but no roll call names them, present or absent


def compare_roll_calls(
    listed: Iterable[str],
    roll_calls: Iterable[tuple[date, Iterable[Mapping[str, Any]]]],
    *,
    on: date,
    departed: Mapping[str, date] | None = None,
    changed: date | None = None,
) -> RollCallComparison | None:
    """Compare ``listed`` names with the newest roll calls at or before ``on``.

    ``roll_calls`` holds ``(meeting date, parsed roster rows)``; rows from one date are one
    meeting. Returns ``None`` when there is no list or too few recent meetings to judge.
    ``departed`` (see :func:`departed_members`) names people a source says have since left: one is
    not missing from the list unless they attend after the handover. ``changed`` is when the
    list last took in a new term: minutes from before then may name people it has since replaced.
    """
    names = [name for name in listed if surname_key(name)]
    listed_keys = {surname_key(name) for name in names}
    by_date: dict[date, list[Mapping[str, Any]]] = {}
    for day, rows in roll_calls:
        if not 0 <= (on - day).days <= ROLL_CALL_MAX_AGE_DAYS:
            continue
        members = [
            row
            for row in rows
            if isinstance(row, Mapping) and _clean_text(row.get("section")).casefold() != "staff"
        ]
        # A roster naming nobody listed was parsed from the wrong text, or is another body's.
        # The audit derives that "disjoint" verdict and records do not keep it (#2782).
        if any(
            surname_key(_clean_text(row.get("name") or row.get("full_name"))) in listed_keys
            for row in members
        ):
            by_date.setdefault(day, []).extend(members)
    window = sorted(by_date, reverse=True)[:ROLL_CALL_WINDOW_MEETINGS]
    if not names or len(window) < ROLL_CALL_MIN_MEETINGS:
        return None
    named: set[str] = set()
    attended: dict[str, set[date]] = {}
    spelled: dict[str, str] = {}
    for day in window:
        for row in by_date[day]:
            name = _clean_text(row.get("name") or row.get("full_name"))
            key = surname_key(name)
            if not key:
                continue
            named.add(key)
            # A lone word is a presider cue or stray text, not enough to add a member on.
            if _clean_text(row.get("status")).casefold() == "present" and len(name.split()) > 1:
                attended.setdefault(key, set()).add(day)
                spelled.setdefault(key, name)  # newest spelling wins
    newest = set(window[:ROLL_CALL_NEWEST_MEETINGS])
    return RollCallComparison(
        meetings=len(window),
        first=window[-1],
        last=window[0],
        unlisted=tuple(
            sorted(
                spelled[key]
                for key, days in attended.items()
                if key not in listed_keys
                and len(days) >= ROLL_CALL_MIN_ATTENDED
                and days & newest
                and not (
                    changed is not None
                    and max(days) <= changed + timedelta(days=DEPARTURE_GRACE_DAYS)
                )
                and not (
                    departed
                    and key in departed
                    and max(days) <= departed[key] + timedelta(days=DEPARTURE_GRACE_DAYS)
                )
            )
        ),
        unnamed=tuple(sorted({name for name in names if surname_key(name) not in named})),
    )


def _claim_date(value: object) -> date | None:
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class MembershipClaim:
    """One source's statement about a person's membership or attendance on a body."""

    city: str
    body: str
    full_name: str
    title: str = ""
    start_date: date | None = None
    end_date: date | None = None
    observed_on: date | None = None
    person_id: str | None = None
    member_type: str = ""
    source_kind: str = "provider"
    source: str = ""
    source_url: str | None = None
    status: str = ""
    evidence: str = ""

    def key(self) -> tuple:
        return (
            _body_key(self.body),
            _name_key(self.full_name),
            self.start_date,
            self.end_date,
            self.observed_on,
            self.source_kind,
            self.source,
            self.status,
            self.source_url or "",
            _clean_text(self.title).casefold(),
            self.person_id or "",
            _clean_text(self.member_type).casefold(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "city": self.city,
            "body": self.body,
            "full_name": self.full_name,
            "title": self.title,
            "start_date": self.start_date.isoformat() if self.start_date else None,
            "end_date": self.end_date.isoformat() if self.end_date else None,
            "observed_on": self.observed_on.isoformat() if self.observed_on else None,
            "person_id": self.person_id,
            "member_type": self.member_type,
            "source_kind": self.source_kind,
            "source": self.source,
            "source_url": self.source_url,
            "status": self.status,
            "evidence": self.evidence,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MembershipClaim:
        return cls(
            city=str(data.get("city") or ""),
            body=str(data.get("body") or ""),
            full_name=str(data.get("full_name") or ""),
            title=str(data.get("title") or ""),
            start_date=_claim_date(data.get("start_date")),
            end_date=_claim_date(data.get("end_date")),
            observed_on=_claim_date(data.get("observed_on")),
            person_id=(str(data["person_id"]) if data.get("person_id") not in (None, "") else None),
            member_type=str(data.get("member_type") or ""),
            source_kind=str(data.get("source_kind") or "provider"),
            source=str(data.get("source") or ""),
            source_url=(str(data["source_url"]) if data.get("source_url") else None),
            status=str(data.get("status") or ""),
            evidence=str(data.get("evidence") or ""),
        )


@dataclass(frozen=True)
class CanonicalMember:
    """One merged person/body membership as returned by :func:`query_members`."""

    city: str
    body: str
    full_name: str
    title: str = ""
    start_date: date | None = None
    end_date: date | None = None
    observed_on: date | None = None
    person_id: str | None = None
    member_type: str = ""
    status: str = ""
    sources: tuple[str, ...] = ()
    source_urls: tuple[str, ...] = ()


def membership_source_reference(source: Mapping[str, Any]) -> str:
    """Short human-readable reference to a configured membership source target."""
    for key in (
        "page_url",
        "calendar_url",
        "membership_url",
        "board_members_url",
        "boards_url",
        "portal_url",
        "api_base",
    ):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    urls = source.get("membership_urls")
    if isinstance(urls, (list, tuple)):
        for value in urls:
            if isinstance(value, str) and value.strip():
                return value.strip()
    client = source.get("client")
    if isinstance(client, str) and client.strip():
        return f"client={client.strip()}"
    return "configured source"


@dataclass(frozen=True)
class MembershipSourceResult:
    """One configured membership source fetch outcome, including empty results."""

    provider: str
    reference: str
    rows: tuple[MembershipRecord, ...] = ()
    error: str = ""

    @property
    def count(self) -> int:
        return len(self.rows)


@dataclass
class MembershipStore:
    """Append-only canonical membership claims for one city."""

    city: str
    claims: list[MembershipClaim] = field(default_factory=list)
    _keys: set[tuple] = field(default_factory=set, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self._keys:
            self._keys = {claim.key() for claim in self.claims}

    def add(self, claims: Iterable[MembershipClaim]) -> int:
        added = 0
        for claim in claims:
            key = claim.key()
            if key in self._keys:
                continue
            self._keys.add(key)
            self.claims.append(claim)
            added += 1
        return added

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": MEMBERSHIP_VERSION,
            "city": self.city,
            "claims": [claim.to_dict() for claim in self.claims],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MembershipStore:
        if not isinstance(data, Mapping):
            raise ValueError("membership ledger must be a JSON object")
        raw_claims = data.get("claims")
        claims = [
            MembershipClaim.from_dict(row)
            for row in (raw_claims if isinstance(raw_claims, list) else [])
            if isinstance(row, Mapping)
        ]
        return cls(city=str(data.get("city") or ""), claims=claims)


def _body_key(body: str | None) -> str:
    return body_key(body)


def membership_path(state_dir: str | Path, city_slug: str) -> Path:
    """Return the canonical ledger path for one city entity."""
    safe = re.sub(r"[^a-z0-9-]+", "-", city_slug.strip().lower()).strip("-")
    if not safe:
        raise ValueError("membership city slug must be a non-empty string")
    return Path(state_dir) / MEMBERSHIP_DIR / f"{safe}.json"


def load_membership(
    state_dir: str | Path, city_slug: str, *, strict: bool = False
) -> MembershipStore:
    path = membership_path(state_dir, city_slug)
    if not path.exists():
        return MembershipStore(city=city_slug, claims=[])
    try:
        data = json.loads(path.read_text())
        store = MembershipStore.from_dict(data)
    except (OSError, ValueError, TypeError) as exc:
        if strict:
            raise ValueError(f"unreadable membership ledger {path}: {exc}") from exc
        return MembershipStore(city=city_slug, claims=[])
    if not store.city:
        store.city = city_slug
    return store


@contextmanager
def _ledger_lock(path: Path):
    """Serialize ledger mutations across threads and processes for one city file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCKS_GUARD:
        local = _LOCKS.setdefault(path, threading.RLock())
    with local:
        lock_path = path.with_name(path.name + ".lock")
        with lock_path.open("a+") as handle:
            try:
                import fcntl
            except ImportError:  # pragma: no cover - non-POSIX fallback
                fcntl = None
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass


def _write_membership_file(path: Path, store: MembershipStore) -> None:
    """Write one ledger atomically with a unique temp file (safe for concurrent sync)."""
    payload = json.dumps(store.to_dict(), sort_keys=True, indent=2) + "\n"
    descriptor, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _mark_membership_dirty(state_dir: str | Path, path: Path) -> None:
    try:
        from citypods.statesync import mark_state_dirty  # local import breaks a cycle

        mark_state_dirty(Path(state_dir), path.relative_to(Path(state_dir)))
    except (OSError, ValueError):
        pass


def save_membership(state_dir: str | Path, store: MembershipStore) -> Path:
    """Replace one city ledger; adding producers must use ``add_membership_claims`` instead."""
    path = membership_path(state_dir, store.city)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _ledger_lock(path):
        _write_membership_file(path, store)
    _mark_membership_dirty(state_dir, path)
    return path


def configured_membership_sources(city: City) -> list[tuple[str, dict]]:
    """Return only the membership sources explicitly configured on ``city``."""
    raw = getattr(city, "membership_sources", None) or []
    if raw:
        return [
            (str(item["provider"]), dict(item["source"]))
            for item in raw
            if isinstance(item, Mapping)
            and item.get("provider")
            and isinstance(item.get("source"), dict)
        ]
    if city.membership_provider and city.membership_source:
        return [(city.membership_provider, dict(city.membership_source))]
    return []


def ballotpedia_city_page_url(city: City) -> str | None:
    """Best-effort Ballotpedia city page from a city's author and state."""
    author = _clean_text(city.podcast_author or "")
    name = ""
    state_code = ""
    if "," in author:
        raw_name, raw_state = author.rsplit(",", 1)
        name = _clean_text(raw_name)
        state_code = _clean_text(raw_state).upper()
        for prefix in ("City of ", "Town of ", "Village of "):
            if name.casefold().startswith(prefix.casefold()):
                name = name[len(prefix) :].strip()
    if not name:
        slug = city.city_entity or city.slug
        pieces = slug.rsplit("-", 1)
        if len(pieces) == 2 and len(pieces[1]) == 2 and city.state:
            name = " ".join(word.capitalize() for word in pieces[0].split("-"))
            state_code = city.state.upper()
    state_name = _STATE_NAMES.get(state_code) or _clean_text(city.state or "")
    if not name or not state_name or name.casefold().endswith(" county"):
        return None
    page = f"{name.replace(' ', '_')},_{state_name.replace(' ', '_')}"
    return f"https://ballotpedia.org/{quote(page, safe=',_-')}"


def _city_membership_sources(city: City) -> list[tuple[str, dict]]:
    """Configured sources, or Ballotpedia as a last-resort city council check."""
    sources = configured_membership_sources(city)
    if sources:
        return sources
    url = ballotpedia_city_page_url(city)
    if url:
        return [("ballotpedia", {"page_url": url})]
    return []


def _record_sources(record: MembershipRecord) -> tuple[str, ...]:
    names = [record.provider, *record.sources]
    return tuple(dict.fromkeys(name for name in names if name))


def _record_richness(record: MembershipRecord) -> tuple[int, int]:
    return (
        int(record.start_date is not None)
        + int(record.end_date is not None)
        + int(bool(record.title))
        + int(bool(record.person_id)),
        len(record.member_type),
    )


def _terms_overlap(left: MembershipRecord, right: MembershipRecord) -> bool:
    if left.start_date and right.end_date and left.start_date > right.end_date:
        return False
    if right.start_date and left.end_date and right.start_date > left.end_date:
        return False
    left_title = _clean_text(left.title).casefold()
    right_title = _clean_text(right.title).casefold()
    return not left_title or not right_title or left_title == right_title


def _merge_record_pair(left: MembershipRecord, right: MembershipRecord) -> MembershipRecord:
    base, other = (
        (left, right) if _record_richness(left) >= _record_richness(right) else (right, left)
    )
    sources = tuple(dict.fromkeys((*_record_sources(left), *_record_sources(right))))
    starts = [value for value in (left.start_date, right.start_date) if value is not None]
    if left.end_date is None or right.end_date is None:
        end_date = None  # an open-ended overlapping term covers every later date
    else:
        end_date = max(left.end_date, right.end_date)
    return replace(
        base,
        title=base.title or other.title,
        start_date=min(starts) if starts else None,
        end_date=end_date,
        person_id=base.person_id or other.person_id,
        member_type=base.member_type or other.member_type,
        source_url=base.source_url or other.source_url,
        sources=sources,
    )


def merge_membership_records(records: Iterable[MembershipRecord]) -> list[MembershipRecord]:
    """Merge overlapping terms for the same person/body from multiple providers.

    Exact duplicates collapse.  Terms with disjoint dates stay separate so a person's
    historical terms remain queryable.  Provider order does not decide authority: the
    record with more complete fields supplies the display values, and every contributing
    provider is retained in ``sources``.
    """
    merged: list[MembershipRecord] = []
    seen_exact: set[tuple] = set()
    for raw in records:
        if not raw.body or not raw.full_name:
            continue
        marker = (
            _body_key(raw.body),
            _name_key(raw.full_name),
            raw.title.strip().casefold(),
            raw.start_date,
            raw.end_date,
            raw.person_id,
            _record_sources(raw),
        )
        if marker in seen_exact:
            continue
        seen_exact.add(marker)
        natural = (_body_key(raw.body), _name_key(raw.full_name))
        target_index = None
        for index, existing in enumerate(merged):
            if (_body_key(existing.body), _name_key(existing.full_name)) != natural:
                continue
            if _terms_overlap(existing, raw):
                target_index = index
                break
        if target_index is None:
            merged.append(raw)
        else:
            merged[target_index] = _merge_record_pair(merged[target_index], raw)
    return sorted(merged, key=lambda row: (_body_key(row.body), _name_key(row.full_name)))


def fetch_membership_source_outcomes(
    sources: Iterable[tuple[str, dict]],
) -> list[MembershipSourceResult]:
    """Fetch each source separately so zero-row sources stay observable."""
    outcomes: list[MembershipSourceResult] = []
    for provider_name, source in sources:
        reference = membership_source_reference(source)
        try:
            provider = get_provider(provider_name)
            if "membership" not in getattr(provider, "capabilities", frozenset()):
                raise ProviderError("provider has no membership capability")
            fetch = getattr(provider, "fetch_membership", None)
            if not callable(fetch):
                raise ProviderError("provider has no fetch_membership")
            fetched = fetch(source) or []
        except Exception as exc:  # noqa: BLE001 - keep best-effort sync and surface failures
            outcomes.append(
                MembershipSourceResult(
                    provider_name,
                    reference,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        rows = tuple(
            replace(
                row,
                provider=row.provider or provider_name,
                sources=_record_sources(row) or (provider_name,),
            )
            for row in fetched
            if row.body and row.full_name
        )
        outcomes.append(MembershipSourceResult(provider_name, reference, rows=rows))
    return outcomes


def fetch_configured_membership_source_outcomes(city: City) -> list[MembershipSourceResult]:
    """Fetch each explicitly configured membership source and report zero-row sources too."""
    return fetch_membership_source_outcomes(configured_membership_sources(city))


def fetch_city_membership(city: City) -> list[MembershipRecord]:
    """Fetch and merge normalized board/commission members for one configured city.

    Each configured source is best effort: a source that fails or has no membership
    capability is skipped and the other sources still contribute.  Returns an empty list
    when the city has no membership source.
    """
    outcomes = fetch_membership_source_outcomes(_city_membership_sources(city))
    return merge_membership_records(row for outcome in outcomes for row in outcome.rows)


def _claim_from_record(
    city_slug: str, record: MembershipRecord, provider_name: str
) -> MembershipClaim:
    snapshot = bool(record.snapshot)
    observed_on = record.observed_on
    if snapshot and observed_on is None:
        observed_on = date.today()
    return MembershipClaim(
        city=city_slug,
        body=_clean_text(record.body),
        full_name=_clean_text(record.full_name),
        title=_clean_text(record.title),
        start_date=record.start_date,
        end_date=record.end_date,
        observed_on=observed_on,
        person_id=record.person_id,
        member_type=_clean_text(record.member_type),
        source_kind="provider_snapshot" if snapshot else "provider",
        source=provider_name,
        source_url=record.source_url,
    )


def _append_membership_claims(
    state_dir: str | Path, city_slug: str, claims: Iterable[MembershipClaim]
) -> tuple[int, MembershipStore]:
    path = membership_path(state_dir, city_slug)
    with _ledger_lock(path):
        store = load_membership(state_dir, city_slug, strict=True)
        added = store.add(claims)
        if added:
            _write_membership_file(path, store)
            _mark_membership_dirty(state_dir, path)
    return added, store


def add_membership_claims(
    state_dir: str | Path, city_slug: str, claims: Iterable[MembershipClaim]
) -> int:
    """Append claims through the module API and return how many were new."""
    added, _store = _append_membership_claims(state_dir, city_slug, claims)
    return added


def merge_membership_claims(
    state_dir: str | Path, city_slug: str, claims: Iterable[MembershipClaim]
) -> MembershipStore:
    """Add claims under the ledger lock and return the resulting merged store."""
    _added, store = _append_membership_claims(state_dir, city_slug, claims)
    return store


def ingest_provider_membership(
    state_dir: str | Path,
    city_slug: str,
    records: Iterable[MembershipRecord],
    *,
    provider: str,
) -> int:
    """Record provider roster records as canonical membership claims."""
    claims = [
        _claim_from_record(city_slug, row, row.provider or provider)
        for row in records
        if row.body and row.full_name
    ]
    return add_membership_claims(state_dir, city_slug, claims)


def ingest_document_roster(
    state_dir: str | Path,
    city_slug: str,
    body: str | None,
    observed_on: date,
    rows: Iterable[Mapping[str, Any] | str],
    *,
    source_kind: str,
    source_url: str | None = None,
) -> int:
    """Record names parsed from one agenda or minutes document."""
    claims = _document_claims(
        city_slug, body, observed_on, rows, source_kind=source_kind, source_url=source_url
    )
    return add_membership_claims(state_dir, city_slug, claims)


def backfill_roll_calls(
    state_dir: str | Path,
    city_slug: str,
    records: Mapping[str, Mapping[str, Any]],
    *,
    today: date | None = None,
) -> int:
    """Copy the roll calls already stored on episode records into the city ledger.

    The minutes stage records a roll call when it parses one, so meetings parsed before the ledger
    existed are only on their records. Replaying is safe: the ledger skips a claim it holds.
    """
    cutoff = (today or date.today()) - timedelta(days=ROLL_CALL_BACKFILL_DAYS)
    claims: list[MembershipClaim] = []
    for record in records.values():
        roster = record.get("minutes_roster")
        if not isinstance(roster, Mapping) or not roster.get("members"):
            continue
        if str(roster.get("status") or "").startswith("disjoint"):
            continue
        published = _claim_date(str(record.get("published") or "")[:10])
        if published is None or published < cutoff:
            continue
        minutes = record.get("minutes_text")
        claims.extend(
            _document_claims(
                city_slug,
                record.get("body"),
                published,
                roster["members"],
                source_kind="minutes",
                source_url=minutes.get("url") if isinstance(minutes, Mapping) else None,
            )
        )
    return add_membership_claims(state_dir, city_slug, claims) if claims else 0


def _document_claims(
    city_slug: str,
    body: str | None,
    observed_on: date,
    rows: Iterable[Mapping[str, Any] | str],
    *,
    source_kind: str,
    source_url: str | None,
) -> list[MembershipClaim]:
    # "City Council on 2026-08-05 8:30 AM" is the City Council, not a body of its own.
    body_name = canonical_body(_clean_text(body))
    if not body_name:
        return []
    claims: list[MembershipClaim] = []
    for raw in rows:
        if isinstance(raw, str):
            name = _clean_text(raw)
            row: Mapping[str, Any] = {}
        elif isinstance(raw, Mapping):
            row = raw
            name = _clean_text(row.get("name") or row.get("full_name") or "")
        else:
            continue
        if not name:
            continue
        section = _clean_text(row.get("section")).casefold()
        if section == "staff":
            continue
        claims.append(
            MembershipClaim(
                city=city_slug,
                body=body_name,
                full_name=name,
                observed_on=observed_on,
                source_kind=source_kind,
                source=source_kind,
                source_url=source_url,
                status=_clean_text(row.get("status")),
                evidence=_clean_text(row.get("evidence"))[:500],
            )
        )
    return claims


def ingest_document_text(
    state_dir: str | Path,
    city_slug: str,
    body: str | None,
    observed_on: date,
    text: str,
    *,
    source_kind: str,
    source_url: str | None = None,
) -> int:
    """Parse conservative member/attendance rows from a document and record them."""
    if not text or not body:
        return 0
    from citypods.agenda_text import parse_roster  # local import avoids a module cycle

    return ingest_document_roster(
        state_dir,
        city_slug,
        body,
        observed_on,
        parse_roster(text),
        source_kind=source_kind,
        source_url=source_url,
    )


def sync_city_membership(city: City, state_dir: str | Path) -> int:
    """Fetch every configured source for ``city`` and extend its canonical ledger."""
    sources = _city_membership_sources(city)
    if not sources:
        return 0
    city_slug = city.city_entity or city.slug
    records = fetch_city_membership(city)
    if not records:
        return 0
    claims: list[MembershipClaim] = []
    for row in records:
        providers = row.sources
        if not providers and row.provider:
            providers = (row.provider,)
        if not providers:
            providers = tuple(provider for provider, _ in sources)
        for provider_name in providers:
            claims.append(_claim_from_record(city_slug, row, provider_name))
    return add_membership_claims(state_dir, city_slug, claims)


def _term_covers(claim: MembershipClaim, on: date) -> bool:
    if claim.start_date is not None and on < claim.start_date:
        return False
    if claim.end_date is not None and on > claim.end_date:
        return False
    return True


def _is_document_claim(claim: MembershipClaim) -> bool:
    return claim.source_kind not in _TERM_SOURCE_KINDS | _SNAPSHOT_SOURCE_KINDS


def _latest_term_claims(claims: list[MembershipClaim]) -> list[MembershipClaim]:
    """Resolve superseded observations of one source term before date coverage.

    The ledger keeps every observation for audit, but an open-ended term followed by a closed
    observation of the same source term must not stay active past its end date.
    """
    latest: dict[tuple, MembershipClaim] = {}
    others: list[MembershipClaim] = []
    for claim in claims:
        if claim.source_kind not in _TERM_SOURCE_KINDS:
            others.append(claim)
            continue
        key = (
            _body_key(claim.body),
            _name_key(claim.full_name),
            claim.start_date,
            _clean_text(claim.title).casefold(),
            claim.source_kind,
            claim.source,
        )
        previous = latest.pop(key, None)
        if previous is not None and (
            not claim.person_id or not claim.member_type or not claim.source_url
        ):
            claim = replace(
                claim,
                person_id=claim.person_id or previous.person_id,
                member_type=claim.member_type or previous.member_type,
                source_url=claim.source_url or previous.source_url,
            )
        latest[key] = claim
    return [*latest.values(), *others]


def _claim_priority(claim: MembershipClaim) -> int:
    return _SOURCE_PRIORITY.get(claim.source_kind, 5)


def _merge_canonical(
    city_slug: str,
    body_name: str,
    claims: list[MembershipClaim],
) -> list[CanonicalMember]:
    grouped: dict[str, list[MembershipClaim]] = {}
    for claim in claims:
        key = _name_key(claim.full_name)
        if not key:
            continue
        grouped.setdefault(key, []).append(claim)
    members: list[CanonicalMember] = []
    for _key, rows in grouped.items():
        ordered = sorted(
            rows,
            key=lambda c: (
                _claim_priority(c),
                -(int(bool(c.start_date)) + int(bool(c.end_date))),
                -len(c.title),
                c.full_name.casefold(),
            ),
        )
        primary = ordered[0]
        names = list(dict.fromkeys(row.full_name for row in ordered if row.full_name))
        name = (
            min(
                ordered,
                key=lambda c: (_claim_priority(c), -len(c.full_name), c.full_name.casefold()),
            ).full_name
            or names[0]
        )
        titles = [row.title for row in ordered if row.title]
        term_rows = [row for row in ordered if row.source_kind in _TERM_SOURCE_KINDS]
        start = next((row.start_date for row in term_rows if row.start_date), None)
        end = next((row.end_date for row in term_rows if row.end_date is not None), None)
        if start is None:
            start = next((row.start_date for row in ordered if row.start_date), None)
        observed = max(
            (row.observed_on for row in ordered if row.observed_on is not None),
            default=None,
        )
        sources = tuple(
            dict.fromkeys(
                row.source or row.source_kind for row in ordered if (row.source or row.source_kind)
            )
        )
        urls = tuple(dict.fromkeys(row.source_url for row in ordered if row.source_url))
        statuses = [row.status for row in ordered if row.status]
        member_type = next((row.member_type for row in ordered if row.member_type), "")
        person_id = next(
            (
                row.person_id
                for row in ordered
                if row.source_kind in _TERM_SOURCE_KINDS and row.person_id
            ),
            primary.person_id,
        )
        members.append(
            CanonicalMember(
                city=city_slug,
                body=body_name,
                full_name=name,
                title=titles[0] if titles else "",
                start_date=start,
                end_date=end,
                observed_on=observed,
                person_id=person_id,
                member_type=member_type,
                status=statuses[0] if statuses else "",
                sources=sources,
                source_urls=urls,
            )
        )
    return sorted(members, key=lambda member: _name_key(member.full_name))


def departed_members(claims: Iterable[MembershipClaim], *, on: date) -> dict[str, date]:
    """Surname key -> the last day a source still listed someone it has since dropped.

    Takes one body's claims. A term source says so with a past end date; a page or snapshot
    source by leaving out of its newest snapshot a name an earlier one held.
    """
    departed: dict[str, date] = {}
    snapshots: dict[str, dict[str, date]] = {}

    def left(key: str, day: date) -> None:
        if key and (key not in departed or day > departed[key]):
            departed[key] = day

    for claim in claims:
        if claim.source_kind in _TERM_SOURCE_KINDS:
            if claim.end_date is not None and claim.end_date < on:
                left(surname_key(claim.full_name), claim.end_date)
        elif claim.source_kind in _SNAPSHOT_SOURCE_KINDS:
            if claim.observed_on is None or claim.observed_on > on:
                continue
            seen = snapshots.setdefault(claim.source or claim.source_kind, {})
            key = surname_key(claim.full_name)
            if key and (key not in seen or claim.observed_on > seen[key]):
                seen[key] = claim.observed_on
    for seen in snapshots.values():
        latest = max(seen.values(), default=None)
        for key, day in seen.items():
            if latest is not None and day < latest:
                left(key, day)
    return departed


def newest_term_start(starts: Iterable[date | None], *, on: date) -> date | None:
    """The latest term start at or before ``on``, or ``None`` when no member has one."""
    return max((start for start in starts if start is not None and start <= on), default=None)


def query_members(
    state_dir: str | Path,
    city_slug: str,
    *,
    body: str | None = None,
    on: date | None = None,
) -> list[CanonicalMember]:
    """Return the canonical member list for one city/body as of ``on`` (today by default).

    Term claims (provider or Ballotpedia) cover the date range they declare; a missing
    date means the source does not constrain that side.  A roster snapshot claim covers
    the latest snapshot at or before ``on`` for its source, so replaced members drop out
    and new members do not appear before their first snapshot.  A document observation
    covers exactly its meeting date.  For a body with no active term claims, snapshot, or
    document on that date, the latest parsed document roster within
    :data:`DOCUMENT_MEMBERSHIP_LOOKBACK_DAYS` stands in as the body roster.  Names are
    deduplicated by normalized spelling across all sources.

    A provider list can lag an election or appointment, so members whom the body's recent minutes
    record as attending are added to it (see :func:`compare_roll_calls`). Roll calls never remove
    a listed member: one sworn in since the last minutes is in none of them.
    """
    day = on or date.today()
    store = load_membership(state_dir, city_slug)
    wanted_body = _body_key(body) if body else None
    by_body: dict[str, list[MembershipClaim]] = {}
    body_names: dict[str, str] = {}
    for claim in store.claims:
        if wanted_body is not None and _body_key(claim.body) != wanted_body:
            continue
        key = _body_key(claim.body)
        if not key:
            continue
        by_body.setdefault(key, []).append(claim)
        body_names.setdefault(key, claim.body)

    results: list[CanonicalMember] = []
    for key, body_claims in by_body.items():
        claims = _latest_term_claims(body_claims)
        term_claims = [
            claim
            for claim in claims
            if claim.source_kind in _TERM_SOURCE_KINDS and _term_covers(claim, day)
        ]
        document_claims = [
            claim for claim in claims if _is_document_claim(claim) and claim.observed_on == day
        ]
        snapshot_claims = [
            claim
            for claim in claims
            if claim.source_kind in _SNAPSHOT_SOURCE_KINDS
            and claim.observed_on is not None
            and claim.observed_on <= day
        ]
        latest_snapshot: dict[str, date] = {}
        for claim in snapshot_claims:
            observed = claim.observed_on
            if observed is None:
                continue
            source_key = claim.source or claim.source_kind
            current = latest_snapshot.get(source_key)
            if current is None or observed > current:
                latest_snapshot[source_key] = observed
        snapshot_selected = [
            claim
            for claim in snapshot_claims
            if claim.observed_on == latest_snapshot.get(claim.source or claim.source_kind)
        ]
        selected = [*term_claims, *document_claims, *snapshot_selected]
        # The city's own page is current where Ballotpedia can lag or spell a name another way,
        # so once it has been read it replaces Ballotpedia for this body.
        if any(claim.source == "citycouncil" for claim in snapshot_selected):
            selected = [claim for claim in selected if claim.source != "ballotpedia"]
        if not term_claims and not document_claims and not snapshot_selected:
            dated = [
                claim
                for claim in claims
                if _is_document_claim(claim)
                and claim.observed_on is not None
                and claim.observed_on <= day
            ]
            if dated:
                latest = max(claim.observed_on for claim in dated if claim.observed_on is not None)
                if (day - latest).days <= DOCUMENT_MEMBERSHIP_LOOKBACK_DAYS:
                    selected = [claim for claim in dated if claim.observed_on == latest]
        if not selected:
            continue
        if any(not _is_document_claim(claim) for claim in selected):
            selected = selected + _roll_call_additions(selected, claims, day)
        results.extend(_merge_canonical(city_slug, body_names[key], selected))
    return sorted(results, key=lambda member: (_body_key(member.body), _name_key(member.full_name)))


def _roll_call_additions(
    selected: list[MembershipClaim], claims: list[MembershipClaim], day: date
) -> list[MembershipClaim]:
    """The newest minutes claim for each member the listed roster is missing."""
    minutes = sorted(
        (claim for claim in claims if claim.source_kind == "minutes" and claim.observed_on),
        key=lambda claim: claim.observed_on,
        reverse=True,
    )
    meetings: dict[date, list[dict[str, str]]] = {}
    for claim in minutes:
        meetings.setdefault(claim.observed_on, []).append(
            {"name": claim.full_name, "status": claim.status}
        )
    comparison = compare_roll_calls(
        [claim.full_name for claim in selected],
        meetings.items(),
        on=day,
        departed=departed_members(claims, on=day),
        changed=newest_term_start((claim.start_date for claim in selected), on=day),
    )
    if comparison is None:
        return []
    newest: dict[str, MembershipClaim] = {}
    for claim in minutes:
        if claim.full_name in comparison.unlisted and claim.observed_on <= day:
            newest.setdefault(claim.full_name, claim)
    return list(newest.values())


def membership_rows(
    state_dir: str | Path,
    city_slug: str,
    *,
    body: str | None = None,
    on: date | None = None,
) -> list[dict[str, str]]:
    """Roster-shaped rows (``{"name": ...}``) for callers that need names only."""
    return [
        {"name": member.full_name, "source": member.sources[0] if member.sources else ""}
        for member in query_members(state_dir, city_slug, body=body, on=on)
    ]


def claim_fingerprint(claim: MembershipClaim) -> str:
    """Stable short identity for audit/logging."""
    return hashlib.sha256(
        json.dumps(claim.to_dict(), sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
