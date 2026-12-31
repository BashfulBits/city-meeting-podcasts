"""Small update files over a source's ``episodes.json`` (review/80).

A source's records are one JSON object of up to hundreds of MB, and most saves change a few KB of
it. A save therefore writes only what it changed, as the next numbered *update* next to the base:

    state/sources/<source_key>/episodes.json          the base (plain JSON, as before)
    state/record-updates/<source_key>/<seq>.json.gz   changes made after it, applied in order

The current records are the base with every update after its ``updates_through`` applied. Writers
hold the source's record write lock (``statesync.record_write_lock``), so sequence numbers never
collide and each update is the difference from exactly the records before it. When enough updates
have built up, a writer stores a new base instead and says which updates it contains.

Updates are named ``.json.gz`` so that the bulk state sync, which handles ``.json`` and ``.jsonl``,
neither copies nor reaps them.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import tempfile
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

UPDATES_PREFIX = "state/record-updates"
THROUGH_FIELD = "updates_through"
UPDATE_SCHEMA = 1
# Local copies of the bases as downloaded. No ``.json`` suffix, so the state sync ignores them.
BASE_CACHE_DIR = ".record-base"

# Store a new base when readers would otherwise have this much to fetch and apply.
COMPACT_MAX_UPDATES = 64
COMPACT_MAX_BYTES = 24 * 1024 * 1024
# An update already in the base is kept this long for a reader that listed it before the new base.
SPENT_UPDATE_GRACE = timedelta(hours=2)
_READ_ATTEMPTS = 4
_KEY = re.compile(re.escape(UPDATES_PREFIX) + r"/([^/]+)/(\d{8})\.json\.gz")

_ABSENT = object()


class RecordsUnreadable(RuntimeError):
    """The stored records exist but could not be read as one consistent set."""


@dataclass(frozen=True)
class UpdateFile:
    seq: int
    key: str
    modified: datetime | None = None
    size: int = 0


@dataclass
class RemoteRecords:
    """One source's current stored records and the objects they came from."""

    records: dict
    exists: bool  # a base object is stored
    through: int = 0  # the last update the base already contains
    last_seq: int = 0  # the last update applied (or contained)
    pending: list[UpdateFile] = field(default_factory=list)  # updates after ``through``
    listed: list[UpdateFile] = field(default_factory=list)  # every stored update
    stamp: tuple | None = None  # the base object's (modified, size)

    @property
    def version(self) -> tuple:
        return (self.stamp, self.last_seq)


def base_key(src_key: str) -> str:
    return f"state/sources/{src_key}/episodes.json"


def update_key(src_key: str, seq: int) -> str:
    return f"{UPDATES_PREFIX}/{src_key}/{seq:08d}.json.gz"


# --- differences -------------------------------------------------------------------------------


def diff(before: dict, after: dict) -> dict:
    """What turns ``before`` into ``after``: ``set`` values, ``del`` keys, ``in`` nested dicts.

    Equal means ``==``, as everywhere else that decides whether a record changed."""
    out: dict = {}
    for key in after:
        new, old = after[key], before.get(key, _ABSENT)
        if new is old or new == old:
            continue
        if isinstance(new, dict) and isinstance(old, dict):
            nested = diff(old, new)
            if nested:
                out.setdefault("in", {})[key] = nested
        else:
            out.setdefault("set", {})[key] = new
    gone = sorted(key for key in before if key not in after)
    if gone:
        out["del"] = gone
    return out


def apply(target: dict, change: dict) -> None:
    """Apply one :func:`diff` to ``target`` in place. Applying it twice changes nothing more."""
    for key in change.get("del", ()):
        target.pop(key, None)
    target.update(change.get("set", {}))
    for key, nested in change.get("in", {}).items():
        held = target.get(key)
        # Replaced, not edited, so a caller's shallow copy of the record keeps what it had.
        target[key] = held = dict(held) if isinstance(held, dict) else {}
        apply(held, nested)


def encode_update(change: dict, *, lane: str | None) -> bytes:
    body = {
        "schema": UPDATE_SCHEMA,
        "lane": lane,
        "at": datetime.now(UTC).isoformat(),
        "episodes": change,
    }
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    return gzip.compress(raw, compresslevel=6, mtime=0)


