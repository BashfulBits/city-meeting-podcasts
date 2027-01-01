"""Durable build state: make the object bucket the source of truth, not ``actions/cache``.

The record store (``state/sources/<src>/episodes.json``) and the change-detection cache hold
**derived, expensive-to-recompute** data — hosted-audio provenance today, and transcripts /
summaries soon. Previously these lived only in ``.citypods-state`` restored via
``actions/cache``, which GitHub silently evicts after ~7 days of no hits or when the 10 GB
repo-cache limit is reached. On eviction that derived state is simply gone: re-encoding and
(future) re-transcribing cost real money.

This module mirrors ``state_dir`` to/from a ``state/`` prefix in the **same bucket** that hosts
the audio. The bucket is durable and already configured, so:

  * ``pull_state`` (build start) overwrites the local copy from the bucket — the bucket is
    canonical, so a cache miss/eviction self-heals on the next run.
  * ``push_state`` (build end) uploads every state file back.

``actions/cache`` then becomes a pure latency optimization (skip the download), never a
correctness dependency. Backends without ``get_file``/``list_objects`` (none today) or the
local dev backend simply no-op, keeping their on-disk ``.citypods-state``.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import random
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from posixpath import normpath

from citypods import record_updates
from citypods.speaker_store import LEGACY_EVALUATION, LEGACY_REGISTRY, LEGACY_TURN_EVIDENCE

STATE_PREFIX = "state"
MANIFEST_REL_PATH = "catalog/manifest.json"
MANIFEST_KEY = f"{STATE_PREFIX}/{MANIFEST_REL_PATH}"
MANIFEST_VERSION = 1
# What each restored file's bucket object looked like when it was downloaded. Not a ``.json``
# name, so the state sync never treats it as state.
REMOTE_STAMPS_NAME = ".remote-stamps"
# State written straight to its object, without a manifest update (the ``push_*_merged`` helpers
# and the maintenance scripts). Cached copies of these are checked against the bucket listing;
# listing all of ``state/`` would mean paging through 100k+ unrelated objects.
_UNINDEXED_PREFIXES = (
    "archive/",
    "asr_runtime_log.json",
    "source_refresh.json",
    "sources/",
    "transcript_quality_calibration_trend.json",
    "transcript_quality_log.json",
    "transcript_quality_rollups.json",
)
DIRTY_JOURNAL_NAME = ".dirty.json"
TOMBSTONE_JOURNAL_NAME = ".tombstones.json"

# The durable snapshot is a large fan-out of small JSON files (one ``episodes.json`` per source,
# per-source calendar/run-event sidecars, etc. — thousands of objects on a mature deploy: 3,554 as
# of the `tag` lane's last observed run). Each ``get_file``/``put_file`` is a separate, latency-
# bound round trip to the bucket, so transferring them one at a time is dominated by round-trip
# latency, not bandwidth. A serial *restore* of ~3.5k objects took ~11 minutes at build start —
# nearly half the `tag` lane's 25-minute job budget, and it runs *before* the wall-clock ``stop()``
# window even opens, so a slow restore pushed that lane's graceful-yield deadline past GitHub's
# hard job timeout and the run was cancelled outright with no candidates produced. A bounded worker
# pool overlaps the latency of independent transfers (each reads/writes its own distinct
# ``state_dir/rel`` path, so there is no shared mutable state to guard) and collapses that restore
# to well under a minute. The symmetric *push* at the end of a run paid the identical serial cost
# uncaught for longer: it wasn't logged at all until a later fix added per-file visibility, at
# which point a real run was caught pushing only 1,503 of 3,554 files (42%) in the ~9 minutes of
# tail budget it had left before GitHub's hard timeout killed it mid-upload. Same fix, same pool,
# both directions.
_STATE_SYNC_MAX_WORKERS = 16
# `push_records_merged` parses both remote and local `episodes.json` catalogs and deep-copies a
# merged dict per in-flight worker, so bounding its pool prevents 16x concurrent dict expansion on
# 15 GiB runners while disk-streaming `pull_state`/`push_state` keep `_STATE_SYNC_MAX_WORKERS`.
_MERGE_PUSH_MAX_WORKERS = 4
_MANIFEST_CAS_ATTEMPTS = 3
_JOURNAL_LOCK = threading.Lock()


# Whether a record save stores a small update file (review/80) or a whole new base. Off, a save
# still reads existing updates and folds them into the base, so this can be switched back at any
# time. Code from before PR #3856 must not run while it is on: it would miss updates and erase them.
RECORD_UPDATES_ENABLED = True


def record_updates_enabled() -> bool:
    raw = os.environ.get("CITYPODS_RECORD_UPDATES")
    if raw is None:
        return RECORD_UPDATES_ENABLED
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# A source's records. Missing locally, they read as "this source has none".
_RECORD_FILE = re.compile(r"sources/[^/]+/(?:episodes|calendar)\.json")
_EPISODES_FILE = re.compile(r"sources/([^/]+)/episodes\.json")
# ``{source_key: seq}``: the last stored update each local ``episodes.json`` contains.
RECORD_SEQS_NAME = ".record-seqs"


def _read_record_seqs(state_dir: Path) -> dict[str, int]:
    try:
        data = json.loads((Path(state_dir) / RECORD_SEQS_NAME).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _note_record_seqs(state_dir: Path, seqs: dict[str, int]) -> None:
    with _JOURNAL_LOCK:
        held = _read_record_seqs(state_dir)
        if any(held.get(sk, 0) != seq for sk, seq in seqs.items()):
            held.update(seqs)
            record_updates.replace_file(
                Path(state_dir) / RECORD_SEQS_NAME, json.dumps(held, sort_keys=True).encode()
            )


class TransientStateSyncError(RuntimeError):
    """A transient state read failure that should requeue its owning work item."""


# JSON-typed; everything we persist is text. Kept conservative so a stray binary never syncs.
_SUFFIXES = {".json", ".jsonl"}


def _is_cas_managed(storage, key: str) -> bool:
    """True if ``key`` is a coordination object this ``storage`` manages by compare-and-swap.

    Such keys are read/written by CAS (review/17 §5), so the bulk state sync must skip them on both
    legs: ``pull_state`` would shadow the CAS object with a stale local copy, and ``push_state``
    would clobber it with a non-conditional ``put_file``. The storage is the authority: a
    ``RoutingStorage`` answers from its own configured prefixes (which can differ from the module
    constant). A non-routing CAS backend (e.g. a plain ``r2``) has no per-instance prefix list, so
    fall back to the module table. A non-CAS backend (plain B2 / local) keeps bulk-syncing the file
    as before (the local-file fallback path)."""
    predicate = getattr(storage, "is_cas_managed_key", None)
    if callable(predicate):
        return bool(predicate(key))
    if not getattr(storage, "cas_capable", False):
        return False
    from citypods.storage.routing import COORDINATION_PREFIXES

    return bool(COORDINATION_PREFIXES) and key.startswith(COORDINATION_PREFIXES)


# Mirror gc_audio's safety floor: a remote state object with no local counterpart is only
# reaped once it is older than this, so an object written by a build that hasn't yet produced
# its local copy isn't deleted out from under it.
RECONCILE_MIN_AGE_DAYS = 7.0


def _supported(storage) -> bool:
    return storage is not None and hasattr(storage, "get_file") and hasattr(storage, "list_objects")


def _digest(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_safe_rel_state_path(rel: str) -> bool:
    """Establish syntactic safety and containment for relative state keys.

    Rejects non-string types, leading slashes or Windows drives, traversal components
    ('.' or '..'), unapproved suffixes, and reserved system journal names.
    """
    if not isinstance(rel, str) or not rel:
        return False
    if rel.startswith(("/", "\\")):
        return False
    if rel != normpath(rel):
        return False
    if rel in {".", ".."} or rel.startswith("../"):
        return False
    candidate = PurePosixPath(rel)
    if candidate.is_absolute():
        return False
    if any(part in {".", ".."} for part in candidate.parts):
        return False
    if candidate.suffix not in _SUFFIXES:
        return False
    if rel in {MANIFEST_REL_PATH, DIRTY_JOURNAL_NAME, TOMBSTONE_JOURNAL_NAME}:
        return False
    return True


def _safe_state_destination(state_dir: Path, rel: str) -> Path | None:
    """Resolve and verify that relative state path ``rel`` is safely confined within ``state_dir``.

    Protects against absolute path overrides, traversal escapes, and symlink hijacking
    targeting external files or directories outside ``state_dir``. Returns the verified
    ``Path`` object within ``state_dir``, or ``None`` if containment is violated.
    """
    if not _is_safe_rel_state_path(rel):
        return None
    state_root = Path(state_dir).resolve()
    # Join parts explicitly from PurePosixPath to prevent truediv root overrides
    dest = state_root.joinpath(*PurePosixPath(rel).parts)
    try:
        resolved = dest.resolve()
        # Ensure the destination resolves inside state_root and is not an existing symlink
        if dest.is_symlink() or not resolved.is_relative_to(state_root):
            return None
    except (OSError, ValueError):
        return None
    return dest


def _manifest_path(state_dir: Path) -> Path:
    return Path(state_dir) / MANIFEST_REL_PATH


def _journal_rel_path(state_dir: Path, raw_path: str | Path, *, label: str) -> str:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        try:
            candidate = candidate.resolve().relative_to(Path(state_dir).resolve())
        except ValueError:
            raise ValueError(f"{label} path escapes state_dir: {raw_path!r}") from None
    rel = normpath(candidate.as_posix())
    if rel in {".", ".."} or rel.startswith("../"):
        raise ValueError(f"{label} path escapes state_dir: {raw_path!r}")
    if Path(rel).suffix not in _SUFFIXES:
        raise ValueError(f"{label} path must be JSON or JSONL: {raw_path!r}")
    if rel in {MANIFEST_REL_PATH, DIRTY_JOURNAL_NAME, TOMBSTONE_JOURNAL_NAME}:
        raise ValueError(f"{label} path is reserved: {raw_path!r}")
    return rel


def _read_journal(path: Path, state_dir: Path, *, label: str) -> set[str]:
    try:
        data = json.loads(path.read_text()) if path.exists() else []
    except (OSError, ValueError, TypeError):
        return set()
    if not isinstance(data, list):
        return set()
    valid: set[str] = set()
    for raw in data:
        if not isinstance(raw, str):
            continue
        try:
            valid.add(_journal_rel_path(state_dir, raw, label=label))
        except ValueError:
            # Journals are optimization hints; discard hand-edited/corrupt entries rather than
            # allowing them to reach a destructive consumer.
            continue
    return valid


def mark_state_dirty(state_dir: Path, *paths: str | Path) -> None:
    """Register exact state paths changed by a writer.

    The journal is deliberately local and disposable: it is an optimization hint, never the
    source of truth. A missing or malformed journal makes ``push_state`` use its safe scan path.
    """
    state_dir = Path(state_dir)
    with _JOURNAL_LOCK:
        state_dir.mkdir(parents=True, exist_ok=True)
        journal = state_dir / DIRTY_JOURNAL_NAME
        dirty = _read_journal(journal, state_dir, label="dirty")
        dirty.update(_journal_rel_path(state_dir, raw, label="dirty") for raw in paths)
        journal.write_text(json.dumps(sorted(dirty), indent=2) + "\n")


def mark_state_deleted(state_dir: Path, *paths: str | Path) -> None:
    """Record explicit state removals; partial local checkouts never imply deletion."""
    state_dir = Path(state_dir)
    with _JOURNAL_LOCK:
        state_dir.mkdir(parents=True, exist_ok=True)
        path = state_dir / TOMBSTONE_JOURNAL_NAME
        tombstones = _read_journal(path, state_dir, label="tombstone")
        tombstones.update(_journal_rel_path(state_dir, raw, label="tombstone") for raw in paths)
        path.write_text(json.dumps(sorted(tombstones), indent=2) + "\n")


def clear_state_dirty(state_dir: Path, *paths: str | Path) -> None:
    """Remove exact state paths from the dirty journal after verified persistence."""
    state_dir = Path(state_dir)
    with _JOURNAL_LOCK:
        journal = state_dir / DIRTY_JOURNAL_NAME
        if not journal.exists():
            return
        dirty = _read_journal(journal, state_dir, label="dirty")
        for raw in paths:
            dirty.discard(_journal_rel_path(state_dir, raw, label="dirty"))
        if dirty:
            journal.write_text(json.dumps(sorted(dirty), indent=2) + "\n")
        else:
            journal.unlink(missing_ok=True)


GLOBAL_CONTROL_PREFIXES: tuple[str, ...] = (
    "run_summary.json",
    "run_events/",
    "membership/",
    "source_refresh.json",
    "asr_runtime_log.json",
    "transcript_quality_log.json",
    "transcript_quality_calibration_trend.json",
    "transcript_quality_rollups.json",
)


# Speaker data moved to the private bucket (`citypods.speaker_store`). The public copies must not be
# pulled, re-pushed from a stale cache, or reaped before the migration has copied them.
PRIVATE_STATE_PATHS: frozenset[str] = frozenset(
    {LEGACY_REGISTRY, LEGACY_EVALUATION, LEGACY_TURN_EVIDENCE}
)


def shard_pull_prefixes(owned_sources: Iterable[str]) -> list[str]:
    """Prefix list for shard-scoped sparse state fetching (Review/45 Initiative 1)."""
    return [f"sources/{k}/" for k in sorted(owned_sources)] + list(GLOBAL_CONTROL_PREFIXES)


def _validate_manifest(manifest: object) -> dict | None:
    if (
        not isinstance(manifest, dict)
        or manifest.get("version") != MANIFEST_VERSION
        or not isinstance(manifest.get("generation"), int)
        or not isinstance(manifest.get("objects"), dict)
        or not isinstance(manifest.get("tombstones", []), list)
        or not all(isinstance(value, dict) for value in manifest["objects"].values())
        or not all(_is_safe_rel_state_path(rel) for rel in manifest["objects"])
        or not all(_is_safe_rel_state_path(rel) for rel in manifest.get("tombstones", []))
    ):
        return None
    return manifest


def _load_manifest(storage, state_dir: Path, *, log) -> dict | None:
    """Read and validate the compact remote index, returning None to request full sync."""
    if not _supported(storage):
        return None
    with tempfile.TemporaryDirectory() as td:
        local = Path(td) / "manifest.json"
        try:
            if not storage.get_file(MANIFEST_KEY, local):
                return None
            manifest = json.loads(local.read_text())
        except (OSError, ValueError, TypeError) as exc:
            log(f"state: WARNING invalid remote manifest ({exc}); falling back to full sync")
            return None
    if _validate_manifest(manifest) is None:
        log("state: WARNING incompatible remote manifest; falling back to full sync")
        return None
    return manifest


def _manifest_object(rel: str, path: Path) -> dict:
    return {
        "digest": _digest(path),
        "size": path.stat().st_size,
        "category": rel.split("/", 1)[0] or "root",
    }


def _read_local_manifest(state_dir: Path) -> dict:
    path = _manifest_path(state_dir)
    try:
        data = json.loads(path.read_text())
        if data.get("version") == MANIFEST_VERSION and isinstance(data.get("objects"), dict):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"version": MANIFEST_VERSION, "generation": 0, "objects": {}, "tombstones": []}


def _write_local_manifest(state_dir: Path, manifest: dict) -> None:
    path = _manifest_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def ensure_remote_manifest(storage, state_dir: Path, *, log=None) -> bool:
    """Seed a complete remote manifest after a full B2 fallback restore.

    ``pull_state`` can restore a complete local snapshot by listing B2 when the R2 manifest is
    absent. A later scoped push must not publish only its owned subset as a new manifest, so the
    ASR reconcile job calls this once after that full restore. The seed indexes local durable files
    without re-uploading them; their canonical bytes are already on B2. Returns whether a manifest
    is present or was successfully seeded. A concurrent seed is harmless: the conditional write
    loses and the caller's subsequent scoped push will re-read the winner.
    """
    if not _supported(storage) or not getattr(storage, "cas_capable", False):
        return False
    emit = log or (lambda msg: print(msg, flush=True))
    state_dir = Path(state_dir)
    try:
        current = storage.get_bytes(MANIFEST_KEY)
    except Exception as exc:  # noqa: BLE001 — leave the B2-list fallback available for retry
        emit(f"state: WARNING could not inspect remote manifest for seed ({exc})")
        return False
    if current is not None:
        return True

    objects = {}
    for path in sorted(state_dir.rglob("*")):
        if not path.is_file() or path.suffix not in _SUFFIXES:
            continue
        rel = path.relative_to(state_dir).as_posix()
        if rel in {MANIFEST_REL_PATH, DIRTY_JOURNAL_NAME, TOMBSTONE_JOURNAL_NAME}:
            continue
        if _is_cas_managed(storage, f"{STATE_PREFIX}/{rel}"):
            continue
        objects[rel] = _manifest_object(rel, path)
    tombstones = _read_journal(state_dir / TOMBSTONE_JOURNAL_NAME, state_dir, label="tombstone")
    manifest = {
        "version": MANIFEST_VERSION,
        "generation": 1,
        "updated_at": datetime.now(UTC).isoformat(),
        "objects": objects,
        "tombstones": sorted(tombstones),
    }
    payload = json.dumps(manifest, indent=2, sort_keys=True).encode()
    try:
        storage.put_cas(MANIFEST_KEY, payload, "application/json", if_none_match="*")
    except Exception as exc:  # noqa: BLE001 — a concurrent seed or transient retry is safe
        emit(f"state: WARNING could not seed remote manifest ({exc})")
        return False
    _write_local_manifest(state_dir, manifest)
    emit(f"state: seeded remote manifest with {len(objects)} object(s)")
    return True


def _full_state_keys(storage):
    return [
        key
        for key, _ in storage.list_objects(f"{STATE_PREFIX}/")
        if (rel := key[len(STATE_PREFIX) + 1 :])
        and _is_safe_rel_state_path(rel)
        and not _is_cas_managed(storage, key)
    ]


def _remote_stamps(storage, prefixes, *, log) -> dict[str, list] | None:
    """``{rel: [modified, size]}`` for the bucket's state objects under ``prefixes``.

    The manifest is not rewritten by the merge pushes that write most record files, so only the
    object listing says whether a cached copy is current. ``None`` when the listing fails: the
    manifest cannot stand in for it, so the caller downloads those files again.
    """
    listing = getattr(storage, "iter_objects", None)
    stamps: dict[str, list] = {}
    try:
        for prefix in prefixes:
            full = f"{STATE_PREFIX}/{prefix}"
            rows = listing(full) if callable(listing) else storage.list_objects(full)
            for key, modified, *size in rows:
                stamps[key[len(STATE_PREFIX) + 1 :]] = [str(modified), size[0] if size else None]
    except Exception as exc:  # noqa: BLE001 — downloading is always a safe substitute
        log(f"state: WARNING could not list remote state ({exc}); downloading it again")
        return None
    return stamps


def _read_stamps(state_dir: Path) -> dict:
    try:
        data = json.loads((state_dir / REMOTE_STAMPS_NAME).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _list_record_updates(storage, state_dir: Path, requested_paths, prefixes) -> dict:
    """Stored record updates for the sources a pull covers. A failed listing is not "none" while
    saves store updates, or where this directory has already seen some: the pull would hand back
    records that silently miss the latest work."""
    from citypods.storage.base import StorageReadUnavailable

    if requested_paths is not None:
        wanted = [m[1] for rel in requested_paths if (m := _EPISODES_FILE.fullmatch(rel))]
        if not wanted:
            return {}
    elif prefixes is not None:
        if not any(p.startswith("sources/") or "sources/".startswith(p) for p in prefixes):
            return {}
    for attempt in range(3):
        try:
            found = record_updates.list_updates(storage)
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == 2 and (
                record_updates_enabled() or any(_read_record_seqs(state_dir).values())
            ):
                raise StorageReadUnavailable(record_updates.UPDATES_PREFIX, exc) from exc
            if attempt == 2:
                print(f"state: WARNING could not list record updates ({exc})", flush=True)
                return {}
            time.sleep(0.5 * 2**attempt)
    if requested_paths is not None:
        return {sk: files for sk, files in found.items() if sk in wanted}
    if prefixes is not None:
        return {
            sk: files
            for sk, files in found.items()
            if f"sources/{sk}/episodes.json".startswith(prefixes)
        }
    return found


def pull_state(
    storage,
    state_dir: Path,
    *,
    only_paths=None,
    only_prefixes=None,
    exclude_prefixes=None,
    apply_tombstones: bool = True,
    log=None,
) -> int:
    """Download the durable state snapshot from the bucket into ``state_dir`` (bucket wins).
    Returns the number of files restored. No-op for backends without sync support.

    ``only_paths`` (optional): when given, restrict the pull to the listed relative paths (e.g.
    ``["r7_speaker_registry.json"]``). Must be valid relative paths confined to ``state_dir``.
    A requested path absent from a present manifest (and not tombstoned) is still checked
    directly, so a stale or degraded index cannot silently empty a scoped restore.

    ``only_prefixes`` (optional): when given, restrict the pull to relative paths starting with
    any of the listed prefixes (e.g. ``["sources/denton-tx/"]``). Mutually exclusive with
    ``only_paths``.

    ``exclude_prefixes`` (optional): relative prefixes to skip (e.g. ``("run_events/",)``). May
    be combined with ``only_prefixes`` or ``only_paths``. Excluded paths are neither downloaded
    nor unlinked by remote tombstones.

    ``apply_tombstones`` (default True): whether to delete local files matching remote tombstones.
    When False, provides a download-only restore contract for reporting/read-only consumers.

    All restored objects and tombstones are strictly confined to ``state_dir``. Any malicious,
    absolute, escaping ('..'), or symlinked paths targeting files outside ``state_dir`` are
    safely rejected before filesystem operations.

    A single key that keeps failing with a transient storage read error (timeout, dropped
    connection, transient S3 response, or known botocore parser failure — see
    ``storage.s3.is_transient_storage_error``) is logged and skipped rather
    than aborting the whole restore: render "must always finish so the deploy isn't gated"
    (citypods/run.py), and a skipped file just keeps its existing local copy — the bucket is
    canonical, so it self-heals on the next run that can reach it. A non-transient error
    (e.g. a real 403) still propagates; that is an operator problem, not a blip to paper over.

    The exception is a source's record file with no local copy to keep. It is tried once more
    and then raises :class:`StorageReadUnavailable`: the caller would otherwise take the source
    for empty, rebuild it from the provider listing and write that over the real records. This
    stops a render too: its previous deployment stays up, which beats feeds with no history.
    """
    if not _supported(storage):
        return 0
    from citypods.storage.base import StorageReadUnavailable
    from citypods.storage.s3 import is_transient_storage_error

    if only_prefixes is not None and only_paths is not None:
        raise ValueError("only_prefixes and only_paths are mutually exclusive")
    prefixes = tuple(only_prefixes) if only_prefixes is not None else None
    excludes = tuple(exclude_prefixes) if exclude_prefixes else ()
    emit = log or (lambda msg: print(msg, flush=True))
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    if only_paths is not None:
        exact_paths = set()
        for raw_path in only_paths:
            path_obj = Path(raw_path)
            if path_obj.is_absolute():
                raise ValueError(f"only_paths entry must be relative: {raw_path!r}")
            rel_norm = normpath(path_obj.as_posix())
            if rel_norm in {".", ".."} or rel_norm.startswith("../"):
                raise ValueError(f"only_paths entry is not a valid relative file: {raw_path!r}")
            exact_paths.add(rel_norm)
        requested_paths = frozenset(exact_paths)
    else:
        requested_paths = None

    manifest = _load_manifest(storage, state_dir, log=emit)
    if manifest is not None:
        objects = manifest["objects"]
        tombstones = set(manifest.get("tombstones", []))
        keys = [f"{STATE_PREFIX}/{rel}" for rel in objects if rel not in tombstones]
        if requested_paths is not None:
            # An exact-path caller names the object it needs. A stale manifest (for example one
            # read from the primary backend when the R2 coordination client was not configured)
            # may omit a live object; absence from the index is not a tombstone, so try it.
            unlisted = sorted(
                rel
                for rel in requested_paths - set(objects) - tombstones
                if not (excludes and rel.startswith(excludes))
            )
            if unlisted:
                emit(
                    "state: requested path(s) absent from remote manifest; checking directly: "
                    + ", ".join(unlisted)
                )
            keys.extend(f"{STATE_PREFIX}/{rel}" for rel in unlisted)
        # A valid manifest is authoritative for remote state. Do not remove local files here:
        # unpushed local writes may be present after an interrupted run. Tombstones are applied
        # only to files that are not locally dirty, and respect requested scope.
        if apply_tombstones:
            try:
                dirty = set(json.loads((state_dir / DIRTY_JOURNAL_NAME).read_text()))
            except (OSError, ValueError, TypeError):
                dirty = set()
            for rel in tombstones - dirty:
                if prefixes is not None and not rel.startswith(prefixes):
                    continue
                if requested_paths is not None and rel not in requested_paths:
                    continue
                if excludes and rel.startswith(excludes):
                    continue
                dest = _safe_state_destination(state_dir, rel)
                if dest is None:
                    emit(f"state: WARNING skipping unconfined tombstone {rel}")
                    continue
                dest.unlink(missing_ok=True)
    elif requested_paths is not None:
        # A scoped consumer already knows its exact keys. Do not list the whole snapshot merely
        # because an older deployment has not published a manifest yet: that fallback can contain
        # thousands of unrelated objects and defeats the purpose of the narrow restore.
        keys = [f"{STATE_PREFIX}/{rel}" for rel in requested_paths]
    elif prefixes is not None:
        keys = [
            k
            for k in _full_state_keys(storage)
            if (k[len(STATE_PREFIX) + 1 :]).startswith(prefixes)
        ]
    else:
        keys = _full_state_keys(storage)

    # When only specific files or prefixes are requested, filter the key list before checking
    # freshness or spawning the thread pool — we don't need to download or stat other files.
    if requested_paths is not None:
        wanted = {f"{STATE_PREFIX}/{rel}" for rel in requested_paths}
        keys = [k for k in keys if k in wanted]
    elif prefixes is not None:
        keys = [k for k in keys if (k[len(STATE_PREFIX) + 1 :]).startswith(prefixes)]
    if excludes:
        keys = [k for k in keys if not k[len(STATE_PREFIX) + 1 :].startswith(excludes)]
    keys = [k for k in keys if k[len(STATE_PREFIX) + 1 :] not in PRIVATE_STATE_PATHS]

    # The update files stored on top of each source's records (review/80), from one listing.
    updates = _list_record_updates(storage, state_dir, requested_paths, prefixes)
    seqs = {sk: files[-1].seq for sk, files in updates.items()}
    stamps: dict[str, list] = {}

    # Materialize the key list first (a single paginated LIST on fallback), then fan the per-object
    # GETs out across a bounded pool. Filtering here keeps the pool doing only real work.
    if manifest is not None:
        scope = requested_paths if requested_paths is not None else prefixes
        listed = sorted(
            {
                max(tracked, wanted, key=len)
                for tracked in _UNINDEXED_PREFIXES
                for wanted in (("",) if scope is None else scope)
                if tracked.startswith(wanted) or wanted.startswith(tracked)
            }
        )
        stamps = _remote_stamps(storage, listed, log=emit)
        unlistable = stamps is None
        stamps = stamps or {}
        base_stamps = {rel: list(stamp) for rel, stamp in stamps.items()}
        for sk, seq in seqs.items():
            # A new update makes the local copy as stale as a new base does.
            if (rel := f"sources/{sk}/episodes.json") in stamps:
                stamps[rel] = [*stamps[rel], seq]
        seen = _read_stamps(state_dir)
        objects = manifest["objects"]

        def _needs_restore(rel: str) -> bool:
            local = _safe_state_destination(state_dir, rel)
            if local is None or not local.is_file():
                return True
            if unlistable and rel.startswith(_UNINDEXED_PREFIXES):
                return True
            stamp = stamps.get(rel)
            if stamp is None:
                # Nothing to compare the object with: trust only a matching manifest entry.
                return _digest(local) != str(objects.get(rel, {}).get("digest", ""))
            if seen.get(rel) != [*stamp, _digest(local)]:
                return True
            # Current: the local bytes, not a possibly stale manifest entry, are the baseline.
            objects[rel] = _manifest_object(rel, local)
            return False

        # The merge pushes never add a record file to the manifest either, so a source written
        # only by them (every newly onboarded city) is found in the listing alone. Left out, it
        # reads as a source with no records: its audio looks orphaned and no issue can close.
        known = set(keys)
        keys += [
            key
            for rel in sorted(stamps)
            if _RECORD_FILE.fullmatch(rel)
            and rel not in tombstones
            and (prefixes is None or rel.startswith(prefixes))
            and (requested_paths is None or rel in requested_paths)
            and not (excludes and rel.startswith(excludes))
            and (key := f"{STATE_PREFIX}/{rel}") not in known
            and not _is_cas_managed(storage, key)
        ]
        keys = [key for key in keys if _needs_restore(key[len(STATE_PREFIX) + 1 :])]
    if not keys:
        if manifest is not None:
            _write_local_manifest(state_dir, manifest)
        return 0

    base_cache = record_updates.BaseCache(state_dir)

    def _fetch(key: str, dest: Path) -> bool:
        match = _EPISODES_FILE.fullmatch(key[len(STATE_PREFIX) + 1 :])
        if match and match[1] in updates:
            try:
                remote = record_updates.read_remote(storage, match[1], cache=base_cache)
            except record_updates.RecordsUnreadable as exc:
                raise StorageReadUnavailable(key, exc) from exc
            if not remote.exists:
                return False
            record_updates.replace_file(dest, record_updates.base_bytes(remote.records, 0))
            _note_record_seqs(state_dir, {match[1]: remote.last_seq})
            return True
        got = bool(storage.get_file(key, dest))
        if got and match and manifest is not None:
            base_cache.adopt(match[1], base_stamps.get(key[len(STATE_PREFIX) + 1 :]), dest)
        return got

    def _restore_one(key: str) -> bool:
        rel = key[len(STATE_PREFIX) + 1 :]
        dest = _safe_state_destination(state_dir, rel)
        if dest is None:
            emit(f"state: WARNING skipping unconfined key {key}")
            return False
        try:
            return _fetch(key, dest)
        except Exception as exc:
            if not (isinstance(exc, StorageReadUnavailable) or is_transient_storage_error(exc)):
                raise
            # A single key that keeps failing transiently keeps its existing local copy (the
            # bucket is canonical, so it self-heals next run) rather than aborting the whole
            # restore — same fail-soft contract as the original serial loop.
            emit(f"state: WARNING transient error restoring {key} ({exc}); keeping local copy")
            return False

    workers = min(_STATE_SYNC_MAX_WORKERS, len(keys))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # ``map`` re-raises the first non-transient error from any worker (propagating a real 403
        # to the caller, exactly as the serial loop did), and otherwise yields one bool per key.
        results = list(pool.map(_restore_one, keys))
    for index, key in enumerate(keys):
        rel = key[len(STATE_PREFIX) + 1 :]
        dest = _safe_state_destination(state_dir, rel)
        if results[index] or dest is None or dest.is_file() or not _RECORD_FILE.fullmatch(rel):
            continue
        # A record file with nothing to fall back on: once more, after the burst of parallel
        # reads, and fail rather than let the run treat the source as having no records.
        try:
            results[index] = _fetch(key, dest)
        except StorageReadUnavailable:
            raise
        except Exception as exc:
            if not is_transient_storage_error(exc):
                raise
            raise StorageReadUnavailable(key, exc) from exc
    restored = sum(1 for got in results if got)
    if manifest is not None:
        # The remote manifest is only refreshed by whole-file pushes; the merge pushes that write
        # most record files never update it, so its digests for them are stale (43 of 48 record
        # files on 2026-12-09). The local copy is the baseline for "changed since this pull", so
        # it must describe the bytes just downloaded or every such file reads as modified.
        for key, got in zip(keys, results, strict=True):
            rel = key[len(STATE_PREFIX) + 1 :]
            dest = _safe_state_destination(state_dir, rel)
            if got and dest is not None and dest.is_file():
                manifest["objects"][rel] = _manifest_object(rel, dest)
                if rel in stamps:
                    seen[rel] = [*stamps[rel], manifest["objects"][rel]["digest"]]
        _write_local_manifest(state_dir, manifest)
        (state_dir / REMOTE_STAMPS_NAME).write_text(json.dumps(seen, sort_keys=True))
    return restored


def push_state(
    storage,
    state_dir: Path,
    *,
    only_prefixes=None,
    only_paths=None,
    exclude_prefixes=None,
    log=None,
) -> int:
    """Upload state files under ``state_dir`` to the bucket's ``state/`` prefix.
    Returns the number of durable-scope candidates reconciled. Unchanged candidates may require
    no PUT because the manifest already proves them current. No-op for backends without sync
    support.

    ``only_prefixes`` (the scope hook the H6b shards use): when given, push **only** files whose
    path relative to ``state_dir`` (POSIX form) starts with one of the prefixes. A source-sharded
    ``audio``/``asr`` job pulls the whole prefix for render context but owns only a subset of
    sources, so it must push back **only** the ``source_key``s it owns — e.g.
    ``only_prefixes=["sources/<key>/"]`` — or it would re-upload its now-stale copy of a sibling
    shard's record (the cross-shard clobber, review/12 §H6). ``None`` (default) pushes the whole
    snapshot, which is correct for the single-writer (unsharded enrich) case.

    ``only_paths`` is an exact relative-path scope for callers that know the one file they just
    created. It is mutually exclusive with ``only_prefixes`` and avoids rescanning/re-uploading
    historical files under an append-only directory such as ``run_events/``.

    Logs a start count and one line per file (``log``, default ``print(..., flush=True)``): this
    is the run's last write before it's considered durably persisted, and it used to be a silent
    black box — a slow or stuck upload here was indistinguishable from any other cause of a run
    running out of wall-clock budget (issue: the tag lane's finalization tail gave no visibility
    into what it was doing before GitHub's hard job timeout cancelled it mid-persist).

    Uploads run across a bounded worker pool (mirroring ``pull_state``'s parallel restore, same
    ``_STATE_SYNC_MAX_WORKERS``): a real `tag` lane run was caught pushing only 1,503 of 3,554
    files serially in the ~9 minutes of tail budget it had before GitHub's hard job timeout killed
    it mid-upload — the identical latency-bound-not-bandwidth-bound cost ``pull_state`` was already
    fixed on the download side. Each upload writes its own distinct remote key, so there is no
    shared mutable state to guard."""
    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    state_dir = Path(state_dir)
    if not state_dir.exists():
        return 0
    if only_prefixes is not None and only_paths is not None:
        raise ValueError("only_prefixes and only_paths are mutually exclusive")
    explicitly_scoped = only_prefixes is not None or only_paths is not None
    prefixes = tuple(only_prefixes) if only_prefixes is not None else None
    excludes = tuple(exclude_prefixes) if exclude_prefixes else ()
    exact_paths = set()
    for raw_path in only_paths or ():
        path_obj = Path(raw_path)
        if path_obj.is_absolute():
            raise ValueError(f"only_paths entry must be relative: {raw_path!r}")
        rel = normpath(path_obj.as_posix())
        if rel in {".", ".."} or rel.startswith("../"):
            raise ValueError(f"only_paths entry is not a valid relative file: {raw_path!r}")
        exact_paths.add(rel)
    exact_paths = frozenset(exact_paths)
    journal_path = state_dir / DIRTY_JOURNAL_NAME
    journal_paths = None
    if only_paths is None and only_prefixes is None and journal_path.exists():
        try:
            journal_paths = sorted(_read_journal(journal_path, state_dir, label="dirty"))
        except (OSError, ValueError, TypeError):
            journal_paths = None
    journal_driven = journal_paths is not None
    if journal_driven and not explicitly_scoped:
        # The journal narrows the upload decision, not candidate discovery: an unjournaled write
        # must still be compared with the manifest rather than being hidden by a warm cache.
        only_paths = None

    if only_paths is not None:
        # Exact-path callers already know the files they created; avoid walking the retained
        # state tree just to rediscover one append-only event.
        candidates = []
        for rel in sorted(exact_paths):
            if excludes and rel.startswith(excludes):
                continue
            path = state_dir / rel
            try:
                path.resolve().relative_to(state_dir.resolve())
            except ValueError:
                raise ValueError(f"only_paths entry escapes state_dir: {rel!r}") from None
            if not path.is_file() or path.suffix not in _SUFFIXES:
                continue
            if _is_cas_managed(storage, f"{STATE_PREFIX}/{rel}"):
                continue
            if rel.startswith(f"{PRUNED_UIDS_PREFIX}/"):
                continue  # written only by record_pruned_uids, under the source's lock
            if rel in PRIVATE_STATE_PATHS:
                continue
            candidates.append(rel)
    else:
        candidates = []
        for path in sorted(state_dir.rglob("*")):
            if not path.is_file() or path.suffix not in _SUFFIXES:
                continue
            rel = path.relative_to(state_dir).as_posix()
            if rel in {MANIFEST_REL_PATH, DIRTY_JOURNAL_NAME, TOMBSTONE_JOURNAL_NAME}:
                continue
            if excludes and rel.startswith(excludes):
                continue
            if prefixes is not None and not rel.startswith(prefixes):
                continue
            if rel.startswith(f"{PRUNED_UIDS_PREFIX}/"):
                continue
            if _is_cas_managed(storage, f"{STATE_PREFIX}/{rel}"):
                continue
            if rel in PRIVATE_STATE_PATHS:
                continue
            candidates.append(rel)
    tombstone_path = state_dir / TOMBSTONE_JOURNAL_NAME
    if not candidates and not tombstone_path.exists():
        return 0

    remote_manifest = _load_manifest(storage, state_dir, log=emit)
    manifest = remote_manifest or {
        "version": MANIFEST_VERSION,
        "generation": 0,
        "objects": {},
        "tombstones": [],
    }
    remote_objects = dict(manifest.get("objects", {}))
    remote_tombstones = set(manifest.get("tombstones", []))
    changed = [
        rel
        for rel in candidates
        if remote_manifest is None
        or rel in remote_tombstones
        or remote_objects.get(rel, {}).get("digest") != _digest(state_dir / rel)
    ]
    deleted = _read_journal(tombstone_path, state_dir, label="tombstone")
    if not changed and not deleted:
        _write_local_manifest(state_dir, manifest)
        journal_path.unlink(missing_ok=True)
        # The return value is a durable-scope count used by cleanup callers as a successful
        # persistence signal. It is intentionally not a network-upload count; the manifest is
        # what proves unchanged objects were safely reconciled without PUTs.
        return len(changed) if journal_driven else len(candidates)
    emit(f"state: pushing {len(changed)} file(s) to durable storage")
    record_seqs = _read_record_seqs(state_dir)

    def _push_one(rel: str) -> None:
        emit(f"state: pushing {rel}")
        match = _EPISODES_FILE.fullmatch(rel)
        if match and (through := record_seqs.get(match[1], 0)):
            # Say which updates this copy contains, so that readers do not apply them again.
            from citypods.records import load_records

            record_updates.put_base(storage, match[1], load_records(state_dir, match[1]), through)
            return
        storage.put_file(f"{STATE_PREFIX}/{rel}", state_dir / rel, "application/json")

    if changed:
        workers = min(_STATE_SYNC_MAX_WORKERS, len(changed))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # ``map`` re-raises the first error from any worker (matching the serial loop's
            # contract: an upload failure is not transient-tolerant here the way a restore's is,
            # since a partial push must not be silently reported as complete).
            for _ in pool.map(_push_one, changed):
                pass

    # A scoped writer may have restored state from the B2-list fallback but only owns a subset of
    # files. Never let that subset become a new authoritative manifest; the next full restore must
    # continue using the B2 listing until the run-start reconcile job seeds a complete R2 index.
    if remote_manifest is None and explicitly_scoped:
        emit("state: remote manifest absent; retaining B2-list fallback after scoped push")
        return len(changed) if journal_driven else len(candidates)

    delta_objects = {rel: _manifest_object(rel, state_dir / rel) for rel in changed}

    def _merge_manifest(base: dict) -> dict:
        objects = dict(base.get("objects", {}))
        objects.update(delta_objects)
        tombstones = set(base.get("tombstones", []))
        tombstones.update(deleted)
        for rel in delta_objects:
            tombstones.discard(rel)
        for rel in deleted:
            objects.pop(rel, None)
        return {
            "version": MANIFEST_VERSION,
            "generation": int(base.get("generation", 0)) + 1,
            "updated_at": datetime.now(UTC).isoformat(),
            "objects": objects,
            "tombstones": sorted(tombstones),
        }

    new_manifest = _merge_manifest(manifest)
    payload = json.dumps(new_manifest, indent=2, sort_keys=True).encode()
    cas_done = False
    cas_attempted = False
    if (
        getattr(storage, "cas_capable", False)
        and hasattr(storage, "get_bytes")
        and hasattr(storage, "put_cas")
    ):
        cas_attempted = True
        for attempt in range(_MANIFEST_CAS_ATTEMPTS):
            try:
                current = storage.get_bytes(MANIFEST_KEY)
                if current is None:
                    base = {
                        "version": MANIFEST_VERSION,
                        "generation": 0,
                        "objects": {},
                        "tombstones": [],
                    }
                    etag_kwargs = {"if_none_match": "*"}
                else:
                    raw_manifest = json.loads(current[0])
                    base = _validate_manifest(raw_manifest)
                    if base is None:
                        emit("state: WARNING incompatible CAS manifest; keeping prior manifest")
                        break
                    etag_kwargs = {"if_match": current[1]}
                new_manifest = _merge_manifest(base)
                payload = json.dumps(new_manifest, indent=2, sort_keys=True).encode()
                storage.put_cas(MANIFEST_KEY, payload, "application/json", **etag_kwargs)
                cas_done = True
                break
            except Exception as exc:  # noqa: BLE001 — preserve journals for the next run
                if attempt + 1 < _MANIFEST_CAS_ATTEMPTS:
                    emit(f"state: manifest CAS retry {attempt + 1}: {exc}")
                else:
                    emit(f"state: WARNING manifest CAS failed; keeping prior manifest ({exc})")
    if not cas_done and not cas_attempted:
        with tempfile.NamedTemporaryFile() as manifest_file:
            manifest_file.write(payload)
            manifest_file.flush()
            storage.put_file(MANIFEST_KEY, Path(manifest_file.name), "application/json")
    manifest_published = cas_done or not cas_attempted
    if manifest_published:
        _write_local_manifest(state_dir, new_manifest)
        journal_path.unlink(missing_ok=True)
        if deleted:
            if not hasattr(storage, "delete"):
                emit("state: WARNING storage cannot delete tombstones; retaining journal")
            else:
                failed_deletes = []
                for rel in deleted:
                    try:
                        storage.delete(f"{STATE_PREFIX}/{rel}")
                    except Exception as exc:  # noqa: BLE001 — retry on the next run
                        emit(f"state: WARNING could not delete tombstone {rel}: {exc}")
                        failed_deletes.append(rel)
                if failed_deletes:
                    tombstone_path.write_text(json.dumps(sorted(failed_deletes), indent=2) + "\n")
                else:
                    tombstone_path.unlink(missing_ok=True)
        else:
            tombstone_path.unlink(missing_ok=True)
    return len(changed) if journal_driven else len(candidates)


def publish_manifest_entries(
    storage,
    state_dir: Path,
    rel_paths,
    *,
    log=None,
) -> bool:
    """Update ``catalog/manifest.json`` for files already uploaded under ``record_write_lock``.

    Returns True when the remote manifest was updated (or no CAS backend is present).
    """
    if not _supported(storage):
        return False
    emit = log or (lambda msg: print(msg, flush=True))
    state_dir = Path(state_dir)
    delta_objects = {
        rel: _manifest_object(rel, state_dir / rel)
        for rel in sorted(set(rel_paths))
        if (state_dir / rel).is_file()
    }
    if not delta_objects:
        return True

    def _merge(base: dict) -> dict:
        objects = dict(base.get("objects", {}))
        objects.update(delta_objects)
        tombstones = set(base.get("tombstones", [])) - set(delta_objects)
        return {
            "version": MANIFEST_VERSION,
            "generation": int(base.get("generation", 0)) + 1,
            "updated_at": datetime.now(UTC).isoformat(),
            "objects": objects,
            "tombstones": sorted(tombstones),
        }

    if (
        getattr(storage, "cas_capable", False)
        and hasattr(storage, "get_bytes")
        and hasattr(storage, "put_cas")
    ):
        for attempt in range(_MANIFEST_CAS_ATTEMPTS):
            try:
                current = storage.get_bytes(MANIFEST_KEY)
                if current is None:
                    base = {
                        "version": MANIFEST_VERSION,
                        "generation": 0,
                        "objects": {},
                        "tombstones": [],
                    }
                    etag_kwargs = {"if_none_match": "*"}
                else:
                    base = _validate_manifest(json.loads(current[0]))
                    if base is None:
                        emit("state: WARNING incompatible CAS manifest; skipping manifest update")
                        return False
                    etag_kwargs = {"if_match": current[1]}
                new_manifest = _merge(base)
                payload = json.dumps(new_manifest, indent=2, sort_keys=True).encode()
                storage.put_cas(MANIFEST_KEY, payload, "application/json", **etag_kwargs)
                _write_local_manifest(state_dir, new_manifest)
                return True
            except Exception as exc:  # noqa: BLE001 — retry on CAS conflict
                if attempt + 1 < _MANIFEST_CAS_ATTEMPTS:
                    emit(f"state: manifest CAS retry {attempt + 1}: {exc}")
                else:
                    emit(f"state: WARNING manifest CAS failed ({exc})")
                    return False
    return False


def fetch_remote_records(storage, src_key: str) -> dict | None:
    """Fetch + parse the CURRENT remote ``sources/<src_key>/episodes.json`` episodes dict — the
    freshest durable copy, which a sibling lane may have written since this run's ``pull_state``.

    Returns ``{}`` when the remote file does not exist yet (this run is the first to write the
    source — no clobber is possible), the parsed ``{uid: record}`` mapping on success, or ``None``
    when the object exists but cannot be read/parsed. The caller treats ``None`` as "skip this
    source's push": a transient read failure must never license pushing a possibly-stale whole
    record over a sibling's newer one. A backend *listing* error propagates to the caller (also
    treated as skip). No-op (``None``) for backends without sync support."""
    if not _supported(storage):
        return None
    try:
        return record_updates.read_remote(storage, src_key).records
    except record_updates.RecordsUnreadable:
        return None


def put_remote_records(storage, src_key: str, records: dict) -> None:
    """Replace a source's stored records whole. The caller holds the source's write lock and
    derived ``records`` from what is stored now, so every stored update is contained."""
    through = record_updates.last_stored_seq(storage, src_key)
    record_updates.put_base(storage, src_key, records, through)


# UIDs removed from a source's records on purpose (scripts/prune_duplicate_uids.py). A run that
# pulled before the removal still holds them, and the merged push would otherwise add them back.
PRUNED_UIDS_PREFIX = "archive/pruned-uids"
# Longer than any run can hold a snapshot; after it, a listing may introduce the UID again.
PRUNED_UIDS_TTL = timedelta(days=14)


def _pruned_uids_rel(src_key: str) -> str:
    return f"{PRUNED_UIDS_PREFIX}/{src_key}.json"


def fetch_pruned_uids(storage, src_key: str) -> dict[str, str]:
    """``{uid: removed_at}`` for one source's unexpired removals.

    Raises :class:`TransientStateSyncError` when the list exists but cannot be read, so a caller
    never mistakes an unreadable list for an empty one."""
    key = f"{STATE_PREFIX}/{_pruned_uids_rel(src_key)}"
    try:
        if not any(k == key for k, _ in storage.list_objects(key)):
            return {}
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "pruned.json"
            if not storage.get_file(key, dest):
                raise TransientStateSyncError(f"pruned-uid list for source {src_key} unreadable")
            removed = json.loads(dest.read_text())["removed"]
        cutoff = datetime.now(UTC) - PRUNED_UIDS_TTL
        return {uid: at for uid, at in removed.items() if datetime.fromisoformat(at) > cutoff}
    except TransientStateSyncError:
        raise
    except Exception as exc:  # noqa: BLE001 — unreadable must not read as empty
        raise TransientStateSyncError(
            f"pruned-uid list for source {src_key} unreadable: {exc}"
        ) from exc


def record_pruned_uids(storage, state_dir: Path, src_key: str, uids) -> str:
    """Add ``uids`` to the source's removal list and upload it; returns its state-relative path.

    Call it under :func:`record_write_lock`, before uploading the records without them."""
    removed = fetch_pruned_uids(storage, src_key)
    now = datetime.now(UTC).isoformat()
    removed.update(dict.fromkeys(uids, now))
    rel = _pruned_uids_rel(src_key)
    path = Path(state_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"removed": removed}, sort_keys=True), encoding="utf-8")
    storage.put_file(f"{STATE_PREFIX}/{rel}", path, "application/json")
    return rel


def _without_pruned(storage, src_key: str, remote: dict, local: dict) -> dict:
    """``local`` minus records deliberately removed from ``remote`` since it was pulled."""
    missing = local.keys() - remote.keys()
    if not missing:  # the common case costs no extra read
        return local
    gone = missing & fetch_pruned_uids(storage, src_key).keys()
    return {uid: rec for uid, rec in local.items() if uid not in gone} if gone else local


# A record file is shared by every lane and lives on B2, which has no compare-and-swap, so the
# fetch→merge→upload below is serialized by a short per-source lease on the R2 control plane.
# The wait outlasts the TTL, so a holder that died is always waited out.
RECORD_WRITE_LOCK_TTL_SECONDS = 10 * 60
RECORD_WRITE_LOCK_WAIT_SECONDS = 12 * 60
_RECORD_WRITE_LOCK_MAX_POLL_SECONDS = 15.0


@contextmanager
def record_write_lock(storage, src_key: str, *, log):
    """Hold the write lock for one source's ``episodes.json``.

    Yields a callable to run immediately before the upload; it raises if the lock was lost. Every
    way of failing to hold the lock raises :class:`TransientStateSyncError`. A backend without
    compare-and-swap (local, tests) has no concurrent writers to exclude and runs unlocked.
    """
    if not getattr(storage, "cas_capable", False):
        yield lambda: None
        return
    from citypods.ops import maintenance_leases as leases

    key = f"{leases.MAINTENANCE_LEASE_PREFIX}record-write/{src_key}.json"
    run_id = os.environ.get("GITHUB_RUN_ID")
    owner = f"github-actions:records:{run_id}" if run_id else f"local:records:{os.getpid()}"
    deadline = time.monotonic() + RECORD_WRITE_LOCK_WAIT_SECONDS
    delay = 0.5
    while True:
        try:
            lease = leases.acquire(
                storage, owner=owner, key=key, ttl_seconds=RECORD_WRITE_LOCK_TTL_SECONDS
            )
            break
        except leases.MaintenanceLeaseBusy as exc:
            if time.monotonic() >= deadline:
                raise TransientStateSyncError(f"record write lock busy: {exc}") from exc
            time.sleep(delay * random.uniform(0.5, 1.5))  # noqa: S311 -- jitter, not security
            delay = min(delay * 2, _RECORD_WRITE_LOCK_MAX_POLL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — never write unlocked
            raise TransientStateSyncError(f"record write lock unavailable: {exc}") from exc

    def assert_held() -> None:
        try:
            lease.assert_held()
        except Exception as exc:  # noqa: BLE001
            raise TransientStateSyncError(f"record write lock lost: {exc}") from exc

    try:
        yield assert_held
    finally:
        try:
            lease.release()
        except Exception as exc:  # noqa: BLE001 — the TTL recovers an unreleased lock
            log(f"state: WARNING record write lock release failed for {src_key}: {exc}")


def snapshot_records(state_dir: Path, source_keys, dest: Path) -> None:
    """Copy each source's ``episodes.json`` aside, as the baseline for
    :func:`push_record_changes`. Take it after the pull and before any mutation."""
    from citypods.records import records_path

    for sk in set(source_keys):
        source = records_path(Path(state_dir), sk)
        if source.is_file():
            _copy_atomic(source, records_path(Path(dest), sk))


def _copy_atomic(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        shutil.copyfile(source, staged)
        os.replace(staged, target)  # a reader sees the old file or the whole new one
    finally:
        staged.unlink(missing_ok=True)


_ABSENT = object()


def _apply_changes(target: dict, before: dict, after: dict) -> None:
    """Replay what changed between ``before`` and ``after`` onto ``target``, leaf by leaf."""
    for key in before.keys() | after.keys():
        old, new = before.get(key, _ABSENT), after.get(key, _ABSENT)
        if old == new:
            continue
        if new is _ABSENT:
            target.pop(key, None)
        elif (
            isinstance(new, dict)
            and isinstance(target.get(key), dict)
            and (old is _ABSENT or isinstance(old, dict))
        ):
            # Both sides hold the block (a sibling may have created it too): replay leaf edits.
            _apply_changes(target[key], {} if old is _ABSENT else old, new)
        elif isinstance(old, dict) and isinstance(new, dict):
            continue  # a sibling removed the block this edit changed; keep the removal
        else:
            target[key] = new


def push_record_changes(
    storage,
    state_dir: Path,
    baseline_dir: Path,
    source_keys,
    *,
    normalize: bool = False,
    log=None,
) -> int:
    """Push a maintenance edit without overwriting anything written since the pull.

    For each source, under its write lock, re-reads the remote record and applies only the fields
    that differ between ``baseline_dir`` and ``state_dir``. Records are never added or removed
    wholesale by their absence. ``normalize`` is for callers that rewrite whole records through
    ``Episode``: the same round trip is applied to the baseline so it is not read as an edit.
    Returns the number of source files pushed; a source that cannot be read or locked is skipped.
    A pushed source's baseline advances, so calling twice never replays an edit.
    """
    from citypods.records import (
        episode_to_record,
        load_records,
        record_to_episode,
        records_path,
        save_records,
    )

    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    state_dir, baseline_dir = Path(state_dir), Path(baseline_dir)
    pushed = 0
    for sk in sorted(set(source_keys)):
        local = load_records(state_dir, sk)
        before = load_records(baseline_dir, sk)
        if normalize:
            before = {u: episode_to_record(record_to_episode(r)) for u, r in before.items()}
        edits = {u: r for u, r in local.items() if u in before and before[u] != r}
        if not edits:
            continue
        local_path = records_path(state_dir, sk)
        read_digest = _digest(local_path)
        try:
            with (
                record_write_lock(storage, sk, log=emit) as assert_held,
                tempfile.TemporaryDirectory() as scratch,
            ):
                remote = fetch_remote_records(storage, sk)
                if remote is None:
                    raise TransientStateSyncError("remote record unreadable")
                for uid, record in edits.items():
                    if uid in remote:
                        _apply_changes(remote[uid], before[uid], record)
                # Upload from a scratch copy: a failed upload must leave the workspace and the
                # baseline as they were, so a retry still sees only this caller's edit.
                save_records(Path(scratch), sk, remote)
                staged = records_path(Path(scratch), sk)
                assert_held()
                put_remote_records(storage, sk, remote)
                uploaded_digest = _digest(staged)
                # The baseline is what was uploaded, not whatever the workspace holds by now; and a
                # workspace edited since it was read is left alone, still an edit to push.
                _copy_atomic(staged, records_path(baseline_dir, sk))
                untouched = _digest(local_path) == read_digest
                if untouched:
                    _copy_atomic(staged, local_path)
            pushed += 1  # durable from here on; the rest is bookkeeping
            if untouched:
                _mark_source_file_clean(
                    state_dir,
                    f"sources/{sk}/episodes.json",
                    local_path,
                    uploaded_digest=uploaded_digest,
                )
        except Exception as exc:  # noqa: BLE001 — skip this source rather than clobber it
            emit(f"state: WARNING could not finish pushing record changes for {sk}: {exc}")
    return pushed


def push_records_merged(
    storage,
    state_dir: Path,
    source_keys,
    *,
    protected_blocks,
    lane: str | None = None,
    owned_uids: dict[str, frozenset[str]] | None = None,
    agenda_link_baseline: dict[str, dict[str, dict[str, object]]] | None = None,
    maintenance_lease=None,
    log=None,
    raise_on_transient: bool = False,
    compact: bool = True,
    base_cache_dir: Path | None = None,
) -> int:
    """Foreign-block-preserving scoped push of owned ``sources/<key>/episodes.json`` files.

    A scoped lane run (audio / transcribe / align) owns only its own derived-artifact block, but a
    *different* lane's run touching the SAME source file at an overlapping read→write window must
    not regress the block it doesn't own (the cross-lane lost update: an ASR run finishing after an
    audio run re-uploads its start-of-run audio block, erasing freshly hosted audio — review/12
    §H6). For each owned source this re-reads the CURRENT remote record, preserves
    ``protected_blocks`` from it over the local copy (``records.merge_preserving_foreign``), writes
    the merge back to ``state_dir`` (so the on-disk and pushed copies match), then uploads it.
    Returns the number of source files made durable. A merge that leaves the remote unchanged
    counts: the records are already there, and callers use the count as proof of that.

    Fail-safe: if a source's remote record exists but cannot be re-read (transient backend error),
    that source is SKIPPED — never push a possibly-stale whole record over a sibling's newer one.
    The owned artifact is re-pushed next run; because artifacts are content-addressed, the re-credit
    is cheap (review/12 §H6 recovery note). No-op for backends without sync support.

    ``protected_blocks`` empty (a full/unknown lane that owns every artifact) degrades to a plain
    per-source push that still preserves remote-only uids — never less safe than the legacy push.

    ``owned_uids`` (review/18 §3.2): for a per-episode-sharded transcribe run, ``{source: uids}``
    restricting which uids this push may write an artifact block for, so sibling shards on one
    source never regress each other's fresh transcripts. ``None`` (audio/align/source-atomic/full
    run) owns every uid in ``local`` — byte-for-byte the prior behavior.

    ``agenda_link_baseline`` (audio lane only), ``{source: {uid: {link_key: value}}}``: each uid's
    own ``RESET_GUARDED_AGENDA_LINK_KEYS`` values as pulled at the start of this run, before any
    stage touched them. Lets ``merge_preserving_foreign`` tell "this run's local value is a stale
    carry-over" apart from "this run actually (re)derived it", so a concurrent agenda/chapter
    maintenance reset's tombstone landing mid-run is never resurrected — see its docstring.

    With :func:`record_updates_enabled`, what the merge changed is stored as a small update file
    instead of a new copy of the whole source (review/80). ``compact=False`` never stores a whole
    copy of an existing source: for workers whose uploads are billed. ``base_cache_dir`` is the
    state directory whose downloaded bases may be reused, by default ``state_dir``."""
    from citypods.records import (
        load_records,
        merge_preserving_foreign,
        records_path,
        save_records,
    )

    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    if maintenance_lease is not None:
        # Chapter reset and chapter-lane writes share one CAS-backed mutex. Check it after all
        # local work is complete and immediately before the remote-preserving merge begins.
        maintenance_lease.assert_held()
    state_dir = Path(state_dir)
    protected = frozenset(protected_blocks)
    emit = log or (lambda msg: print(msg, flush=True))

    def _merge(sk: str, remote: dict, local: dict) -> dict:
        return merge_preserving_foreign(
            remote,
            local,
            protected,
            lane=lane,
            owned_uids=owned_uids.get(sk) if owned_uids is not None else None,
            agenda_link_baseline=(
                agenda_link_baseline.get(sk) if agenda_link_baseline is not None else None
            ),
        )

    def _diagnose(sk: str, remote: dict, local: dict, merged: dict) -> None:
        # DIAGNOSTIC (agenda-extraction storage-recall investigation -- see the matching
        # checkpoints in run.py's persist_source and stages.py's _store_document/AgendaTextStage):
        # whether a fresh links[*_artifact_key] mutation survives the merge. Bounded to artifact
        # keys the remote does not hold. Remove once root-caused.
        for uid, local_rec in local.items():
            remote_links = (remote.get(uid) or {}).get("links") or {}
            added = {
                k: v
                for k, v in (local_rec.get("links") or {}).items()
                if k.endswith("_artifact_key") and remote_links.get(k) != v
            }
            if added:
                merged_links = (merged.get(uid) or {}).get("links") or {}
                actual = {k: merged_links.get(k) for k in added}
                emit(
                    f"[push_records_merged] checkpoint=merged-pre-push source={sk} uid={uid} "
                    f"expected={added} actual={actual} match={actual == added}"
                )

    cache = record_updates.BaseCache(base_cache_dir or state_dir)

    def _read_and_merge(sk: str) -> tuple[record_updates.RemoteRecords, dict]:
        """The stored records and what they become with this run's. Any failure is transient."""
        try:
            remote = record_updates.read_remote(storage, sk, cache=cache)
            local = _without_pruned(storage, sk, remote.records, load_records(state_dir, sk))
        except TransientStateSyncError:
            raise
        except Exception as exc:  # noqa: BLE001 — any backend error → never push over the unknown
            raise TransientStateSyncError(f"remote read failed for source {sk}: {exc}") from exc
        merged = _merge(sk, remote.records, local)
        if merged != remote.records:
            _diagnose(sk, remote.records, local, merged)
        return remote, merged

    def _keep_local(sk: str, merged: dict, seq: int) -> None:
        # Keep the on-disk copy equal to what is durable, and stop re-queuing this file.
        save_records(state_dir, sk, merged)
        if seq:
            _note_record_seqs(state_dir, {sk: seq})
        record_path = records_path(state_dir, sk)
        _mark_source_file_clean(
            state_dir,
            f"sources/{sk}/episodes.json",
            record_path,
            uploaded_digest=_digest(record_path) if record_path.is_file() else None,
        )

    def _push_one(sk: str) -> int:
        try:
            # Most pushes change nothing (88% of record uploads in the week before this check were
            # byte-identical to the stored version). A write that adds nothing cannot be what
            # preserves anyone's work, so it needs neither the lock nor an upload.
            remote, merged = _read_and_merge(sk)
            # With updates switched off again, a save folds the stored ones into the base even when
            # it changes nothing else: older code reads only the base.
            fold = compact and bool(remote.pending) and not record_updates_enabled()
            if remote.exists and merged == remote.records and not fold:
                _keep_local(sk, merged, remote.last_seq)
                return 1
            with record_write_lock(storage, sk, log=emit) as assert_held:
                # Read again only if someone wrote since: the first read is still current otherwise.
                try:
                    current = record_updates.stored_version(storage, sk)
                except Exception as exc:  # noqa: BLE001 — unknown is not unchanged
                    raise TransientStateSyncError(f"cannot check source {sk}: {exc}") from exc
                if current != remote.version:
                    del remote, merged
                    remote, merged = _read_and_merge(sk)
                seq = _store(sk, remote, merged, assert_held)
            del remote
            _keep_local(sk, merged, seq)
            return 1
        except TransientStateSyncError as exc:
            if raise_on_transient:
                raise
            emit(f"state: WARNING {exc}; skipping push for source {sk}")
            return 0

    def _store(sk: str, remote: record_updates.RemoteRecords, merged: dict, assert_held) -> int:
        """Store the merge and return the last update number it includes."""

        def _still_held() -> None:
            assert_held()
            if maintenance_lease is not None:
                maintenance_lease.assert_held()  # it may have lapsed while this waited

        if remote.exists and record_updates_enabled():
            change = record_updates.diff(remote.records, merged)
            if not change:
                return remote.last_seq
            data = record_updates.encode_update(change, lane=lane)
            if not (compact and record_updates.should_compact(remote, len(data))):
                _still_held()
                record_updates.put_update(storage, sk, remote.last_seq + 1, data)
                emit(
                    f"state: stored update {remote.last_seq + 1} for source {sk} "
                    f"records={len(change.get('in', {})) + len(change.get('set', {}))} "
                    f"bytes={len(data)}"
                )
                return remote.last_seq + 1
        payload = record_updates.base_bytes(merged, remote.last_seq)
        _still_held()
        record_updates.put_base_bytes(storage, sk, payload)
        emit(f"state: stored base for source {sk} through={remote.last_seq} bytes={len(payload)}")
        record_updates.delete_spent_updates(storage, remote.listed, remote.last_seq, log=emit)
        return remote.last_seq

    dirty_source_keys = _select_dirty_source_keys(state_dir, source_keys, "episodes.json")
    if not dirty_source_keys:
        return 0

    workers = min(_MERGE_PUSH_MAX_WORKERS, len(dirty_source_keys))
    try:
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                return sum(pool.map(_push_one, dirty_source_keys))
        return _push_one(dirty_source_keys[0])
    finally:
        gc.collect()


