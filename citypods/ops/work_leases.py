"""Stage-2 pull-based work-lease ledger (H17 / review/18 §4).

Per-item compare-and-swap objects on R2 — ``work-leases/<source_key>/<uid>.json`` — that let
heterogeneous workers **competitively claim** transcribe work from a shared ledger instead of being
handed a static ``--shard K/N`` slice. This is the work-distribution half of H14: a worker is a
*puller* (read the discovery index → CAS-claim → infer → durable commit → release/reap), and the
claim is the ownership token the §3.2 owned-block merge commits against. In-Actions matrix shards
keep using the Stage-1 static plan for now (review/18 §6); this substrate exists so external workers
(H14b/H14c) build against the **fixed contract** from their first version, with no later inversion.

Per-item objects give **independent ETags**, so concurrent claims of *different* uids never
contend — the explicit mitigation for the CAS retry-storm a single monolithic ``work.json`` under
CAS would cause (review/17 §6; review/18 §4.1).

**Cost discipline** (review/18 §4.6) keeps per-item granularity at ≈1 R2 Class-A op per *completed*
transcript:

1. **Never list the R2 lease prefix.** Discover candidate uids from the B2 discovery index
   (``work.json``) and **derive** each lease key. Listing is itself a Class-A op on R2.
2. **Read-before-claim + per-worker scan offset.** GET the lease (cheap Class-B) and ``put_cas``
   only when it looks claimable; start scanning at a worker-specific offset so N workers target N
   different items first → ≈1 Class-A per *claimed* item, not per *attempt*.
3. **Infer completion.** The content-addressed transcript artifact + the free B2 record write ARE
   the durable completion signal, but **only the record decides**: the record is the product
   surface, the discovery manifest is rebuilt from it, and a worker therefore settles ``done`` once
   its record push has landed (:func:`release`). A lease is never settled ``done`` from a visible
   artifact while the manifest still queues the item — an artifact the records don't reference is a
   run whose record half never landed, which is exactly the second-state drift that left 1,167
   episodes blocked behind terminal ``done`` leases in 2026-12. ``claim(adopt_terminal=True)`` is
   the converse of the same rule: a queued candidate outranks a stale ``done`` lease.
4. **Generous TTL.** Renew is the exception (only long-audio jobs renew mid-inference, §5).

**Frozen vs. not, precisely.** :func:`claim` / :func:`renew` / :func:`release` / :func:`reap` and
the R2 key layout are the frozen §4.2 contract — every worker (in-Actions or external) must use
these and only these to win/hold/release an item. :func:`run_claim_loop` is a reference
*orchestration* around that contract, not part of the frozen surface itself: it is missing
external-budget gating, lease renewal for long jobs, and retry — all of which
``citypods.compute.external_worker`` (the H14b Modal worker) needed and built directly on the
primitives instead. **Read `run_claim_loop`'s docstring before reusing it for a new worker class**,
especially the note on review/18 §6 step 4 (migrating in-Actions shards from the static plan to
this claim loop) — that migration is the moment to fold renewal/retry into one shared loop instead
of writing a third one.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time as _time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, TypeVar

LEASE_PREFIX = "work-leases"
LEASE_SCHEMA_VERSION = 1

# --- Active-lease index (GH#1018) ---------------------------------------------------------------
# A fixed set of small CAS-managed "bucket" objects tracking which (source_key, uid) pairs are
# currently claimed. Reaping via this index costs O(active leases + bucket count) instead of the
# O(backlog) candidate-probe reap() below, which GETs every possible lease key even when almost none
# are ever claimed. See reap_indexed()'s docstring for the full design.
INDEX_PREFIX = "work-leases-index"
INDEX_SCHEMA_VERSION = 1
INDEX_BUCKET_COUNT = 64

T = TypeVar("T")

# Claimable states: a fresh/abandoned item. ``leased`` is claimable only once expired; ``done`` and
# ``failed`` are terminal for the *same pipeline recipe*. ``claim()`` reopens a terminal lease when
# the caller supplies a different non-empty recipe version, which lets an artifact-version bump
# backfill its queued manifest entries without an operator sweep.
LeaseState = Literal["queued", "leased", "done", "failed"]
_LEASE_STATES: frozenset[str] = frozenset(("queued", "leased", "done", "failed"))
# A held lease may only be settled to a terminal state — releasing to ``queued``/``leased`` would
# write a non-terminal object (e.g. ``leased`` with no expiry) that can wedge the item forever.
TerminalLeaseState = Literal["done", "failed"]


# Work classes whose leases live in their own ledger namespace. The ledger treats ``source_key`` as
# an opaque path component, so a class gets its own namespace by qualifying the source key rather
# than by changing the frozen claim/renew/release/reap functions. Transcript classes keep the bare
# key
# (the original layout). Why: ``reap`` decides completion through caller callbacks
# (``artifact_present`` / ``manifest_pending``) that understand one class, and a diarize claim that
# shared a transcript lease would block, and be settled by, the transcription of the same episode
# (review/76 §6.2).
_NAMESPACED_CLASSES = {"transcript-diarize": "diarize"}


def lease_source_key(source_key: str, work_class: str = "") -> str:
    """The ledger ``source_key`` to claim ``work_class`` under (bare for transcript classes)."""
    suffix = _NAMESPACED_CLASSES.get(work_class)
    return f"{source_key}@{suffix}" if suffix else source_key


def split_lease_source_key(ledger_key: str) -> tuple[str, str]:
    """Inverse of :func:`lease_source_key`: ``(source_key, work_class)`` ('' for the bare key)."""
    base, sep, suffix = ledger_key.rpartition("@")
    for work_class, name in _NAMESPACED_CLASSES.items():
        if sep and suffix == name:
            return base, work_class
    return ledger_key, ""


def lease_key(source_key: str, uid: str) -> str:
    """Deterministic per-item key, derived (never listed) from the discovery index."""
    return f"{LEASE_PREFIX}/{source_key}/{uid}.json"


def _entry_id(source_key: str, uid: str) -> str:
    """The active-index's entry key for ``(source_key, uid)`` — one string, so bucket JSON stays a
    flat ``{entry_id: {"source_key", "uid", "lease_expiry"}}`` map instead of a nested structure."""
    return f"{source_key}|{uid}"


def index_bucket_for(source_key: str, uid: str, bucket_count: int = INDEX_BUCKET_COUNT) -> int:
    """Stable bucket assignment for an item, independent of claim order (same hash family as
    :func:`scan_offset` — sha1 of the derived key, not the raw strings, so bucket boundaries don't
    shift if ``source_key``/``uid`` happen to share a prefix)."""
    if bucket_count <= 0:
        return 0
    # Bucket assignment only, not security: usedforsecurity=False says so (and CodeQL's
    # py/weak-sensitive-data-hashing then does not treat the episode id as a secret).
    digest = hashlib.sha1(lease_key(source_key, uid).encode(), usedforsecurity=False).hexdigest()
    return int(digest, 16) % bucket_count


def index_bucket_key(n: int) -> str:
    return f"{INDEX_PREFIX}/bucket-{n:04d}.json"


def integrity_partition_for(now: datetime) -> int:
    """A per-run rotating partition selector for :func:`reap_indexed`'s integrity sweep.

    Minute-granularity (not ``now.toordinal()``, which only advances once a day — with
    ``INDEX_BUCKET_COUNT`` buckets that stretched full-keyspace recovery to ~64 *days*, not the
    documented ~64 *runs*, since every reconcile on the same UTC day picked the identical slice).
    Reconcile realistically fires at most a few times a minute, so this is effectively one
    partition per run and gets worst-case full coverage down to ``INDEX_BUCKET_COUNT`` minutes."""
    return int(now.timestamp() // 60)


def _load_index_bucket(storage, n: int) -> tuple[dict[str, dict], str | None]:
    """Read one bucket's entries + ETag. Absent or corrupt → ``({}, etag)`` (corrupt keeps the ETag
    so the next CAS write cleanly replaces it, same convention as :func:`read_lease`)."""
    got = storage.get_bytes(index_bucket_key(n))
    if got is None:
        return {}, None
    data, etag = got
    try:
        parsed = json.loads(data)
        entries = parsed.get("entries") if isinstance(parsed, dict) else None
        return (entries if isinstance(entries, dict) else {}), etag
    except (AttributeError, TypeError, ValueError):
        return {}, etag


def _serialize_index_bucket(entries: dict[str, dict]) -> bytes:
    body = {"schema_version": INDEX_SCHEMA_VERSION, "entries": entries}
    return (json.dumps(body, indent=2, sort_keys=True) + "\n").encode()


def _mutate_index_bucket(
    storage,
    n: int,
    mutate: Callable[[dict[str, dict]], None],
    *,
    max_attempts: int = 8,
    base_sleep: float = 0.05,
    max_sleep: float = 1.0,
    sleep=_time.sleep,
    rng: random.Random | None = None,
) -> None:
    """CAS read-modify-write of index bucket ``n`` (same retry shape as
    ``compute.budget.mutate_budget``, including its randomized jitter — a fixed 64-bucket keyspace
    means siblings collide on the same bucket far more often than on the single budget object, so
    deterministic per-attempt backoff would just retry them in lockstep): load the freshest entries
    + ETag, apply ``mutate`` in place, write back conditionally, and retry with backoff on a losing
    race so a sibling worker's concurrent add/remove in the same bucket is never silently dropped.
    Best-effort by design (the lease object, not the index, is claim authority — GH#1018 acceptance
    criterion 7): a caller that exhausts ``max_attempts`` should log and continue rather than fail
    the lease operation itself.
    """
    from citypods.storage import CASConflict

    rng = rng or random
    last: CASConflict | None = None
    for attempt in range(max_attempts):
        entries, etag = _load_index_bucket(storage, n)
        mutate(entries)
        body = _serialize_index_bucket(entries)
        try:
            if etag is None:
                storage.put_cas(index_bucket_key(n), body, "application/json", if_none_match="*")
            else:
                storage.put_cas(index_bucket_key(n), body, "application/json", if_match=etag)
            return
        except CASConflict as exc:
            last = exc
            if attempt < max_attempts - 1:  # no point sleeping before the final raise
                sleep(min(base_sleep * 2**attempt, max_sleep) * (0.5 + rng.random()))
    assert last is not None
    raise last


def _index_upsert(
    storage,
    source_key: str,
    uid: str,
    *,
    lease_expiry: datetime | None,
    bucket_count: int = INDEX_BUCKET_COUNT,
) -> None:
    """Add/refresh this item's active-index entry (claim/renew). Best-effort: a failure here must
    never fail the caller's claim/renew — it only makes this item invisible to the *indexed* reap
    until the next integrity sweep finds it (acceptance criterion 7)."""
    n = index_bucket_for(source_key, uid, bucket_count)

    def _mutate(entries: dict[str, dict]) -> None:
        entries[_entry_id(source_key, uid)] = {
            "source_key": source_key,
            "uid": uid,
            "lease_expiry": _iso(lease_expiry),
        }

    try:
        _mutate_index_bucket(storage, n, _mutate)
    except Exception as exc:  # noqa: BLE001 — index maintenance is best-effort
        print(f"[work-leases] active-index upsert failed for {source_key}/{uid}: {exc}", flush=True)


def _index_remove(
    storage,
    source_key: str,
    uid: str,
    *,
    bucket_count: int = INDEX_BUCKET_COUNT,
) -> None:
    """Drop this item's active-index entry (release/abandon settled it to a non-``leased`` state).
    Best-effort, same rationale as :func:`_index_upsert`."""
    n = index_bucket_for(source_key, uid, bucket_count)
    entry_id = _entry_id(source_key, uid)

    def _mutate(entries: dict[str, dict]) -> None:
        entries.pop(entry_id, None)

    try:
        _mutate_index_bucket(storage, n, _mutate)
    except Exception as exc:  # noqa: BLE001 — index maintenance is best-effort
        print(f"[work-leases] active-index remove failed for {source_key}/{uid}: {exc}", flush=True)


def _drop_index_entries(storage, n: int, entry_ids: Sequence[str]) -> None:
    """Remove several entries from bucket ``n`` in a single CAS write — used by
    :func:`reap_indexed` to prune every settled/drifted item found in one bucket at once instead of
    one write per item. Best-effort, same rationale as :func:`_index_upsert`."""

    def _mutate(entries: dict[str, dict]) -> None:
        for entry_id in entry_ids:
            entries.pop(entry_id, None)

    try:
        _mutate_index_bucket(storage, n, _mutate)
    except Exception as exc:  # noqa: BLE001 — index maintenance is best-effort
        print(f"[work-leases] active-index bucket {n} prune failed: {exc}", flush=True)


# --- Terminal suppression snapshot (R2B-02) -----------------------------------------------------
# ``claim()`` refuses a terminal ``failed`` lease at the same recipe for the price of a Class-B GET,
# so a discovery queue that still lists finished attempts retires a worker's scan budget without
# ever attempting work: review/r2-class-b-usage-audit-2026-10-18.md measured 8,824 terminal lease
# states among 12,750 pending ASR entries (R2B-02). This is the **derived** snapshot that audit
# asked for, sharded exactly like the active-lease index and keyed by pipeline version, so a recipe
# bump starts an empty snapshot and a new recipe can never be hidden behind entries written for an
# older one.
#
# **``failed`` only.** A ``done`` entry was the *record-drift* case (an artifact settled as done
# while the records still queued the item), so scans stopped reading ``done`` entries and no writer
# creates one any more: such an entry is retired on read and pruned by its bucket's next write (see
# :func:`_suppression_expired`). Suppression now covers exactly one thing — a completed *attempt*
# that a normal sweep must not retry.
#
# It is deliberately NOT claim authority (R2B-02: "do not cache lease authority"): an entry is
# written only *after* an authoritative read shows a lease terminal, it only lets a scan skip a
# probe that read would have refused, and the GET/CAS before a real claim is untouched. Both sides
# stay small and failure-tolerant:
#   * reading is a pure scan of ``SUPPRESSION_BUCKET_COUNT`` buckets — no lease reads, no writes,
#     no repair work — and an absent, unreadable or corrupt bucket simply yields no suppression
#     (the pre-R2B-02 cost, never lost work);
#   * entries are deleted when an operator requeues a lease, ignored once older than
#     ``SUPPRESSION_TTL_DAYS``, and those aged peers are dropped by the next write of their bucket,
#     so the snapshot stays bounded without a repair sweep.
SUPPRESSION_PREFIX = "work-suppression"
SUPPRESSION_SCHEMA_VERSION = 1
SUPPRESSION_BUCKET_COUNT = INDEX_BUCKET_COUNT
# Bounded expiry, short on purpose: lapsing costs exactly one refused probe (that refusal
# re-suppresses the item immediately), so a short window caps how long any drift could hide work at
# negligible cost.
SUPPRESSION_TTL_DAYS = 7


def suppression_tag(pipeline_version: str) -> str:
    """Key-safe form of a pipeline version (``provider-align:3`` → ``provider-align-3``)."""
    tag = re.sub(r"[^A-Za-z0-9._-]+", "-", pipeline_version).strip("-._")
    return tag or "unversioned"


def suppression_bucket_key(pipeline_version: str, n: int) -> str:
    return f"{SUPPRESSION_PREFIX}/{suppression_tag(pipeline_version)}/bucket-{n:04d}.json"


def _load_suppression_bucket(
    storage, pipeline_version: str, n: int
) -> tuple[dict[str, dict], str | None]:
    """One bucket's entries + ETag. Absent or corrupt → ``({}, etag)`` (corrupt keeps the ETag so
    the next CAS write cleanly replaces it, same convention as :func:`read_lease`)."""
    got = storage.get_bytes(suppression_bucket_key(pipeline_version, n))
    if got is None:
        return {}, None
    data, etag = got
    try:
        parsed = json.loads(data)
        entries = parsed.get("entries") if isinstance(parsed, dict) else None
        return (entries if isinstance(entries, dict) else {}), etag
    except (AttributeError, TypeError, ValueError):
        return {}, etag


def _serialize_suppression_bucket(entries: dict[str, dict]) -> bytes:
    body = {"schema_version": SUPPRESSION_SCHEMA_VERSION, "entries": entries}
    return (json.dumps(body, indent=2, sort_keys=True) + "\n").encode()


def _suppression_expired(meta, cutoff: datetime) -> bool:
    """True for an entry that must stop suppressing: aged out, malformed, or not ``failed``.

    ``done`` entries are retired here rather than merely ignored at the call site: the snapshot is
    ``failed``-only, so a ``done`` entry written by an older build must stop suppressing on the next
    read *and* be dropped by its bucket's next write (the compaction below uses this predicate), or
    it would linger for its full TTL as dead coordination data.
    """
    if not isinstance(meta, dict):
        return True
    settled = _parse_dt(meta.get("settled_at"))
    return str(meta.get("state", "")) != "failed" or settled is None or settled < cutoff


def _mutate_suppression_bucket(
    storage,
    pipeline_version: str,
    n: int,
    mutate: Callable[[dict[str, dict]], bool],
    *,
    only_if_changed: bool = False,
    max_attempts: int = 8,
) -> bool:
    """CAS read-modify-write of suppression bucket ``n``; ``mutate`` reports whether it changed
    anything (with ``only_if_changed``, a no-op skips the write entirely). Same retry/jitter shape
    as :func:`_mutate_index_bucket`, for the same reason: siblings collide on a shared bucket."""
    from citypods.storage import CASConflict

    last: CASConflict | None = None
    for attempt in range(max_attempts):
        entries, etag = _load_suppression_bucket(storage, pipeline_version, n)
        changed = mutate(entries)
        if only_if_changed and not changed:
            return False
        body = _serialize_suppression_bucket(entries)
        try:
            if etag is None:
                storage.put_cas(
                    suppression_bucket_key(pipeline_version, n),
                    body,
                    "application/json",
                    if_none_match="*",
                )
            else:
                storage.put_cas(
                    suppression_bucket_key(pipeline_version, n),
                    body,
                    "application/json",
                    if_match=etag,
                )
            return True
        except CASConflict as exc:
            last = exc
            if attempt < max_attempts - 1:  # no point sleeping before the final raise
                _time.sleep(min(0.05 * 2**attempt, 1.0) * (0.5 + random.random()))
    assert last is not None
    raise last


def suppress_settled(
    storage,
    pipeline_version: str,
    source_key: str,
    uid: str,
    state: TerminalLeaseState,
    *,
    now: datetime | None = None,
) -> None:
    """Record that ``(source_key, uid)`` settled ``failed`` at ``pipeline_version``, so a later
    discovery scan skips the probe the lease itself would refuse. Best-effort, like the index: a
    failure here only leaves the item being probed (and refused) exactly as before.

    A ``done`` settle writes nothing: the snapshot is ``failed``-only (a done verdict is the
    record's to make, and hiding it is what stranded finished-but-unrecorded episodes behind an
    operator requeue). Callers may pass any terminal state — the guard lives here so no writer can
    reintroduce a dead ``done`` entry.
    """
    if state != "failed":
        return
    if not pipeline_version:
        return  # a version-less entry could never be invalidated by a recipe bump
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=SUPPRESSION_TTL_DAYS)
    n = index_bucket_for(source_key, uid, SUPPRESSION_BUCKET_COUNT)
    entry_id = _entry_id(source_key, uid)

    def _mutate(entries: dict[str, dict]) -> bool:
        # Compaction rides the write that already touches this bucket rather than a sweep: a bucket
        # only ever grows through settles, so dropping the aged peers of the entry being written
        # keeps the snapshot bounded for free (no extra read, write, or scan-time work).
        for aged in [key for key, meta in entries.items() if _suppression_expired(meta, cutoff)]:
            del entries[aged]
        entries[entry_id] = {
            "source_key": source_key,
            "uid": uid,
            "state": state,
            "settled_at": _iso(now),
        }
        return True

    try:
        _mutate_suppression_bucket(storage, pipeline_version, n, _mutate)
    except Exception as exc:  # noqa: BLE001 — suppression maintenance is best-effort
        print(f"[work-leases] suppression add failed for {source_key}/{uid}: {exc}", flush=True)


def clear_suppressed(storage, pipeline_version: str, source_key: str, uid: str) -> bool:
    """Drop an item's suppression entry after an explicit reopen (operator requeue).

    Returns True when the entry is gone (including when there was none to drop) and False when the
    write could not land. The expiry window is the backstop, but an operator reopen surfaces the
    failure instead of silently leaving a just-reopened item suppressed until its entry ages out.
    """
    if not pipeline_version:
        return True
    n = index_bucket_for(source_key, uid, SUPPRESSION_BUCKET_COUNT)
    entry_id = _entry_id(source_key, uid)

    def _mutate(entries: dict[str, dict]) -> bool:
        return entries.pop(entry_id, None) is not None

    try:
        _mutate_suppression_bucket(storage, pipeline_version, n, _mutate, only_if_changed=True)
    except Exception as exc:  # noqa: BLE001 — suppression maintenance is best-effort
        print(f"[work-leases] suppression remove failed for {source_key}/{uid}: {exc}", flush=True)
        return False
    return True


def load_suppression(
    storage,
    pipeline_version: str,
    *,
    now: datetime | None = None,
    bucket_count: int = SUPPRESSION_BUCKET_COUNT,
    states: frozenset[str] | set[str] | None = None,
) -> set[tuple[str, str]]:
    """Return the ``(source_key, uid)`` pairs already settled terminally at ``pipeline_version``.

    A pure read: exactly ``bucket_count`` Class-B GETs, no lease reads, and no writes — a discovery
    scan pays one bounded, backlog-independent price instead of one refused probe per finished
    episode, and scanning never mutates coordination state. Entries older than
    ``SUPPRESSION_TTL_DAYS`` are ignored here and compacted by their bucket's next write.

    Fail-open by contract: no entry, an unreadable bucket, or an empty ``pipeline_version`` means
    the caller sees no suppression and probes exactly as it did before R2B-02.

    ``states`` restricts the answer to entries settled in those states. A discovery scan passes
    ``{"failed"}``: a failed entry is a completed attempt it should not re-probe, while a ``done``
    entry for an item the manifest still queues is the record-drift case the scan exists to
    *repair* — skipping it is what made the drift permanent and the requeue necessary.
    """
    if not pipeline_version or bucket_count <= 0:
        return set()
    cutoff = (now or datetime.now(UTC)) - timedelta(days=SUPPRESSION_TTL_DAYS)
    suppressed: set[tuple[str, str]] = set()
    for n in range(bucket_count):
        entries, _bucket_etag = _load_suppression_bucket(storage, pipeline_version, n)
        for meta in entries.values():
            if _suppression_expired(meta, cutoff):
                continue
            if states is not None and str(meta.get("state", "")) not in states:
                continue
            source_key, uid = str(meta.get("source_key", "")), str(meta.get("uid", ""))
            if source_key and uid:
                suppressed.add((source_key, uid))
    return suppressed


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _parse_dt(raw) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass
class WorkLease:
    """One item's competitive-claim state (review/18 §4.1)."""

    source_key: str
    uid: str
    state: LeaseState = "queued"
    owner: str = ""
    lease_expiry: datetime | None = None
    attempts: int = 0
    pipeline_version: str = ""
    updated_at: datetime | None = None

    def is_expired(self, now: datetime) -> bool:
        return self.lease_expiry is not None and self.lease_expiry <= now

    def is_claimable(self, now: datetime) -> bool:
        """Claimable when fresh (``queued``) or when a held lease has expired (a dead worker)."""
        return self.state == "queued" or (self.state == "leased" and self.is_expired(now))

    def to_dict(self) -> dict:
        return {
            "schema_version": LEASE_SCHEMA_VERSION,
            "source_key": self.source_key,
            "uid": self.uid,
            "state": self.state,
            "owner": self.owner,
            "lease_expiry": _iso(self.lease_expiry),
            "attempts": self.attempts,
            "pipeline_version": self.pipeline_version,
            "updated_at": _iso(self.updated_at),
        }

    @classmethod
    def from_dict(cls, data: dict) -> WorkLease:
        state = data.get("state", "queued")
        if state not in _LEASE_STATES:
            raise ValueError(f"invalid lease state {state!r}")
        return cls(
            source_key=str(data.get("source_key", "")),
            uid=str(data.get("uid", "")),
            state=state,
            owner=str(data.get("owner", "")),
            lease_expiry=_parse_dt(data.get("lease_expiry")),
            attempts=int(data.get("attempts", 0)),
            pipeline_version=str(data.get("pipeline_version", "")),
            updated_at=_parse_dt(data.get("updated_at")),
        )