def decode_update(data: bytes) -> dict:
    try:
        body = json.loads(gzip.decompress(data))
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        raise RecordsUnreadable(f"damaged record update: {exc}") from exc
    if (
        not isinstance(body, dict)
        or body.get("schema") != UPDATE_SCHEMA
        or not isinstance(body.get("episodes"), dict)
    ):
        raise RecordsUnreadable(f"unknown record update {body!r:.80}")
    return body["episodes"]


# --- listing and reading -----------------------------------------------------------------------


def _list(storage, prefix: str) -> Iterable[tuple[str, datetime | None, int]]:
    listing = getattr(storage, "iter_objects", None)
    rows = listing(prefix) if callable(listing) else storage.list_objects(prefix)
    for key, modified, *size in rows:
        yield key, modified, int(size[0] or 0) if size else 0


def list_updates(storage, src_key: str | None = None) -> dict[str, list[UpdateFile]]:
    """Stored updates per source, in order. One listing covers every source."""
    prefix = f"{UPDATES_PREFIX}/{src_key}/" if src_key else f"{UPDATES_PREFIX}/"
    found: dict[str, list[UpdateFile]] = {}
    for key, modified, size in _list(storage, prefix):
        match = _KEY.fullmatch(key)
        if match:
            found.setdefault(match[1], []).append(UpdateFile(int(match[2]), key, modified, size))
    for files in found.values():
        files.sort(key=lambda update: update.seq)
    return found


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class BaseCache:
    """Bases as last downloaded, so an unchanged one is not downloaded again."""

    def __init__(self, state_dir: Path):
        self.root = Path(state_dir) / BASE_CACHE_DIR

    def path(self, src_key: str) -> Path:
        return self.root / f"{src_key}.base"

    def get(self, src_key: str, stamp: tuple | None) -> Path | None:
        path = self.path(src_key)
        try:
            held = json.loads((self.root / f"{src_key}.stamp").read_text())
            if stamp is not None and held["stamp"] == _jsonable(stamp):
                # The digest guards against anything that wrote to the file since.
                return path if held["digest"] == _digest(path) else None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def put(self, src_key: str, stamp: tuple | None, source: Path) -> None:
        """Keep ``source`` (moved here) as the base with ``stamp``."""
        if stamp is None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        mark = self.root / f"{src_key}.stamp"
        mark.unlink(missing_ok=True)
        shutil.move(source, self.path(src_key))
        mark.write_text(
            json.dumps({"stamp": _jsonable(stamp), "digest": _digest(self.path(src_key))})
        )

    def adopt(self, src_key: str, stamp: list | None, source: Path) -> None:
        """Keep a second name for ``source``, just downloaded, without copying it. Record files
        are replaced rather than rewritten, and the digest catches anything that does not."""
        if not stamp or stamp[1] is None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        mark = self.root / f"{src_key}.stamp"
        mark.unlink(missing_ok=True)
        path = self.path(src_key)
        path.unlink(missing_ok=True)
        try:
            os.link(source, path)
        except OSError:
            return  # no hard links here: the base is downloaded again when it is needed
        mark.write_text(json.dumps({"stamp": _jsonable(tuple(stamp)), "digest": _digest(path)}))


def _jsonable(stamp: tuple) -> list:
    return [str(stamp[0]), stamp[1]]


def _base_stamp(storage, src_key: str) -> tuple | None:
    key = base_key(src_key)
    for found, modified, size in _list(storage, key):
        if found == key:
            return (str(modified), size)
    return None


def _read_updates(storage, updates: list[UpdateFile]) -> list[dict]:
    changes = []
    with tempfile.TemporaryDirectory() as td:
        for update in updates:
            dest = Path(td) / f"{update.seq}.gz"
            if not storage.get_file(update.key, dest):
                raise RecordsUnreadable(f"{update.key} was listed but is gone")
            changes.append(decode_update(dest.read_bytes()))
    return changes


