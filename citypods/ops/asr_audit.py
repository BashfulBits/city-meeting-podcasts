"""Audit stored ASR transcripts for batched-decode failures and repair them (review/67 §5.13).

Transcripts arrive from several kinds of worker (Modal, Beam, Cloud Batch, soon a Mac), and the
batched GPU decoder can loop on a dense roll call (:mod:`citypods.asr_repair`). Fixing every
worker is not enough, since old images keep running and new ones will appear, so this audit runs
over what is *stored*: it reads each transcript's word sidecar, re-decodes any looped span with
the sequential decoder, and swaps in a repaired transcript.

Invariants:

* **Append-only, content-addressed.** A repair never overwrites an object. It writes a new pair of
  objects named ``{episode}-asr-{recipe}-fix{digest}.*`` (still recognised as ASR by the pipeline),
  then points the record at them. The original stays until storage reclaim collects it.
* **No version bump.** ``ASR_PIPELINE_VERSION`` and the spec hash are unchanged, so nothing is
  queued for re-transcription. Only a repaired episode's transcript-derived stages notice the new
  key.
* **A dry run changes nothing**, including the ledger.
* **Single writer.** The workflow holds a concurrency group; the ledger is a plain state file.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from citypods import asr, asr_repair
from citypods.diarize import has_valid_timed_words

LEDGER_NAME = "asr_audit_ledger.json"
LEDGER_SCHEMA = 1
DEFAULT_MAX_EPISODES = 150
LEASE_TTL_SECONDS = 3600.0  # outlasts a download, a few re-decodes and the record push

RedecodeFactory = Callable[[object, str], Callable[[float, float], list]]


@dataclass
class AuditSummary:
    scanned: int = 0
    skipped_audited: int = 0
    clean: int = 0
    would_repair: int = 0
    repaired: int = 0
    confirmed: int = 0
    unrepaired: int = 0
    needs_review: int = 0
    superseded: int = 0
    errors: int = 0
    # Unintelligible-audio flag (GH#3215): transcripts scanned this run with at least one
    # low-confidence stretch, and transcripts already audited for repair that were only re-scored
    # for the flag (the sidecar is read; nothing is decoded or changed).
    low_confidence: int = 0
    rescored: int = 0
    recorded: int = 0  # ledger entries written this run
    eligible: int = 0  # ASR transcripts in the sources examined
    audited: int = 0  # of those, audited at the current version (after this run)
    pruned: int = 0  # stale ledger entries dropped
    out_of_time: bool = False  # stopped early at the time budget
    episodes: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        data = dict(self.__dict__)
        return data


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def load_ledger(state_dir: Path) -> dict:
    path = Path(state_dir) / LEDGER_NAME
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        data = {"schema": LEDGER_SCHEMA, "entries": {}}
    return data


def save_ledger(state_dir: Path, ledger: dict) -> None:
    path = Path(state_dir) / LEDGER_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, sort_keys=True, indent=1) + "\n")


def _audited(ledger: dict, sk: str, episode: str, key: str) -> bool:
    entry = ledger["entries"].get(f"{sk}/{episode}")
    return (
        isinstance(entry, dict)
        and entry.get("key") == key
        and entry.get("v") == asr_repair.REPAIR_VERSION
        and entry.get("outcome") != "error"
    )


def _flagged(ledger: dict, sk: str, episode: str, policy: asr_repair.LowConfidencePolicy) -> bool:
    """The entry carries a low-confidence score at the current detection version and settings."""
    entry = ledger["entries"].get(f"{sk}/{episode}")
    lc = entry.get("lc") if isinstance(entry, dict) else None
    return isinstance(lc, dict) and lc.get("v") == policy.version


def _unscored(reason: object, policy: asr_repair.LowConfidencePolicy) -> dict:
    return {"v": policy.version, "scored_words": 0, "reason": reason}


def _candidates(records: dict, uid_filter: str | None) -> list[tuple[str, dict]]:
    """ASR transcripts with a word sidecar, newest first."""
    out = []
    for episode, rec in records.items():
        if uid_filter and episode != uid_filter:
            continue
        tr = rec.get("transcript") if isinstance(rec, dict) else None
        if not isinstance(tr, dict) or tr.get("text_source") != "asr":
            continue
        key, words_key = tr.get("key"), tr.get("words_key")
        if (
            not key
            or not words_key
            or not str(key).rsplit("/", 1)[-1].startswith(f"{episode}-asr-")
        ):
            continue
        out.append((episode, rec))
    out.sort(key=lambda item: str(item[1].get("published") or ""), reverse=True)
    return out


def _read_bytes(storage, key: str) -> bytes | None:
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "object"
        if not storage.exists(key) or not storage.get_file(key, dest):
            return None
        return dest.read_bytes()


def default_redecode_factory(model_cache: dict) -> RedecodeFactory:
    """A factory that loads the city's Whisper model once and re-decodes windows with it."""

    def factory(city, audio_source: str) -> Callable[[float, float], list]:
        threads = os.cpu_count() or 2
        cache_key = (city.asr_model, city.asr_compute_type)
        if cache_key not in model_cache:
            model_cache[cache_key] = asr.load_model(city.asr_model, city.asr_compute_type, threads)
        model = model_cache[cache_key]
        return lambda start, end: asr.transcribe_window(
            audio_source,
            start,
            end,
            model,
            city.asr_compute_type,
            threads,
            language=city.asr_language or None,
            beam_size=city.asr_beam_size,
        )

    return factory