def _serialize(lease: WorkLease) -> bytes:
    return (json.dumps(lease.to_dict(), indent=2, sort_keys=True) + "\n").encode()


def read_lease(storage, source_key: str, uid: str) -> tuple[WorkLease | None, str | None]:
    """Read a lease + its ETag (the read half of read-before-claim). ``(None, None)`` if absent."""
    got = storage.get_bytes(lease_key(source_key, uid))
    if got is None:
        return None, None
    data, etag = got
    try:
        parsed = json.loads(data)
        return WorkLease.from_dict(parsed if isinstance(parsed, dict) else {}), etag
    except (AttributeError, TypeError, ValueError):
        # Corrupt (bad JSON *or* valid JSON with a malformed schema) → treat as claimable, but keep
        # the ETag so the next CAS write cleanly replaces it rather than crashing the worker.
        return None, etag


def claim(
    storage,
    source_key: str,
    uid: str,
    *,
    owner: str,
    ttl_seconds: float,
    pipeline_version: str = "",
    now: datetime | None = None,
    update_index: bool = False,
    suppress_refusals: bool = False,
    adopt_terminal: bool = False,
) -> WorkLease | None:
    """Competitively claim ``uid`` for ``owner`` via CAS. Returns the held :class:`WorkLease`, or
    ``None`` when the item is not claimable (already leased+unexpired / terminal) or another worker
    won the race (CAS 412). Read-before-claim: a non-claimable item costs only a Class-B GET, not a
    failed Class-A write (review/18 §4.6).

    ``update_index`` opts into maintaining the GH#1018 active-lease index alongside the claim (an
    extra CAS write on the item's index bucket) so :func:`reap_indexed` can find it without probing
    the     whole backlog. Off by default: existing callers that don't sweep via the index keep the
    original ≈1-Class-A-per-claim cost unchanged.

    ``suppress_refusals`` records a same-recipe terminal ``failed`` refusal in the
    terminal-suppression snapshot (:func:`suppress_settled`, R2B-02). The refusal *is* the
    authoritative evidence that the attempt is finished, so this is how a population of terminal
    leases written before the snapshot existed becomes suppressed: the first scan pays those
    probes, every later scan skips them. A ``done`` refusal records nothing (the snapshot is
    ``failed``-only). Best-effort, and never on the success path.

    ``adopt_terminal`` is for a caller whose *own* queue still lists the item (the discovery
    manifest is rebuilt from the durable records, which are the product surface): there, a
    same-recipe ``done`` lease is stale evidence, not a refusal, and refusing it is what forced an
    operator requeue — the item then sits queued forever because adoption is the only cheap way to
    repair the record half and adoption runs inside a claimed run. The record wins, because a
    ``done`` lease is only ever written from a finished record *or* inferred from an artifact no
    record mentions. A ``failed`` lease is never adopted: that is a completed attempt, and
    reopening it is the operator's explicit :func:`requeue_failed` decision."""
    from citypods.storage import CASConflict

    now = now or datetime.now(UTC)
    existing, etag = read_lease(storage, source_key, uid)
    stale_terminal = (
        existing is not None
        and existing.state in {"done", "failed"}
        and bool(pipeline_version)
        and existing.pipeline_version != pipeline_version
    )
    adopt = (
        adopt_terminal
        and existing is not None
        and existing.state == "done"
        and bool(pipeline_version)
        and existing.pipeline_version == pipeline_version
    )
    if existing is not None and not stale_terminal and not adopt and not existing.is_claimable(now):
        if suppress_refusals and existing.state in {"done", "failed"} and existing.pipeline_version:
            # The read we just did is claim authority saying "finished at this recipe"; record it so
            # the next discovery scan skips this probe rather than repeating it every run.
            suppress_settled(
                storage, existing.pipeline_version, source_key, uid, existing.state, now=now
            )
        return None  # held + unexpired, or terminal — skip without spending a Class-A op
    held = WorkLease(
        source_key=source_key,
        uid=uid,
        state="leased",
        owner=owner,
        lease_expiry=now + timedelta(seconds=ttl_seconds),
        attempts=(existing.attempts if existing else 0) + 1,
        pipeline_version=pipeline_version,
        updated_at=now,
    )
    try:
        if etag is None:
            storage.put_cas(
                lease_key(source_key, uid), _serialize(held), "application/json", if_none_match="*"
            )
        else:
            storage.put_cas(
                lease_key(source_key, uid), _serialize(held), "application/json", if_match=etag
            )
    except CASConflict:
        return None  # a sibling claimed it first
    if update_index:
        _index_upsert(storage, source_key, uid, lease_expiry=held.lease_expiry)
    return held