def read_remote(storage, src_key: str, *, cache: BaseCache | None = None) -> RemoteRecords:
    """The source's current stored records. Raises when they exist but cannot be read.

    The updates are listed before the base is read. A base stored in between says which of them it
    contains, so the result is always one state the records really had.
    """
    problem = "unreadable"
    for _attempt in range(_READ_ATTEMPTS):
        listed = list_updates(storage, src_key).get(src_key, [])
        stamp = _base_stamp(storage, src_key)
        if stamp is None:
            if listed:
                raise RecordsUnreadable(f"{src_key} has updates but no base")
            return RemoteRecords({}, exists=False)
        path = cache.get(src_key, stamp) if cache is not None else None
        with tempfile.TemporaryDirectory() as td:
            fetched = path is None
            if fetched:
                path = Path(td) / "episodes.json"
                if not storage.get_file(base_key(src_key), path):
                    raise RecordsUnreadable(f"{src_key} base was listed but is unreadable")
            try:
                data = json.loads(path.read_text())
            except ValueError as exc:
                raise RecordsUnreadable(f"{src_key} base is not JSON: {exc}") from exc
            # Only a base that was not replaced while it was fetched belongs to ``stamp``.
            if fetched and cache is not None and _base_stamp(storage, src_key) == stamp:
                cache.put(src_key, stamp, path)
        records = data.get("episodes", {}) if isinstance(data, dict) else {}
        through = int(data.get(THROUGH_FIELD) or 0) if isinstance(data, dict) else 0
        pending = [update for update in listed if update.seq > through]
        if pending and [u.seq for u in pending] != list(
            range(through + 1, through + 1 + len(pending))
        ):
            problem = f"updates after {through} are not consecutive"
            continue
        try:
            changes = _read_updates(storage, pending)
        except RecordsUnreadable as exc:
            problem = str(exc)
            continue
        for change in changes:
            apply(records, change)
        last = pending[-1].seq if pending else max([through, *(u.seq for u in listed)])
        return RemoteRecords(records, True, through, last, pending, listed, stamp)
    raise RecordsUnreadable(f"{src_key}: {problem}")


# --- writing (the caller holds the source's record write lock) ----------------------------------


def should_compact(remote: RemoteRecords, update_bytes: int) -> bool:
    held = sum(update.size for update in remote.pending) + update_bytes
    return len(remote.pending) + 1 > COMPACT_MAX_UPDATES or held > COMPACT_MAX_BYTES


def put_update(storage, src_key: str, seq: int, data: bytes) -> None:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "update.json.gz"
        path.write_bytes(data)
        storage.put_file(update_key(src_key, seq), path, "application/gzip")


def base_bytes(records: dict, through: int) -> bytes:
    from citypods.records import SCHEMA_VERSION

    envelope: dict = {"schema_version": SCHEMA_VERSION, "episodes": records}
    if through:
        envelope[THROUGH_FIELD] = through
    return (json.dumps(envelope, separators=(",", ":"), sort_keys=True) + "\n").encode()


def put_base_bytes(storage, src_key: str, data: bytes) -> None:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "episodes.json"
        path.write_bytes(data)
        storage.put_file(base_key(src_key), path, "application/json")


def put_base(storage, src_key: str, records: dict, through: int) -> None:
    """Store ``records`` as the new base, which contains every update up to ``through``."""
    put_base_bytes(storage, src_key, base_bytes(records, through))


def stored_version(storage, src_key: str) -> tuple:
    """What :attr:`RemoteRecords.version` would be now, from listings alone."""
    files = list_updates(storage, src_key).get(src_key, [])
    return (_base_stamp(storage, src_key), files[-1].seq if files else 0)


def last_stored_seq(storage, src_key: str) -> int:
    """The highest sequence number in use, for a caller replacing the base under the lock."""
    files = list_updates(storage, src_key).get(src_key, [])
    return files[-1].seq if files else 0


def delete_spent_updates(storage, listed: list[UpdateFile], through: int, *, log) -> int:
    """Remove updates the base has contained for a while. A failure only leaves clutter."""
    if not hasattr(storage, "delete"):
        return 0
    cutoff = datetime.now(UTC) - SPENT_UPDATE_GRACE
    spent = [u for u in listed if u.seq <= through and u.modified and u.modified < cutoff]
    # The newest file is kept: it is what tells the next writer which number comes next.
    spent = [u for u in spent if u.seq != listed[-1].seq]
    removed = 0
    for update in spent:
        try:
            storage.delete(update.key)
            removed += 1
        except Exception as exc:  # noqa: BLE001 - an update in the base is ignored by readers
            log(f"state: WARNING could not delete spent update {update.key}: {exc}")
            break
    return removed


def replace_file(path: Path, data: bytes) -> None:
    """Write ``path`` so a reader sees the old or the new file, never part of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        staged.write_bytes(data)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