def _plan_note(plan: asr_repair.RepairPlan, segs: list[dict]) -> dict:
    return {
        "loops": [
            {"phrase": loop.phrase, "repeats": loop.repeats, "start": round(loop.start)}
            for loop in plan.loops
        ],
        "fragments": [
            {"text": segs[i]["text"], "start": round(segs[i]["start"])} for i in plan.fragments
        ],
    }


def _remote_transcript_key(storage, sk: str, episode: str) -> str | None:
    """The transcript key the canonical record holds right now (not the one pulled at start)."""
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "episodes.json"
        if not storage.get_file(f"state/sources/{sk}/episodes.json", dest):
            return None
        try:
            data = json.loads(dest.read_text())
        except (OSError, ValueError):
            return None
    rec = (data.get("episodes") or {}).get(episode) if isinstance(data, dict) else None
    tr = rec.get("transcript") if isinstance(rec, dict) else None
    return tr.get("key") if isinstance(tr, dict) else None


def _write_repair(
    storage,
    state_dir: Path,
    sk: str,
    episode: str,
    rec: dict,
    result: asr_repair.RepairResult,
    basis: str,
    still_held: Callable[[], bool],
) -> tuple[str, str]:
    """Upload the repaired pair, then point the record at it. Objects first, so the record can
    never name one that is missing."""
    from citypods.records import (
        episode_to_record,
        load_records,
        protected_blocks_for_lane,
        record_to_episode,
        save_records,
    )
    from citypods.stages import TRANSCRIPT_MIME
    from citypods.statesync import push_records_merged

    tr = rec["transcript"]
    vtt, words = asr_repair.build_artifacts(
        result.segments,
        basis=basis,
        notes=result.notes,
        original={"key": tr["key"], "words_key": tr["words_key"]},
    )
    if not has_valid_timed_words(words):
        raise ValueError("repaired sidecar has no valid timed words")
    new_vtt, new_words = asr_repair.repaired_keys(tr["key"], tr["words_key"], vtt, words)
    # Checked before uploading, so a transcript a worker has already replaced leaves no orphan
    # objects, and again right before the record write, which is the narrowest window we can
    # leave: push_records_merged cannot make the write conditional on the remote key.
    if _remote_transcript_key(storage, sk, episode) != tr["key"]:
        raise _Superseded
    with tempfile.TemporaryDirectory() as tmp:
        vtt_path, words_path = Path(tmp) / "t.vtt", Path(tmp) / "t.words.json"
        vtt_path.write_bytes(vtt)
        words_path.write_bytes(words)
        storage.put_file(new_vtt, vtt_path, TRANSCRIPT_MIME["vtt"])
        storage.put_file(new_words, words_path, "application/json")
    if not still_held() or _remote_transcript_key(storage, sk, episode) != tr["key"]:
        # The lease lapsed (a very long repair) or a worker replaced this transcript while we
        # uploaded; the new objects are orphans for storage reclaim, and the record is left alone.
        raise _Superseded
    records = load_records(state_dir, sk)
    ep = record_to_episode(records[episode])
    ep.transcript_key = new_vtt
    ep.transcript_hosted_url = storage.public_url(new_vtt)
    ep.transcript_words_key = new_words
    ep.transcript_words_url = storage.public_url(new_words)
    records[episode] = episode_to_record(ep)
    save_records(state_dir, sk, records)
    pushed = push_records_merged(
        storage,
        state_dir,
        [sk],
        protected_blocks=protected_blocks_for_lane("transcribe"),
        lane="transcribe",
        owned_uids={sk: frozenset({episode})},
    )
    if pushed != 1:
        raise RuntimeError(f"failed to push the repaired record for {sk}/{episode}")
    return new_vtt, new_words