def _fetch_remote_membership(storage, city_slug: str):
    """Read one remote membership ledger; ``{}`` means absent, ``None`` means unreadable."""
    from citypods.membership import MembershipStore

    key = f"{STATE_PREFIX}/membership/{city_slug}.json"
    try:
        present = any(name == key for name, _ in storage.list_objects(key))
    except Exception:  # noqa: BLE001 — let the caller skip rather than clobber
        return None
    if not present:
        return MembershipStore(city=city_slug, claims=[])
    with tempfile.TemporaryDirectory() as td:
        dest = Path(td) / "membership.json"
        if not storage.get_file(key, dest):
            return None
        try:
            return MembershipStore.from_dict(json.loads(dest.read_text()))
        except (OSError, ValueError, TypeError):
            return None


def push_membership_merged(storage, state_dir: Path, *, log=None) -> int:
    """Union local membership claims with the remote ledger and upload under a write lock.

    Concurrent scoped shards may each add claims for the same city.  Merging the remote claims
    before uploading keeps every producer's claims; the per-city lease serializes the upload.
    """
    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    state_dir = Path(state_dir)
    membership_dir = state_dir / "membership"
    if not membership_dir.is_dir():
        return 0
    from citypods.membership import membership_path, merge_membership_claims

    paths = sorted(path for path in membership_dir.glob("*.json") if path.is_file())
    if not paths:
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    pushed = 0
    for path in paths:
        slug = path.stem
        rel = f"membership/{slug}.json"
        try:
            with record_write_lock(storage, f"membership/{slug}", log=emit) as assert_held:
                remote = _fetch_remote_membership(storage, slug)
                if remote is None:
                    emit(
                        f"state: WARNING remote membership ledger for {slug} unreadable; "
                        "skipping push"
                    )
                    continue
                merge_membership_claims(state_dir, slug, remote.claims)
                assert_held()
                storage.put_file(
                    f"{STATE_PREFIX}/{rel}",
                    membership_path(state_dir, slug),
                    "application/json",
                )
                publish_manifest_entries(storage, state_dir, [rel], log=emit)
                pushed += 1
        except TransientStateSyncError as exc:
            emit(f"state: WARNING {exc}; skipping membership push")
        except (OSError, ValueError) as exc:
            emit(f"state: WARNING membership ledger for {slug} unreadable; skipping push: {exc}")
    return pushed