def renew(
    storage,
    source_key: str,
    uid: str,
    *,
    owner: str,
    ttl_seconds: float,
    now: datetime | None = None,
    update_index: bool = False,
) -> WorkLease | None:
    """Extend our own held lease (long-running inference, §5). ``None`` if we no longer hold it
    (owner changed / not leased / reaped) or the CAS write lost.

    ``update_index`` refreshes this item's GH#1018 active-index entry (new expiry) alongside the
    renewal — see :func:`claim`'s docstring for the tradeoff."""
    from citypods.storage import CASConflict

    now = now or datetime.now(UTC)
    existing, etag = read_lease(storage, source_key, uid)
    # Once expired we no longer hold it — the reaper (or a re-claim) owns it now, so refuse to
    # extend dead work even if our owner string still matches the not-yet-reaped object.
    if (
        existing is None
        or etag is None
        or existing.owner != owner
        or existing.state != "leased"
        or existing.is_expired(now)
    ):
        return None
    existing.lease_expiry = now + timedelta(seconds=ttl_seconds)
    existing.updated_at = now
    try:
        storage.put_cas(
            lease_key(source_key, uid), _serialize(existing), "application/json", if_match=etag
        )
    except CASConflict:
        return None
    if update_index:
        _index_upsert(storage, source_key, uid, lease_expiry=existing.lease_expiry)
    return existing