class _Superseded(Exception):
    pass


def _no_decode(start: float, end: float) -> list:
    raise AssertionError("a fragment-only repair must not decode audio")


@contextlib.contextmanager
def _episode_lease(storage, sk: str, episode: str, pipeline_version: str):
    """Hold the episode's work lease while it is repaired; yields a ``still_held()`` check, or
    ``None`` when the lease could not be taken.

    Workers claim this lease before they transcribe and settle it only after their record push, so
    holding it keeps a worker from replacing the transcript between our last check and our record
    write, and a worker that already holds it makes us stand down. Storage with no lease ledger
    (no CAS backend) has no workers to coordinate with, so it is treated as held. A read or claim
    error fails closed: the episode is skipped and retried on the next run."""
    from citypods.ops import work_leases

    if not getattr(storage, "cas_capable", False):
        yield lambda: True
        return
    owner = f"asr-audit-{os.environ.get('GITHUB_RUN_ID') or os.getpid()}"
    try:
        existing, _ = work_leases.read_lease(storage, sk, episode)
        lease = work_leases.claim(
            storage,
            sk,
            episode,
            owner=owner,
            ttl_seconds=LEASE_TTL_SECONDS,
            pipeline_version=existing.pipeline_version if existing else pipeline_version,
            adopt_terminal=True,
        )
    except Exception:  # noqa: BLE001 - fail closed
        yield None
        return
    if lease is None:
        yield None
        return

    def still_held() -> bool:
        """Re-read the lease: ours and unexpired, i.e. no worker can have taken the episode."""
        try:
            current, _ = work_leases.read_lease(storage, sk, episode)
        except Exception:  # noqa: BLE001 - fail closed
            return False
        return (
            current is not None
            and current.state == "leased"
            and current.owner == owner
            and not current.is_expired(datetime.now(UTC))
        )

    try:
        yield still_held
    finally:
        try:
            work_leases.release(storage, sk, episode, owner=owner, state="done")
        except Exception as exc:  # noqa: BLE001 - an expired lease is settled by the reaper
            print(f"asr-audit: could not release the lease for {sk}/{episode}: {exc}", flush=True)


def audit_episode(
    storage,
    state_dir: Path,
    city,
    sk: str,
    episode: str,
    rec: dict,
    *,
    write: bool,
    redecode_factory: RedecodeFactory,
    policy: asr_repair.LowConfidencePolicy = asr_repair.DEFAULT_LOW_CONFIDENCE_POLICY,
) -> dict:
    """Audit one episode; returns ``{"outcome": ..., ...}``. Never raises for data problems.

    Every outcome after the sidecar has been read carries a ``low_confidence`` score (GH#3215),
    whatever the repair decided; a repair is scored on its repaired text."""
    doc, segs, failure = _read_sidecar(storage, rec["transcript"])
    if failure is not None:
        return failure
    low_confidence = _score(doc, rec["transcript"], segs, policy)
    outcome = _audit_segments(
        storage,
        state_dir,
        city,
        sk,
        episode,
        rec,
        doc,
        segs,
        write=write,
        redecode_factory=redecode_factory,
        policy=policy,
    )
    # A repaired outcome keeps its own score, of the repaired text its entry vouches for.
    return {"low_confidence": low_confidence, **outcome}