def _select_dirty_source_keys(state_dir: Path, source_keys, filename: str) -> list[str]:
    """Return sorted source keys whose ``sources/<sk>/<filename>`` needs a remote merge push."""
    keys = sorted(set(source_keys))
    if not keys:
        return []

    journal_path = state_dir / DIRTY_JOURNAL_NAME
    dirty_journal = None
    if journal_path.exists():
        try:
            dirty_journal = _read_journal(journal_path, state_dir, label="dirty")
        except (OSError, ValueError, TypeError):
            dirty_journal = None

    local_manifest = _read_local_manifest(state_dir)
    manifest_objects = local_manifest.get("objects", {})

    def _is_dirty(sk: str) -> bool:
        rel = f"sources/{sk}/{filename}"
        rec_file = state_dir / "sources" / sk / filename
        if not rec_file.is_file():
            return False
        if dirty_journal is not None and rel in dirty_journal:
            return True
        if local_manifest and manifest_objects:
            entry = manifest_objects.get(rel)
            if entry is None:
                return True
            return _digest(rec_file) != str(entry.get("digest", ""))
        if dirty_journal is not None:
            return False
        return True

    return [sk for sk in keys if _is_dirty(sk)]


def unsaved_record_sources(state_dir: Path, source_keys) -> list[str]:
    """Sources whose local records are not known to be in durable storage.

    :func:`push_records_merged` neither pushes nor counts an unchanged file, so its count alone
    cannot tell "nothing to write" from "the write failed". A missing file counts as unsaved.
    """
    keys = sorted(set(source_keys))
    dirty = set(_select_dirty_source_keys(Path(state_dir), keys, "episodes.json"))
    return [
        sk
        for sk in keys
        if sk in dirty or not (Path(state_dir) / "sources" / sk / "episodes.json").is_file()
    ]