def release(
    storage,
    source_key: str,
    uid: str,
    *,
    owner: str,
    state: TerminalLeaseState = "done",
    now: datetime | None = None,
    update_index: bool = False,
    suppress: bool = False,
) -> bool:
    """Settle our held lease to a terminal state (``done``/``failed``). Returns False if we don't
    hold it or the CAS write lost. Completion can also be *inferred* (review/18 §4.6 lever 3): the
    artifact + record are the durable signal, so the loop skips the ``done`` write and lets the
    reaper settle it — ``release`` is used for ``failed`` (so a poison item isn't re-claimed and its
    ``attempts`` are recorded) and is available when a prompt explicit ``done`` is wanted.

        ``update_index`` drops this item's GH#1018 active-index entry on a successful settle (it is
    no longer active) — see :func:`claim`'s docstring for the tradeoff. ``suppress`` additionally
    records a ``failed`` settle in the terminal-suppression snapshot (:func:`suppress_settled`,
    R2B-02) so later discovery scans skip the probe this lease would refuse; a ``done`` settle
    writes nothing (the snapshot is ``failed``-only). It is opt-in for the same reason
    ``update_index`` is (one extra best-effort CAS on a shared bucket per failed attempt).
    """
    from citypods.storage import CASConflict

    if state not in ("done", "failed"):  # guard the type hint at runtime — never write non-terminal
        raise ValueError(f"release state must be terminal (done/failed), got {state!r}")
    now = now or datetime.now(UTC)
    existing, etag = read_lease(storage, source_key, uid)
    # Refuse once expired: a stale worker must not stamp ``failed`` (or ``done``) on a lease the
    # reaper should requeue. A worker that genuinely finished an over-TTL job still wrote the
    # artifact, so the reaper settles it ``done`` from artifact presence regardless.
    if (
        existing is None
        or etag is None
        or existing.owner != owner
        or existing.state != "leased"
        or existing.is_expired(now)
    ):
        return False
    existing.state = state
    existing.lease_expiry = None
    existing.updated_at = now
    try:
        storage.put_cas(
            lease_key(source_key, uid), _serialize(existing), "application/json", if_match=etag
        )
    except CASConflict:
        return False
    if update_index:
        _index_remove(storage, source_key, uid)
    if suppress:
        suppress_settled(storage, existing.pipeline_version, source_key, uid, state, now=now)
    return True