def rescore_episode(
    storage,
    rec: dict,
    policy: asr_repair.LowConfidencePolicy = asr_repair.DEFAULT_LOW_CONFIDENCE_POLICY,
) -> dict:
    """Only the low-confidence score, for a transcript already audited for repair at the current
    version: reads the sidecar, decodes nothing, changes nothing."""
    doc, segs, failure = _read_sidecar(storage, rec["transcript"])
    if failure is not None:
        return failure
    return {"outcome": "rescored", "low_confidence": _score(doc, rec["transcript"], segs, policy)}


def _score(doc: dict, tr: dict, segs: list, policy: asr_repair.LowConfidencePolicy) -> dict:
    """The low-confidence score, or unscored for a sidecar not in served time: its spans would be
    times in a source asset that no reader of the report could place."""
    basis = doc.get("basis")
    if basis != "served" or tr.get("basis", "served") != "served":
        return _unscored(f"sidecar basis {basis!r} is not served", policy)
    return asr_repair.find_low_confidence(segs, policy).as_dict()


def _read_sidecar(storage, tr: dict) -> tuple[dict | None, list | None, dict | None]:
    """``(doc, segments, None)``, or ``(None, None, outcome)`` when the sidecar cannot be used."""
    raw = _read_bytes(storage, tr["words_key"])
    if raw is None:
        return None, None, {"outcome": "error", "reason": "word sidecar missing"}
    # Deterministic problems with the stored transcript will not fix themselves on a retry, so they
    # are terminal "needs-review" (kept, with the reason, in the ledger); a missing object or a
    # storage error above stays a retryable "error".
    try:
        doc = json.loads(raw)
        segs = doc["segments"]
    except (ValueError, KeyError, TypeError):
        return None, None, {"outcome": "needs-review", "reason": "word sidecar unreadable"}
    if not isinstance(doc, dict):
        return None, None, {"outcome": "needs-review", "reason": "word sidecar unreadable"}
    problem = asr_repair.validate_segments(segs)
    if problem:
        reason = f"word sidecar malformed: {problem}"
        return None, None, {"outcome": "needs-review", "reason": reason}
    return doc, segs, None


def _audit_segments(
    storage,
    state_dir: Path,
    city,
    sk: str,
    episode: str,
    rec: dict,
    doc: dict,
    segs: list,
    *,
    write: bool,
    redecode_factory: RedecodeFactory,
    policy: asr_repair.LowConfidencePolicy,
) -> dict:
    tr = rec["transcript"]
    if doc.get("basis") != "served" or tr.get("basis", "served") != "served":
        # The audio we would re-decode is the served rendition; a sidecar timed against a source
        # asset would be cut at the wrong places.
        return {
            "outcome": "needs-review",
            "reason": f"sidecar basis {doc.get('basis')!r} is not served",
        }
    plan = asr_repair.plan_repair(segs)
    if plan.empty:
        return {"outcome": "clean"}
    detail = _plan_note(plan, segs)
    if plan.too_many:
        return {"outcome": "needs-review", **detail}
    if not write:
        return {"outcome": "would-repair", **detail}
    with _episode_lease(storage, sk, episode, str(tr.get("pipeline_version") or "")) as still_held:
        if still_held is None:
            return {"outcome": "superseded", "reason": "a worker holds this episode", **detail}
        if plan.loops:
            audio = rec.get("audio")
            url = audio.get("url") if isinstance(audio, dict) else None
            if not isinstance(url, str) or not url.startswith("https://"):
                return {"outcome": "error", "reason": "no https hosted audio", **detail}
            # Decoded straight from the hosted file: ffmpeg fetches only each window's bytes, so
            # a multi-hour recording is not downloaded to repair a minute of it.
            result = asr_repair.apply_repair(segs, plan, redecode_factory(city, url))
        else:
            # Fragments are dropped, never re-decoded: no audio and no model needed.
            result = asr_repair.apply_repair(segs, plan, _no_decode)
        if not result.changed:
            actions = {n["action"] for n in result.notes}
            name = "unrepaired" if actions & {"unrepaired", "skipped"} else "confirmed"
            return {"outcome": name, **detail, "notes": result.notes}
        try:
            new_vtt, _ = _write_repair(
                storage,
                state_dir,
                sk,
                episode,
                rec,
                result,
                str(doc.get("basis") or "served"),
                still_held,
            )
        except _Superseded:
            return {"outcome": "superseded", **detail}
    return {
        "outcome": "repaired",
        "new_key": new_vtt,
        **detail,
        "notes": result.notes,
        "low_confidence": asr_repair.find_low_confidence(result.segments, policy).as_dict(),
    }