def _mark_source_file_clean(
    state_dir: Path, rel: str, file_path: Path, *, uploaded_digest: str | None = None
) -> None:
    """Update local manifest and clear dirty journal entry if file still matches uploaded bytes."""
    try:
        with _JOURNAL_LOCK:
            if not file_path.is_file():
                clear_state_dirty(state_dir, rel)
                return
            if uploaded_digest is not None and _digest(file_path) != uploaded_digest:
                return
            manifest_entry = _manifest_object(rel, file_path)
            cur_manifest = _read_local_manifest(state_dir)
            cur_manifest.setdefault("objects", {})[rel] = manifest_entry
            _write_local_manifest(state_dir, cur_manifest)
        clear_state_dirty(state_dir, rel)
    except Exception:
        pass


def push_calendar_records_merged(storage, state_dir: Path, source_keys, *, log=None) -> int:
    """Append-only, race-safe scoped push for ``sources/<key>/calendar.json``.

    Calendar metadata is not owned by an audio/transcript artifact lane, but a
    scoped run still refreshes its primary source and may discover additional
    companion rows. Re-read the remote catalog and union official links before
    upload so one lane cannot erase another lane's concurrently discovered
    history. Sources with no local calendar file are skipped. Exhausted transient remote
    reads defer only that source without uploading an unmerged local copy.
    """
    from citypods.records import (
        calendar_records_path,
        load_calendar_records,
        merge_calendar_records,
        save_calendar_records,
        serialize_calendar_records,
    )
    from citypods.storage.s3 import is_transient_storage_error

    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    state_dir = Path(state_dir)
    emit = log or (lambda msg: print(msg, flush=True))
    dirty_source_keys = _select_dirty_source_keys(state_dir, source_keys, "calendar.json")
    if not dirty_source_keys:
        return 0

    def _push_one(sk: str) -> int:
        local_path = calendar_records_path(state_dir, sk)
        if not local_path.is_file():
            return 0
        key = f"{STATE_PREFIX}/sources/{sk}/calendar.json"
        try:
            prefix = f"{STATE_PREFIX}/sources/{sk}/"
            present = any(k == key for k, _ in storage.list_objects(prefix))
        except Exception as exc:  # noqa: BLE001 — fail safe on backend listing failure
            emit(
                f"state: WARNING remote calendar read failed for source {sk}: {exc}; skipping push"
            )
            return 0
        remote = {}
        if present:
            with tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "calendar.json"
                try:
                    downloaded = storage.get_file(key, dest)
                except Exception as exc:
                    if not is_transient_storage_error(exc):
                        raise
                    emit(
                        f"state: WARNING transient calendar read failed for source {sk}: "
                        f"{exc}; skipping push"
                    )
                    return 0
                if not downloaded:
                    emit(
                        f"state: WARNING remote calendar for source {sk} unreadable; skipping push"
                    )
                    return 0
                try:
                    data = json.loads(dest.read_text())
                except (OSError, ValueError):
                    emit(f"state: WARNING remote calendar for source {sk} invalid; skipping push")
                    return 0
                raw = data.get("records", {}) if isinstance(data, dict) else {}
                if not isinstance(raw, dict):
                    emit(f"state: WARNING remote calendar for source {sk} invalid; skipping push")
                    return 0
                # Reuse the record-store parser by writing the validated envelope
                # to a tiny temporary state tree; it is the single compatibility
                # reader for calendar schema evolution.
                remote_dir = Path(td) / "state"
                remote_file = calendar_records_path(remote_dir, sk)
                remote_file.parent.mkdir(parents=True, exist_ok=True)
                remote_file.write_text(json.dumps(data))
                remote = load_calendar_records(remote_dir, sk)
        local = load_calendar_records(state_dir, sk)
        merged = merge_calendar_records(remote, local.values())
        merged_digest = hashlib.sha256(serialize_calendar_records(merged)).hexdigest()
        save_calendar_records(state_dir, sk, merged)
        if present and merged == remote:
            _mark_source_file_clean(
                state_dir,
                f"sources/{sk}/calendar.json",
                local_path,
                uploaded_digest=merged_digest,
            )
            return 0
        uploaded_digest = _digest(local_path) if local_path.is_file() else None
        storage.put_file(key, local_path, "application/json")
        _mark_source_file_clean(
            state_dir,
            f"sources/{sk}/calendar.json",
            local_path,
            uploaded_digest=uploaded_digest,
        )
        return 1

    workers = min(_MERGE_PUSH_MAX_WORKERS, len(dirty_source_keys))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return sum(pool.map(_push_one, dirty_source_keys))
    return _push_one(dirty_source_keys[0])