def abandon(
    storage,
    source_key: str,
    uid: str,
    *,
    owner: str,
    now: datetime | None = None,
    update_index: bool = False,
) -> bool:
    """Return our own unexpired claim to ``queued`` before inference starts.

    This is intentionally narrower than :func:`release`: it is only for pre-work declines such as
    "budget was available when we scanned, but the atomic reservation lost the race." It clears the
    owner/expiry so another worker can claim the item without waiting for TTL, but refuses expired
    or non-owned leases so stale workers cannot undo reaper/worker progress.

    ``update_index`` drops this item's GH#1018 active-index entry (it is back to ``queued``, no
    longer active) — see :func:`claim`'s docstring for the tradeoff.
    """
    from citypods.storage import CASConflict

    now = now or datetime.now(UTC)
    existing, etag = read_lease(storage, source_key, uid)
    if (
        existing is None
        or etag is None
        or existing.owner != owner
        or existing.state != "leased"
        or existing.is_expired(now)
    ):
        return False
    existing.state = "queued"
    existing.owner = ""
    existing.lease_expiry = None
    existing.updated_at = now
    try:
        storage.put_cas(
            lease_key(source_key, uid), _serialize(existing), "application/json", if_match=etag
        )
    except CASConflict:
        return False
    if update_index:
        _index_remove(storage, source_key, uid)
    return True