_OUTCOME_FIELD = {
    "clean": "clean",
    "would-repair": "would_repair",
    "repaired": "repaired",
    "confirmed": "confirmed",
    "unrepaired": "unrepaired",
    "needs-review": "needs_review",
    "superseded": "superseded",
    "error": "errors",
    "rescored": "rescored",
}


def run_audit(
    storage,
    state_dir: Path,
    cities: list,
    *,
    write: bool,
    max_episodes: int = DEFAULT_MAX_EPISODES,
    source_key: str | None = None,
    episode_uid: str | None = None,
    force: bool = False,
    redecode_factory: RedecodeFactory | None = None,
    log: Callable[[str], None] = lambda msg: print(msg, flush=True),
    progress: Callable[[], None] | None = None,
    progress_every: int = 25,
    time_budget_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    policy: asr_repair.LowConfidencePolicy = asr_repair.DEFAULT_LOW_CONFIDENCE_POLICY,
) -> AuditSummary:
    from citypods.records import load_records
    from citypods.records import source_key as city_source_key

    redecode_factory = redecode_factory or default_redecode_factory({})
    ledger = load_ledger(state_dir)
    summary = AuditSummary()
    cities_by_source: dict[str, object] = {}
    for city in cities:
        cities_by_source.setdefault(city_source_key(city), city)
    # Newest first across every source, so a bounded run covers the most recent transcripts
    # (where the batched decoder was used) rather than whichever source sorts first.
    # (published, source, episode, record, rescore_only)
    queue: list[tuple[str, str, str, dict, bool]] = []
    current: dict[str, str] = {}
    for sk in sorted(cities_by_source):
        if source_key and sk != source_key:
            continue
        for episode, rec in _candidates(load_records(state_dir, sk), episode_uid):
            summary.eligible += 1
            current[f"{sk}/{episode}"] = rec["transcript"]["key"]
            published = str(rec.get("published") or "")
            if force or not _audited(ledger, sk, episode, rec["transcript"]["key"]):
                queue.append((published, sk, episode, rec, False))
            elif not _flagged(ledger, sk, episode, policy):
                # Audited for repair before the low-confidence flag existed (or at an older
                # detection version): score it without running the repair again.
                queue.append((published, sk, episode, rec, True))
            else:
                summary.skipped_audited += 1
    if write and not source_key and not episode_uid:
        # An entry for a transcript that was replaced (a refresh, a re-decode) or whose episode is
        # gone no longer vouches for anything; drop it so the ledger tracks the catalog, not its
        # history. Only on a full-catalog run, which has seen every current key.
        stale = [k for k, e in ledger["entries"].items() if current.get(k) != e.get("key")]
        for k in stale:
            del ledger["entries"][k]
        summary.pruned = len(stale)
        if stale:
            save_ledger(state_dir, ledger)
    # Newest first, but a transcript that errored last time goes behind everything not yet
    # attempted, so a few persistent errors cannot use up the whole per-run bound.
    errored = {
        k for k, e in ledger["entries"].items() if e.get("outcome") == "error" or e.get("lc_error")
    }
    queue.sort(key=lambda item: item[0], reverse=True)
    queue.sort(key=lambda item: f"{item[1]}/{item[2]}" in errored)
    started = clock()
    for _, sk, episode, rec, rescore_only in queue[:max_episodes]:
        if time_budget_seconds is not None and clock() - started > time_budget_seconds:
            summary.out_of_time = True  # the rest are untouched and picked up by the next run
            break
        city = cities_by_source[sk]
        key = rec["transcript"]["key"]
        summary.scanned += 1
        try:
            if rescore_only:
                outcome = rescore_episode(storage, rec, policy)
            else:
                outcome = audit_episode(
                    storage,
                    state_dir,
                    city,
                    sk,
                    episode,
                    rec,
                    write=write,
                    redecode_factory=redecode_factory,
                    policy=policy,
                )
        except Exception as exc:  # noqa: BLE001 - one bad episode must not stop the audit
            outcome = {"outcome": "error", "reason": f"{type(exc).__name__}: {exc}"[:300]}
        name = outcome["outcome"]
        if rescore_only and name == "needs-review":
            # The repair already ran on this transcript and stands; record that it cannot be
            # scored rather than overwrite its repair outcome.
            outcome = {
                "outcome": "rescored",
                "low_confidence": _unscored(outcome.get("reason"), policy),
            }
            name = "rescored"
        setattr(summary, _OUTCOME_FIELD[name], getattr(summary, _OUTCOME_FIELD[name]) + 1)
        low_confidence = outcome.get("low_confidence") or {}
        flagged = bool(low_confidence.get("spans"))
        if flagged:
            summary.low_confidence += 1
        if name not in ("clean", "rescored") or flagged:
            summary.episodes.append({"source_key": sk, "uid": episode, **outcome})
            seconds = low_confidence.get("flagged_seconds")
            note = f" (low confidence: {seconds} s)" if flagged else ""
            log(f"asr-audit: {sk}/{episode} {name}{note}")
        if write and rescore_only and name == "rescored":
            # Kept apart from the repair fields: the entry still vouches for the same key and
            # repair version, it only gains the flag.
            ledger["entries"][f"{sk}/{episode}"]["lc"] = low_confidence
            ledger["entries"][f"{sk}/{episode}"].pop("lc_error", None)
            summary.recorded += 1
            save_ledger(state_dir, ledger)
            if progress and summary.scanned % progress_every == 0:
                progress()
        elif write and rescore_only and name == "error":
            # The repair entry stands; only the score is retried, behind work not yet attempted
            # (like a repair error), so a few broken sidecars cannot use up every run.
            ledger["entries"][f"{sk}/{episode}"]["lc_error"] = str(outcome.get("reason"))[:300]
            save_ledger(state_dir, ledger)
        elif write and not rescore_only and name not in ("would-repair", "superseded"):
            entry = {
                "key": outcome.get("new_key", key),
                "v": asr_repair.REPAIR_VERSION,
                "at": _utc_now(),
                "outcome": name,
            }
            if low_confidence:
                entry["lc"] = low_confidence
            elif name == "needs-review":
                # A sidecar that cannot be read cannot be scored either; say so, so the next run
                # does not read it again only to find that out.
                entry["lc"] = _unscored(outcome.get("reason"), policy)
            if name == "repaired":
                # Originals stay in storage until reclaim collects them, so a bad repair can be
                # undone by pointing the record back at this key.
                entry["previous_key"] = key
            if name in ("needs-review", "unrepaired", "error"):
                # Skipped on later runs, so keep what a person needs to find it again.
                entry["detail"] = {
                    k: outcome[k] for k in ("loops", "fragments", "reason") if k in outcome
                }
            ledger["entries"][f"{sk}/{episode}"] = entry
            if name != "error":  # an error is retried, so it does not count as audited
                summary.recorded += 1
            save_ledger(state_dir, ledger)
            if progress and summary.scanned % progress_every == 0:
                progress()  # persist the marks so a long run that dies keeps its progress
    summary.audited = summary.skipped_audited + summary.recorded
    return summary