def _fetch_remote_json(storage, rel: str) -> dict | None:
    key = f"{STATE_PREFIX}/{rel}"
    present = any(k == key for k, _ in storage.list_objects(f"{STATE_PREFIX}/"))
    if not present:
        return {}
    with tempfile.TemporaryDirectory() as td:
        dest = Path(td) / Path(rel).name
        if not storage.get_file(key, dest):
            return None
        try:
            data = json.loads(dest.read_text())
        except (OSError, ValueError):
            return None
    return data if isinstance(data, dict) else {}


def push_refresh_state_merged(
    storage,
    state_dir: Path,
    *,
    owned_source_keys=None,
    rel_path: str = "source_refresh.json",
    log=None,
) -> int:
    """Merge-upload the per-source refresh ledger without scoped-shard clobbering.

    A source/shard run owns only the refresh entries for the sources it processed. Re-read the
    durable ledger, overlay those entries, and upload the merged snapshot. The unscoped path
    overlays every locally loaded entry, preserving the existing full-run behavior.
    """
    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    state_dir = Path(state_dir)
    local_path = state_dir / rel_path
    if not local_path.exists():
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    try:
        local_data = json.loads(local_path.read_text())
    except (OSError, ValueError) as exc:
        emit(f"state: WARNING local refresh ledger unreadable: {exc}; skipping push")
        return 0
    if not isinstance(local_data, dict):
        emit("state: WARNING local refresh ledger is not an object; skipping push")
        return 0
    try:
        remote_data = _fetch_remote_json(storage, rel_path)
    except Exception as exc:  # noqa: BLE001 — never clobber a durable ledger on read failure
        emit(f"state: WARNING remote refresh ledger read failed: {exc}; skipping push")
        return 0
    if remote_data is None:
        emit("state: WARNING remote refresh ledger unreadable; skipping push")
        return 0
    merged = dict(remote_data)
    owned = set(owned_source_keys) if owned_source_keys is not None else set(local_data)
    for key in owned:
        if key in local_data:
            merged[key] = local_data[key]
    local_path.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n")
    storage.put_file(f"{STATE_PREFIX}/{rel_path}", local_path, "application/json")
    return 1