def requeue_failed(
    storage,
    candidates: Iterable[tuple[str, str]],
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Return terminal ``failed`` leases to ``queued`` for an explicit operator recovery.

    Failed leases are intentionally not reclaimed by the normal dead-worker sweep: they represent
    a completed attempt, not an expired holder. A transient provider outage can still make an
    entire lane fail, though, so a class-scoped recovery command needs a narrow, CAS-safe way to
    reopen only the manifest-derived items the operator selected. ``dry_run`` performs the same
    reads without changing lease or active-index state.
    """
    from citypods.storage import CASConflict

    now = now or datetime.now(UTC)
    summary = {"scanned": 0, "requeued": 0, "skipped": 0, "conflicts": 0, "clear_failed": 0}
    for source_key, uid in candidates:
        summary["scanned"] += 1
        existing, etag = read_lease(storage, source_key, uid)
        if existing is None or etag is None or existing.state != "failed":
            if existing is not None and existing.state == "queued" and not dry_run:
                # A retry of this command after a failed clear sees the lease already ``queued``
                # (the reopen landed, the clear did not), so it must finish that clear here or the
                # reopened item would stay suppressed until the expiry/verification path reached
                # it. Same recipe keys the entry, so the lease still carries what is needed.
                if not clear_suppressed(storage, existing.pipeline_version, source_key, uid):
                    summary["clear_failed"] += 1
            summary["skipped"] += 1
            continue
        if dry_run:
            summary["requeued"] += 1
            continue
        existing.state = "queued"
        existing.owner = ""
        existing.lease_expiry = None
        existing.updated_at = now
        try:
            storage.put_cas(
                lease_key(source_key, uid), _serialize(existing), "application/json", if_match=etag
            )
        except CASConflict:
            summary["conflicts"] += 1
            continue
        _index_remove(storage, source_key, uid)
        # An explicit reopen must be visible to discovery: drop the suppression entry its settle
        # wrote, else the item is skipped as finished until the snapshot entry expired (R2B-02).
        # ``clear_failed`` reports a clear that lost its CAS so the operator knows to re-run (which
        # is safe: the lease is already ``queued``, and the retry path above finishes the clear).
        if not clear_suppressed(storage, existing.pipeline_version, source_key, uid):
            summary["clear_failed"] += 1
        summary["requeued"] += 1
    return summary


def reopen_settled_for_deleted_artifact(
    storage,
    source_key: str,
    uid: str,
    *,
    now: datetime | None = None,
) -> str:
    """Reopen a lease whose ``done`` verdict the artifact GC just invalidated.

    ``done`` is inferred from an artifact that survives in the bucket, so deleting that artifact
    (``scripts/gc_audio.py`` reaping an object no record references) must not leave a terminal
    lease behind: it would keep refusing the item for work whose output is gone, which is one of
    the two ways an episode got stuck behind the operator-requeue path. Only ``done`` is touched —
    ``failed`` is a completed attempt, ``leased`` has a live or expired holder, ``queued`` is
    already open — and the item's suppression entry is dropped so the reopen is visible to the next
    discovery scan (same contract as :func:`requeue_failed`).

    Returns ``"requeued"``, ``"absent"`` (no lease object), ``"skipped"`` (another state), or
    ``"conflict"`` (a sibling claimed it first — harmless, the ledger will be swept again).
    """
    from citypods.storage import CASConflict

    now = now or datetime.now(UTC)
    existing, etag = read_lease(storage, source_key, uid)
    if existing is None or etag is None:
        return "absent"
    if existing.state != "done":
        return "skipped"
    existing.state = "queued"
    existing.owner = ""
    existing.lease_expiry = None
    existing.updated_at = now
    try:
        storage.put_cas(
            lease_key(source_key, uid), _serialize(existing), "application/json", if_match=etag
        )
    except CASConflict:
        return "conflict"
    _index_remove(storage, source_key, uid)
    clear_suppressed(storage, existing.pipeline_version, source_key, uid)
    return "requeued"


def _settle_leased(
    storage,
    source_key: str,
    uid: str,
    existing: WorkLease,
    etag: str,
    *,
    artifact_present: Callable[[str, str], bool],
    now: datetime,
    dry_run: bool,
    manifest_pending: Callable[[str, str], bool] | None = None,
) -> str:
    """Apply one already-read ``leased`` lease's reap decision. Returns ``"completed"``,
    ``"requeued"``, ``"in_flight"`` (still running, untouched), or ``"skip"`` (a sibling won the
    CAS race — leave it for the next sweep). Shared by :func:`reap` and :func:`reap_indexed`
    (GH#1018) so the candidate-probe and index-driven sweeps can never disagree on what "reap this
    lease" means — only how they choose *which* leases to look at differs.

    ``manifest_pending`` decides whether the durable **record** still queues this item. When it
    does, a visible artifact is not completion: it is a run whose record half never landed (and the
    artifact was likely just left behind for the orphan GC). Settling ``done`` there is what put
    1,167 episodes behind a terminal lease their own queue could never reopen — so the item is
    handed back instead (``queued`` once the holder is gone), letting the next claim re-run the
    cheap adoption path and re-push the record. ``None`` keeps the pre-existing artifact-only rule
    for a caller with no record view at all."""
    from citypods.storage import CASConflict

    if manifest_pending is not None and manifest_pending(source_key, uid):
        # The queue (rebuilt from the records on every reconcile) still wants this work. A live
        # holder may be about to push its record, so only an expired lease is taken back.
        if not existing.is_expired(now):
            return "in_flight"
        outcome = "requeued"
    elif artifact_present(source_key, uid):
        outcome = "completed"
    elif existing.is_expired(now):
        outcome = "requeued"
    else:
        return "in_flight"
    if outcome == "completed":
        existing.state, existing.lease_expiry, existing.updated_at = "done", None, now
    else:
        existing.state, existing.owner, existing.lease_expiry, existing.updated_at = (
            "queued",
            "",
            None,
            now,
        )
    if dry_run:  # read-only preview: count what would change, write nothing
        return outcome
    try:
        storage.put_cas(
            lease_key(source_key, uid), _serialize(existing), "application/json", if_match=etag
        )
    except CASConflict:
        return "skip"  # a worker raced us (claimed/renewed) — leave it, re-sweep next cycle
    # No suppression on completion: the record removes a finished item from the discovery queue, so
    # there is no refused probe to amortize, and a `done` entry would be the one thing that could
    # hide a later route-driven requeue at the same recipe (the snapshot is failed-only).
    return outcome


def _invoke_reap_callback(
    outcome: str,
    owner: str,
    on_completed: Callable[[str], None] | None,
    on_requeued: Callable[[str], None] | None,
    *,
    dry_run: bool,
) -> None:
    # A dry run must stay entirely read-only, but ``on_completed``/``on_requeued`` are real CAS
    # mutations in production (budget settle/release) — skip them here rather than trusting every
    # call site to remember the guard.
    if dry_run:
        return
    # The lease has already been moved off "leased", so a raising callback (e.g. a budget settle
    # that exhausts its CAS retries) must not abort the rest of the sweep — that item can't be
    # re-swept. Log and keep going; the budget update for this one item is best-effort.
    try:
        if outcome == "completed" and on_completed is not None:
            on_completed(owner)
        elif outcome == "requeued" and on_requeued is not None:
            on_requeued(owner)
    except Exception as exc:  # noqa: BLE001
        print(f"[work-leases] reap callback ({outcome}) failed for {owner}: {exc}", flush=True)


def reap(
    storage,
    candidates: Iterable[tuple[str, str]],
    *,
    artifact_present: Callable[[str, str], bool],
    on_completed: Callable[[str], None] | None = None,
    on_requeued: Callable[[str], None] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    manifest_pending: Callable[[str, str], bool] | None = None,
) -> dict:
    """Sweep the leases for ``candidates`` (``(source_key, uid)`` pairs DERIVED from the discovery
    index — never an R2 list). For each held lease: artifact present → settle ``done`` (completion
    inferred); else expired → reset to ``queued`` so a crashed worker's item re-enters the pool;
    else leave it (still running). Returns per-outcome counts. CAS-guarded, so a concurrent claim
    isn't clobbered (a lost CAS is simply counted as a skip and retried next sweep).

    This is the original **candidate-probe** sweep (GH#1018's "before"): cost is O(len(candidates))
    GETs regardless of how many are actually leased, so it does not scale as the backlog grows.
    Kept as the documented rollout fallback for :func:`reap_indexed`, and as what a CAS backend
    without the active-lease index still uses.

    ``dry_run`` previews the same counts WITHOUT writing (read-only) — what a real sweep would do —
    so ``compute reconcile --dry-run`` reports work-lease effects, not just legacy work.json leases.
    ``manifest_pending`` is forwarded to :func:`_settle_leased` (record-authority completion).
    """
    now = now or datetime.now(UTC)
    completed = requeued = in_flight = 0
    for source_key, uid in candidates:
        existing, etag = read_lease(storage, source_key, uid)
        if existing is None or etag is None or existing.state != "leased":
            continue
        owner = existing.owner
        outcome = _settle_leased(
            storage,
            source_key,
            uid,
            existing,
            etag,
            artifact_present=artifact_present,
            now=now,
            dry_run=dry_run,
            manifest_pending=manifest_pending,
        )
        if outcome == "in_flight":
            in_flight += 1
            continue
        if outcome == "skip":
            continue
        completed += outcome == "completed"
        requeued += outcome == "requeued"
        _invoke_reap_callback(outcome, owner, on_completed, on_requeued, dry_run=dry_run)
    return {"completed": completed, "requeued": requeued, "in_flight": in_flight}


def reap_indexed(
    storage,
    *,
    artifact_present: Callable[[str, str], bool],
    on_completed: Callable[[str], None] | None = None,
    on_requeued: Callable[[str], None] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    bucket_count: int = INDEX_BUCKET_COUNT,
    integrity_candidates: Sequence[tuple[str, str]] | None = None,
    integrity_partition: int | None = None,
    manifest_pending: Callable[[str, str], bool] | None = None,
) -> dict:
    """Sweep the GH#1018 active-lease index instead of probing every candidate.

    Reads exactly ``bucket_count`` index-bucket objects (bounded, independent of backlog size) and,
    for each indexed ``(source_key, uid)``, re-reads the **real lease object** — the index is never
    trusted as claim authority (acceptance criterion 7) — and applies the same
    :func:`_settle_leased` decision :func:`reap` would. With zero active leases this costs
    ``bucket_count`` Class-B reads and zero lease reads; with N active leases it costs
    ``O(N + bucket_count)``, not ``O(backlog)``.

    Settled (``completed``/``requeued``) and drifted (indexed but no longer actually ``leased``,
    e.g. an index-write that raced a settle elsewhere) entries are removed from the index;
    still-running entries are left indexed. Index maintenance is best-effort CAS (see
    :func:`_index_upsert` / :func:`_index_remove`) — a write that can't land is retried by
    whichever sweep next scans that bucket, never by failing this one.

    **Integrity sweep (crash recovery).** A crash between a successful lease claim and its index
    write would otherwise leave that lease un-indexed forever — invisible to this sweep even
    though it's genuinely held. Pass ``integrity_candidates`` (the same policy-ordered candidate
    list :func:`reap`'s caller already derives from the discovery index) and
    ``integrity_partition`` (an integer the caller rotates across runs, e.g.
    :func:`integrity_partition_for`) to additionally candidate-probe **one bounded partition**
    of the keyspace per run — the same partition every candidate in it would hash to via
    :func:`index_bucket_for`, so this reuses the bucket assignment rather than inventing a second
    one. A found-but-unindexed active lease is repaired into the index (and reaped/left running
    same as any other). One partition per run keeps this a small, fixed add-on cost
    (``≈ backlog / bucket_count`` GETs), not a full backlog scan, while still recovering full
    backlog coverage every ``bucket_count`` runs.

    ``dry_run`` previews without writing (lease or index), same contract as :func:`reap`.
    ``manifest_pending`` decides record-authority completion for every entry this sweep finds
    (forwarded to :func:`_settle_leased`), including leases the index still holds for an item the
    manifest has finished — those settle ``done`` and leave the index, which is how the
    ~3,100 orphaned ``leased`` leases on already-finished items clear themselves.
    """
    now = now or datetime.now(UTC)
    completed = requeued = in_flight = 0
    seen: set[tuple[str, str]] = set()

    for n in range(max(bucket_count, 0)):
        entries, _bucket_etag = _load_index_bucket(storage, n)
        drop: list[str] = []
        for meta in entries.values():
            source_key, uid = str(meta.get("source_key", "")), str(meta.get("uid", ""))
            if not source_key or not uid:
                continue
            seen.add((source_key, uid))
            existing, etag = read_lease(storage, source_key, uid)
            if existing is None or etag is None or existing.state != "leased":
                drop.append(_entry_id(source_key, uid))
                continue  # index drift: no longer an active lease — nothing to reap
            owner = existing.owner
            outcome = _settle_leased(
                storage,
                source_key,
                uid,
                existing,
                etag,
                artifact_present=artifact_present,
                now=now,
                dry_run=dry_run,
                manifest_pending=manifest_pending,
            )
            if outcome == "in_flight":
                in_flight += 1
                continue  # still active — stays indexed
            if outcome == "skip":
                continue  # a sibling raced us — leave it indexed, re-sweep next cycle
            completed += outcome == "completed"
            requeued += outcome == "requeued"
            drop.append(_entry_id(source_key, uid))
            _invoke_reap_callback(outcome, owner, on_completed, on_requeued, dry_run=dry_run)
        # One CAS write removes every settled/drifted entry found in this bucket (instead of one
        # write per entry) — the mutate re-reads fresh entries, so a concurrent claim landing in
        # this bucket mid-sweep is still preserved.
        if drop and not dry_run:
            _drop_index_entries(storage, n, drop)

    integrity_checked = 0
    if integrity_candidates is not None and integrity_partition is not None and bucket_count > 0:
        partition = integrity_partition % bucket_count
        for source_key, uid in integrity_candidates:
            if (source_key, uid) in seen:
                continue
            if index_bucket_for(source_key, uid, bucket_count) != partition:
                continue
            integrity_checked += 1
            existing, etag = read_lease(storage, source_key, uid)
            if existing is None or etag is None or existing.state != "leased":
                continue  # nothing active here to repair or reap
            owner = existing.owner
            outcome = _settle_leased(
                storage,
                source_key,
                uid,
                existing,
                etag,
                artifact_present=artifact_present,
                now=now,
                dry_run=dry_run,
                manifest_pending=manifest_pending,
            )
            if outcome == "in_flight":
                in_flight += 1
                # Found a genuinely held lease the index missed (e.g. a crash between the lease
                # write and the index write) — repair it in so the next sweep finds it directly.
                if not dry_run:
                    _index_upsert(
                        storage,
                        source_key,
                        uid,
                        lease_expiry=existing.lease_expiry,
                        bucket_count=bucket_count,
                    )
                continue
            if outcome == "skip":
                continue
            completed += outcome == "completed"
            requeued += outcome == "requeued"
            _invoke_reap_callback(outcome, owner, on_completed, on_requeued, dry_run=dry_run)

    return {
        "completed": completed,
        "requeued": requeued,
        "in_flight": in_flight,
        "indexed_buckets_read": bucket_count,
        "integrity_checked": integrity_checked,
    }


def scan_offset(owner: str, n: int) -> int:
    """Per-worker start offset over *n* policy-ordered candidates, so N workers target N different
    head items first (review/18 §4.6 lever 2) instead of all colliding on the newest item.

    Public: this is the one ordering primitive every claim-style worker anchors its scan to,
    whether or not it drives its loop through :func:`run_claim_loop` — see
    :func:`ordered_candidates` and that function's docstring for why a worker might compose the
    primitives itself instead of calling the loop wrapper."""
    if n <= 0:
        return 0
    return int(hashlib.sha1(owner.encode(), usedforsecurity=False).hexdigest(), 16) % n


def ordered_candidates(
    candidates: Sequence[T], owner: str, *, offset: int | None = None
) -> list[T]:
    """Rotate *candidates* (policy-ordered, e.g. read straight from the ``work.json`` discovery
    index) to *owner*'s deterministic :func:`scan_offset`.

    An explicit ``offset`` lets bounded Actions scans advance across consecutive run numbers
    without making ownership authority depend on that ordering hint.

    Generic over the candidate shape — :func:`run_claim_loop` calls this with
    ``(source_key, uid)`` tuples; a worker that composes the claim primitives itself (instead of
    calling that loop — see its docstring for when that's the right call) can call this directly
    on a richer sequence (e.g. full ``WorkItem`` objects) without re-deriving the rotation math.
    Do not reach for :func:`scan_offset` and re-write the modulo-rotation by hand — that is exactly
    the duplication this function exists to remove."""
    n = len(candidates)
    if n == 0:
        return []
    offset = scan_offset(owner, n) if offset is None else offset % n
    return [candidates[(offset + i) % n] for i in range(n)]


def run_claim_loop(
    storage,
    candidates: Sequence[tuple[str, str]],
    *,
    owner: str,
    transcribe: Callable[[str, str], None],
    ttl_seconds: float,
    pipeline_version: str = "",
    max_claims: int | None = None,
    should_stop: Callable[[], bool] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    update_index: bool = False,
) -> dict:
    """The reference pull loop (review/18 §4.2) over the claim/release primitives this module
    owns. Walks ``candidates`` (``(source_key, uid)``, policy-ordered) from this worker's
    :func:`ordered_candidates` rotation: CAS-claim each claimable item; on a win, run the injected
    ``transcribe(source_key, uid)`` (fetch audio → infer → write the content-addressed artifact →
    commit the record with ``owned_uids={uid}``); on success leave completion to be inferred from
    the artifact (no ``done`` write — cost lever 3); on failure settle the lease ``failed`` so it
    isn't at once re-claimed. Stops at ``max_claims`` or when ``should_stop()`` (the wall-clock
    budget). ``transcribe`` is the seam a real GPU path fills; the claim/renew/reap primitives and
    R2 key layout underneath are fixed (frozen, review/18 §4.2) — this function's *orchestration*
    around them is not.

    **What this loop does NOT do, by design — read before reusing it for a new worker.** It has no
    external-budget gating (no monthly-cap/in-flight check before claiming), no lease renewal for
    an inference that outlives ``ttl_seconds`` (a long job can be reaped and re-claimed by another
    worker mid-flight — content-addressing makes that wasteful, not corrupting, but it is a real
    gap for anything beyond a short job), and no retry on a transient failure. That was an
    acceptable scope when this was written because the only caller in mind was a same-process,
    no-budget GPU adapter. The Modal/H14b worker (``citypods.compute.external_worker``) needed all
    three of those and, rather than extend this reference wrapper, built its own loop directly on
    :func:`claim` / :func:`release` / :func:`renew` (still the same *frozen* contract — just not
    this wrapper) with budget-gating, a renewal thread, and retry layered on top.

    **The moment this will bite again: review/18 §6 step 4 — in-Actions shards flip from the
    Stage-1 static plan to this claim loop (GitHub Actions becomes "just another worker").** That
    migration's natural first move is to reach for this function by name. Before doing that,
    check whether in-Actions ASR jobs need the same renewal/retry external_worker.py already
    proved out (long meetings — review/12 §H5's ``long_first`` comparator deliberately prioritizes
    them — can easily outlive a short TTL). If so, this is the point to fold renewal/retry into
    this loop as optional hooks (budget-gating stays external-only — an in-Actions runner has no
    monthly dollar cap to protect), so both worker classes finally share one real implementation
    instead of three loops slowly drifting apart. Do not write a third loop.

    ``update_index`` maintains the GH#1018 active-lease index alongside every claim/release so
    ``reap_indexed`` can sweep this worker's leases in bounded time — see :func:`claim`'s docstring.
    """
    now_fn = now_fn or (lambda: datetime.now(UTC))
    ordered = ordered_candidates(candidates, owner)

    claimed = completed = failed = 0
    for source_key, uid in ordered:
        if max_claims is not None and claimed >= max_claims:
            break
        if should_stop is not None and should_stop():
            break
        held = claim(
            storage,
            source_key,
            uid,
            owner=owner,
            ttl_seconds=ttl_seconds,
            pipeline_version=pipeline_version,
            now=now_fn(),
            update_index=update_index,
            suppress_refusals=update_index,
        )
        if held is None:
            continue  # not claimable or lost the race — cheap, no Class-A spent
        claimed += 1
        try:
            transcribe(source_key, uid)
            completed += 1  # completion is durable in the artifact/record; reaper settles the lease
        except Exception:  # noqa: BLE001 — one bad item must not kill the loop
            release(
                storage,
                source_key,
                uid,
                owner=owner,
                state="failed",
                now=now_fn(),
                update_index=update_index,
                suppress=update_index,
            )
            failed += 1
    return {"claimed": claimed, "completed": completed, "failed": failed}