def _normalize_asr_runtime_samples(samples: list[dict], *, max_samples: int) -> list[dict]:
    by_id: dict[str, tuple[int, dict]] = {}
    for idx, sample in enumerate(samples):
        transcribe_seconds = float(sample.get("transcribe_seconds", 0) or 0)
        recording_seconds = float(sample.get("recording_seconds", 0) or 0)
        if transcribe_seconds <= 0 or recording_seconds <= 0:
            continue
        finished_at = float(sample.get("finished_at", sample.get("ts", 0)) or 0)
        sample_id = str(sample.get("id") or sample.get("sample_id") or f"legacy-{idx}")
        by_id[sample_id] = (
            idx,
            {
                "id": sample_id,
                "finished_at": finished_at,
                "transcribe_seconds": transcribe_seconds,
                "recording_seconds": recording_seconds,
            },
        )
    ordered = [
        sample
        for _idx, sample in sorted(
            by_id.values(),
            key=lambda item: (float(item[1].get("finished_at", 0) or 0), item[0]),
        )
    ]
    return ordered[-max_samples:]


def push_asr_runtime_log_merged(
    storage,
    state_dir: Path,
    *,
    rel_path: str = "asr_runtime_log.json",
    max_samples: int = 100,
    log=None,
) -> int:
    """Merge-upload the shared ASR runtime telemetry log.

    Scoped ASR shards all update this single file, so a plain ``push_state`` would reintroduce a
    last-writer-wins shared-state race. This fetches the current remote log, unions samples by id,
    keeps the newest ``max_samples``, writes the merged file locally, and uploads it.
    """
    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    state_dir = Path(state_dir)
    local_path = state_dir / rel_path
    if not local_path.exists():
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    try:
        remote_data = _fetch_remote_json(storage, rel_path)
    except Exception as exc:  # noqa: BLE001 - listing/read errors must not clobber remote telemetry
        emit(f"state: WARNING remote ASR runtime log read failed: {exc}; skipping push")
        return 0
    if remote_data is None:
        emit("state: WARNING remote ASR runtime log unreadable; skipping push")
        return 0
    try:
        local_data = json.loads(local_path.read_text())
    except (OSError, ValueError) as exc:
        emit(f"state: WARNING local ASR runtime log unreadable: {exc}; skipping push")
        return 0
    samples = _normalize_asr_runtime_samples(
        list(remote_data.get("samples", [])) + list(local_data.get("samples", [])),
        max_samples=max_samples,
    )
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text(json.dumps({"version": 1, "samples": samples}, indent=2) + "\n")
    storage.put_file(f"{STATE_PREFIX}/{rel_path}", local_path, "application/json")
    return 1


def push_transcript_quality_log_merged(
    storage,
    state_dir: Path,
    *,
    rel_path: str = "transcript_quality_log.json",
    max_events: int = 200,
    log=None,
) -> int:
    """Merge-upload the shared H15 raw evaluation log.

    Unlike rollups, the raw log is intentionally capped. Merge by event id, keep the newest
    ``max_events``, and never let a transient remote read degrade into a last-writer-wins push.
    """
    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    state_dir = Path(state_dir)
    local_path = state_dir / rel_path
    if not local_path.exists():
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    try:
        remote_data = _fetch_remote_json(storage, rel_path)
    except Exception as exc:  # noqa: BLE001
        emit(f"state: WARNING remote transcript-quality log read failed: {exc}; skipping push")
        return 0
    if remote_data is None:
        emit("state: WARNING remote transcript-quality log unreadable; skipping push")
        return 0
    try:
        local_data = json.loads(local_path.read_text())
    except (OSError, ValueError) as exc:
        emit(f"state: WARNING local transcript-quality log unreadable: {exc}; skipping push")
        return 0
    from citypods.transcript_quality import _normalize_events

    events = _normalize_events(
        list(remote_data.get("events", [])) + list(local_data.get("events", [])),
        max_events=max_events,
    )
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text(json.dumps({"version": 1, "events": events}, indent=2) + "\n")
    storage.put_file(f"{STATE_PREFIX}/{rel_path}", local_path, "application/json")
    return 1


def push_calibration_trend_merged(
    storage,
    state_dir: Path,
    *,
    rel_path: str = "transcript_quality_calibration_trend.json",
    max_entries: int = 52,
    log=None,
) -> int:
    """Merge-upload the H15 Layer 3 calibration trend log.

    Like the raw evaluation log, this is intentionally capped — merge by run_at, keep the
    newest ``max_entries``, and never let a transient remote read degrade into a
    last-writer-wins push.
    """
    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    state_dir = Path(state_dir)
    local_path = state_dir / rel_path
    if not local_path.exists():
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    try:
        remote_data = _fetch_remote_json(storage, rel_path)
    except Exception as exc:  # noqa: BLE001
        emit(f"state: WARNING remote calibration trend read failed: {exc}; skipping push")
        return 0
    if remote_data is None:
        emit("state: WARNING remote calibration trend unreadable; skipping push")
        return 0
    try:
        local_data = json.loads(local_path.read_text())
    except (OSError, ValueError) as exc:
        emit(f"state: WARNING local calibration trend unreadable: {exc}; skipping push")
        return 0
    by_run_at: dict[str, dict] = {}
    for entry in list(remote_data.get("runs", [])) + list(local_data.get("runs", [])):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("run_at") or "")
        if key:
            by_run_at[key] = entry
    runs = [by_run_at[key] for key in sorted(by_run_at)][-max_entries:]
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text(json.dumps({"version": 1, "runs": runs}, indent=2) + "\n")
    storage.put_file(f"{STATE_PREFIX}/{rel_path}", local_path, "application/json")
    return 1


def push_transcript_quality_rollups_merged(
    storage,
    state_dir: Path,
    *,
    rel_path: str = "transcript_quality_rollups.json",
    log=None,
) -> int:
    """Merge-upload the stable H15 body/source rollups.

    Rollups are not pruned: rows merge by ``(source_key, body_key)`` and evidence merges by
    ``sample_id``, preserving the durable one-row-per-body/source ledger used for routing.
    """
    if not _supported(storage) or not hasattr(storage, "put_file"):
        return 0
    state_dir = Path(state_dir)
    local_path = state_dir / rel_path
    if not local_path.exists():
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    try:
        remote_data = _fetch_remote_json(storage, rel_path)
    except Exception as exc:  # noqa: BLE001
        emit(f"state: WARNING remote transcript-quality rollups read failed: {exc}; skipping push")
        return 0
    if remote_data is None:
        emit("state: WARNING remote transcript-quality rollups unreadable; skipping push")
        return 0
    try:
        local_data = json.loads(local_path.read_text())
    except (OSError, ValueError) as exc:
        emit(f"state: WARNING local transcript-quality rollups unreadable: {exc}; skipping push")
        return 0
    from citypods.transcript_quality import _normalize_rollups

    rows = _normalize_rollups(list(remote_data.get("rows", [])) + list(local_data.get("rows", [])))
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text(json.dumps({"version": 1, "rows": rows}, indent=2) + "\n")
    storage.put_file(f"{STATE_PREFIX}/{rel_path}", local_path, "application/json")
    return 1


def reconcile_state(
    storage,
    state_dir: Path,
    *,
    min_age_days: float = RECONCILE_MIN_AGE_DAYS,
    full_run: bool = True,
    log=None,
) -> int:
    """Delete remote ``state/`` objects that no longer have a local counterpart (age-guarded).

    ``push_state`` only ever *uploads*. When a city's ``source`` is edited its ``source_key``
    changes (see ``records.source_key``), so the old ``state/sources/<old_key>/episodes.json``
    would otherwise linger in the bucket forever — growing without bound and, via
    ``referenced_audio_keys``, pinning now-orphaned audio so ``gc_audio`` can't reclaim it.
    Run after ``push_state`` to sweep those stale records. Returns the number deleted. No-op
    for backends without ``list_objects``/``delete``.

    Only safe on a **full, unsharded run** (``full_run=True``, the default): it reaps *every*
    remote object lacking a local counterpart, so a source-sharded ``audio``/``asr`` job — which
    pulls the whole prefix for render context but owns only a subset of sources — would delete its
    siblings' records. ``full_run=False`` (a shard) makes it a no-op; the periodic full enrich run
    does the sweep (H6b)."""
    if not full_run:
        return 0
    if not _supported(storage) or not hasattr(storage, "delete"):
        return 0
    emit = log or (lambda msg: print(msg, flush=True))
    state_dir = Path(state_dir)
    cutoff = datetime.now(UTC) - timedelta(days=min_age_days)
    emit("state: reconciling remote state (listing objects)")
    deleted = 0
    for key, last_modified in storage.list_objects(f"{STATE_PREFIX}/"):
        rel = key[len(STATE_PREFIX) + 1 :]
        if not rel or Path(rel).suffix not in _SUFFIXES:
            continue  # only manage the JSON snapshot push_state writes
        if _is_cas_managed(storage, key):
            continue  # CAS-managed on R2; never bulk-reconcile/delete
        if rel in PRIVATE_STATE_PATHS:
            continue  # only the migration removes these, after verifying the private copy
        if (state_dir / rel).exists():
            continue  # still has a local counterpart — canonical, keep it
        if last_modified is not None and last_modified > cutoff:
            continue  # too young to be safely reaped (just-written, not yet local)
        emit(f"state: reclaiming stale {key}")
        storage.delete(key)
        deleted += 1
    return deleted
