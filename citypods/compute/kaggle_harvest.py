"""Kaggle harvester: verify staged results, promote them and adopt through the existing path.

The kernel never touches records. ``harvest`` reads what the ``kaggle-ingest`` Worker staged in R2
(or, as a last resort, the kernel's one ``spool.tar``), treats every byte as untrusted, writes the
validated artifacts to their final content-addressed keys and then reuses the pull worker's
adoption branch (``ExternalTranscribeWorker._run_transcribe_item``) so a harvested transcript
commits exactly like a Modal one: ``records -> budget -> lease`` (review/73 §4.3).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import tarfile
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from citypods.asr import HF_PREFERRED_REVISION
from citypods.compute import kaggle as kg
from citypods.compute.budget import policy_cycle_key, settle_reservation
from citypods.compute.external_worker import ExternalTranscribeWorker
from citypods.compute.kaggle_dispatch import (
    BACKEND,
    DEFAULT_STOP_MARGIN_SECONDS,
    KaggleSettings,
)
from citypods.diarize import has_valid_timed_words, is_valid_empty_word_sidecar
from citypods.ops import work_leases
from citypods.ops.workqueue import WorkItem
from citypods.security import redact_subprocess_text
from citypods.stages import TRANSCRIPT_MIME, _record_asr_timeout

RECEIPT_MAX_BYTES = 64 * 1024
SPOOL_NAME = "spool.tar"
SPOOL_MEMBER_MAX_BYTES = 64 * 1024 * 1024
# A run that never reached the kernel (crash between the ledger write and the push) or whose
# kernel vanished is given up on this long after its hard deadline.
GRACE = timedelta(hours=1)
PLANNED_STALE_AFTER = timedelta(hours=1)
FAILURE_REASONS = frozenset({"decode-error", "oom", "invalid-words", "no-speech", "timeout"})
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class Source(Protocol):
    def get(self, uid: str, kind: str) -> bytes | None: ...


class StagingSource:
    """Objects the ingest Worker wrote to R2 (read by derived key, never listed)."""

    def __init__(self, storage, run_id: str) -> None:
        self._storage = storage
        self._run_id = run_id

    def get(self, uid: str, kind: str) -> bytes | None:
        got = self._storage.get_bytes(kg.staging_key(self._run_id, uid, kind))
        return None if got is None else got[0]


class SpoolSource:
    """The kernel's fallback ``spool.tar``: members are read in memory, never extracted."""

    def __init__(self, path: Path) -> None:
        self._tar = tarfile.open(path)  # noqa: SIM115 - closed by close()
        self._members = {
            m.name: m
            for m in self._tar.getmembers()
            if m.isfile() and "/" not in m.name and ".." not in m.name
        }

    def get(self, uid: str, kind: str) -> bytes | None:
        member = self._members.get(f"{uid}.{kg.KIND_EXTENSIONS[kind]}")
        if member is None or member.size > SPOOL_MEMBER_MAX_BYTES:
            return None
        handle = self._tar.extractfile(member)
        return handle.read() if handle else None

    def close(self) -> None:
        self._tar.close()


@dataclass
class HarvestSummary:
    runs: int = 0
    harvested_runs: int = 0
    adopted: int = 0
    failed: int = 0
    abandoned: int = 0
    rejected: int = 0
    pending: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def pinned_versions(path: str | Path = "constraints/asr.txt") -> dict[str, str]:
    """``name -> version`` for the output-affecting pins the kernel must have installed."""
    wanted = {"faster-whisper": "faster_whisper", "ctranslate2": "ctranslate2"}
    found: dict[str, str] = {}
    for line in Path(path).read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s;]+)", line.strip())
        if match and match.group(1).lower() in wanted:
            found[wanted[match.group(1).lower()]] = match.group(2)
    return found


def parse_receipt(raw: bytes) -> dict[str, Any] | None:
    if len(raw) > RECEIPT_MAX_BYTES:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def verify_receipt(
    receipt: dict[str, Any], run: kg.KaggleRun, uid: str, expected: dict[str, str]
) -> str | None:
    """The reason a receipt cannot be trusted, or ``None``. Identity, provenance, then shape."""
    if receipt.get("run_id") != run.run_id or receipt.get("uid") != uid:
        return "identity-mismatch"
    versions = receipt.get("versions")
    if not isinstance(versions, dict):
        return "versions-missing"
    if versions.get("citypods_sha") != run.sha or receipt.get("model_rev") != HF_PREFERRED_REVISION:
        return "provenance-mismatch"
    for name, pinned in expected.items():
        if versions.get(name) != pinned:
            return f"version-mismatch:{name}"
    status = receipt.get("status")
    if status == "failed":
        return None
    if status != "ok":
        return "status-invalid"
    for key in ("sha256_words", "sha256_vtt"):
        if not isinstance(receipt.get(key), str) or not _SHA256.fullmatch(receipt[key]):
            return f"{key}-invalid"
    for key in ("bytes_words", "bytes_vtt"):
        if not isinstance(receipt.get(key), int) or receipt[key] <= 0:
            return f"{key}-invalid"
    return None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _abandon(worker: ExternalTranscribeWorker, run: kg.KaggleRun, item: kg.KaggleRunItem) -> None:
    work_leases.abandon(
        worker.storage, item.source_key, item.uid, owner=run.owner, update_index=True
    )


def _work_item(item: kg.KaggleRunItem) -> WorkItem:
    return WorkItem(source_key=item.source_key, episode_uid=item.uid, work_class="transcript-asr")


def _record_failure(
    worker: ExternalTranscribeWorker, run: kg.KaggleRun, item: kg.KaggleRunItem, reason: str
) -> None:
    """Map a kernel-reported failure onto the existing backoff/quarantine state, then requeue."""
    work_item = _work_item(item)
    if reason in ("decode-error", "no-speech"):
        _city, ep, _records = worker._episode_for(work_item)
        # Only quarantine if the episode still points at the audio this Kaggle run processed;
        # replacement audio must remain eligible.
        if item.audio_url and getattr(ep, "hosted_audio_url", None) == item.audio_url:
            if reason == "decode-error":
                worker._quarantine_media_decode(
                    work_item,
                    RuntimeError("kaggle kernel: decode error"),
                    strict=True,
                )
            else:
                worker._quarantine_media_decode(
                    work_item,
                    RuntimeError("kaggle kernel: no speech detected"),
                    error="no-speech",
                    strict=True,
                )
    elif reason in ("oom", "timeout", "invalid-words"):
        _city, ep, records = worker._episode_for(work_item)
        if reason == "invalid-words":
            ep.transcript_invalid_words_attempts += 1
            ep.transcript_invalid_words_last_attempt = datetime.now(UTC).isoformat()
        else:
            _record_asr_timeout(ep)
        worker._push_owned_transcript_record(work_item, ep, records, ref_uid=item.uid)
    _abandon(worker, run, item)


def _promote(worker: ExternalTranscribeWorker, item: kg.KaggleRunItem, words: bytes, vtt: bytes):
    """Write validated bytes to the final keys (words first, so a VTT implies its sidecar).

    An object already at a final key is left alone: keys are content-addressed by recipe and the
    adoption path validates what is there.
    """
    storage = worker.storage
    if storage.exists(item.key_vtt) and storage.exists(item.key_words):
        return
    with tempfile.TemporaryDirectory() as td:
        words_path, vtt_path = Path(td) / "words.json", Path(td) / "transcript.vtt"
        words_path.write_bytes(words)
        vtt_path.write_bytes(vtt)
        storage.put_file(item.key_words, words_path, "application/json")
        storage.put_file(item.key_vtt, vtt_path, TRANSCRIPT_MIME["vtt"])


def _process_item(
    worker: ExternalTranscribeWorker,
    run: kg.KaggleRun,
    item: kg.KaggleRunItem,
    source: Source,
    expected: dict[str, str],
) -> str | None:
    """Settle one item from ``source``. Returns its outcome, or ``None`` when nothing is there
    yet (the caller decides between waiting and giving up)."""
    raw = source.get(item.uid, "receipt")
    if raw is None:
        return None
    receipt = parse_receipt(raw)
    problem = (
        "receipt-unreadable"
        if receipt is None
        else verify_receipt(receipt, run, item.uid, expected)
    )
    if problem or receipt is None:
        _abandon(worker, run, item)
        return f"rejected:{problem}"
    if receipt["status"] == "failed":
        reason = receipt.get("reason") if receipt.get("reason") in FAILURE_REASONS else "unknown"
        _record_failure(worker, run, item, reason)
        return f"failed:{reason}"

    words, vtt = source.get(item.uid, "words"), source.get(item.uid, "vtt")
    if words is None or vtt is None:
        _abandon(worker, run, item)
        return "rejected:artifact-missing"
    if (
        len(words) != receipt["bytes_words"]
        or len(vtt) != receipt["bytes_vtt"]
        or _sha256(words) != receipt["sha256_words"]
        or _sha256(vtt) != receipt["sha256_vtt"]
    ):
        _abandon(worker, run, item)
        return "rejected:checksum"
    if not has_valid_timed_words(words):
        if is_valid_empty_word_sidecar(words):
            _record_failure(worker, run, item, "no-speech")
            return "failed:no-speech"
        _record_failure(worker, run, item, "invalid-words")
        return "failed:invalid-words"

    _promote(worker, item, words, vtt)
    worker._claim_owner_by_uid[(item.source_key, item.uid)] = run.owner
    worker._run_transcribe_item(_work_item(item), worker._resource_tracker(), allow_adopt=True)
    return "adopted"


def _kernel_state(cli: kg.KaggleCli, run: kg.KaggleRun, now: datetime) -> tuple[str, bool]:
    """``(run status, terminal)`` from the kernel's state and the run's own clock."""
    status = run.status
    if run.status in ("pushed", "running"):
        try:
            seen = cli.status(run.kernel_ref)
        except kg.KaggleCliError as exc:
            print(f"[kaggle-harvest] status unavailable for {run.run_id}: {exc}")
            seen = "unknown"
        status = {
            "running": "running",
            "complete": "complete",
            "error": "error",
            "cancelled": "error",
        }.get(seen, run.status)
    created = datetime.fromisoformat(run.created_at)
    deadline = datetime.fromisoformat(run.deadline_at)
    terminal = status in ("complete", "error")
    if run.status == "planned" and now - created > PLANNED_STALE_AFTER:
        status, terminal = "error", True
    elif not terminal and now > deadline + GRACE:
        status, terminal = "error", True  # the kernel never reported back within its window
    return status, terminal


def _run_summary(source: Source, run_id: str) -> dict[str, Any]:
    raw = source.get(kg.RUN_UID, "receipt")
    summary = (parse_receipt(raw) if raw else None) or {}
    return summary if summary.get("run_id") == run_id else {}


def _spool_source(cli: kg.KaggleCli, run: kg.KaggleRun, summary: dict[str, Any], folder: Path):
    """Fetch the kernel's fallback tar, only when its summary says something went unsent."""
    if not summary.get("unsent"):
        return None
    try:
        cli.output(run.kernel_ref, folder)
    except kg.KaggleCliError as exc:
        print(f"[kaggle-harvest] spool fetch failed for {run.run_id}: {exc}")
        return None
    path = folder / SPOOL_NAME
    if not path.is_file():
        return None
    try:
        return SpoolSource(path)
    except (tarfile.TarError, OSError) as exc:
        print(f"[kaggle-harvest] spool unreadable for {run.run_id}: {exc}")
        return None


def _harvest_run(
    worker: ExternalTranscribeWorker,
    cli: kg.KaggleCli,
    run: kg.KaggleRun,
    settings: KaggleSettings,
    expected: dict[str, str],
    now: datetime,
    summary: HarvestSummary,
) -> None:
    storage = worker.storage
    status, terminal = _kernel_state(cli, run, now)
    staging = StagingSource(storage, run.run_id)
    outcomes = dict(run.outcomes)
    settled_now: dict[str, str] = {}
    spool: SpoolSource | None = None
    run_summary: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as td:
        if terminal:
            run_summary = _run_summary(staging, run.run_id)
            spool = _spool_source(cli, run, run_summary, Path(td))
        try:
            try:
                for item in run.items:
                    if item.uid in outcomes:
                        continue
                    try:
                        outcome = _process_item(worker, run, item, staging, expected)
                        if outcome is None and spool is not None:
                            outcome = _process_item(worker, run, item, spool, expected)
                    except Exception as exc:  # noqa: BLE001 - one item must not strand the others
                        summary.errors.append(
                            f"{item.source_key}/{item.uid}: {type(exc).__name__}: "
                            f"{redact_subprocess_text(str(exc))}"
                        )
                        summary.pending += 1
                        continue
                    if outcome is None:
                        if terminal:
                            _abandon(worker, run, item)
                            outcome = "abandoned"
                        else:
                            work_leases.renew(
                                storage,
                                item.source_key,
                                item.uid,
                                owner=run.owner,
                                ttl_seconds=settings.lease_ttl_seconds,
                                update_index=True,
                            )
                            summary.pending += 1
                            continue
                    outcomes[item.uid] = settled_now[item.uid] = outcome
            finally:
                if spool is not None:
                    spool.close()

            # Records first, then leases: only a landed record makes a lease ``done``.
            worker._flush_pending_transcripts()
            worker._settle_claims_done()
        except Exception:
            # Persist non-adopted outcomes whose side effects (backoff/abandon) already ran so a
            # later flush/lease error does not re-count failures; keep adopted outcomes behind
            # flush.
            non_adopted = {k: v for k, v in settled_now.items() if v != "adopted"}
            if non_adopted:

                def persist_non_adopted(runs: dict[str, kg.KaggleRun]) -> None:
                    current = runs.get(run.run_id)
                    if current is not None:
                        current.outcomes = {**current.outcomes, **non_adopted}

                kg.mutate_runs(storage, persist_non_adopted)
            raise
    for outcome in settled_now.values():
        if outcome == "adopted":
            summary.adopted += 1
        elif outcome == "abandoned":
            summary.abandoned += 1
        elif outcome.startswith("rejected"):
            summary.rejected += 1
        elif outcome.startswith("failed"):
            summary.failed += 1

    finished = len(outcomes) == len(run.items)
    wall = run_summary.get("wall_s")
    if (
        not isinstance(wall, bool)
        and isinstance(wall, (int, float))
        and math.isfinite(wall)
        and wall > 0
    ):
        wall_seconds: float | None = min(
            float(wall), run.wall_budget_s + DEFAULT_STOP_MARGIN_SECONDS
        )
    else:
        wall_seconds = None

    if finished and terminal:
        policy = worker._budget_policy()
        cycle = policy_cycle_key(policy.budget, datetime.fromisoformat(run.created_at))
        # Settle before marking harvested: settle_reservation is idempotent, so a transient error
        # leaves the run unharvested for retry instead of stranding its inflight slot.
        settle_reservation(
            storage,
            run.owner,
            BACKEND,
            actual=wall_seconds if wall_seconds is not None else run.wall_budget_s,
            cycle=cycle,
        )

    def update(runs: dict[str, kg.KaggleRun]) -> None:
        current = runs.get(run.run_id)
        if current is None:
            return
        current.status = "harvested" if finished and terminal else status
        current.outcomes = outcomes
        if finished and terminal and wall_seconds is not None:
            current.quota_seconds_used = wall_seconds

    kg.mutate_runs(storage, update)
    if finished and terminal:
        summary.harvested_runs += 1


def harvest(
    worker: ExternalTranscribeWorker,
    cli: kg.KaggleCli,
    *,
    settings: KaggleSettings | None = None,
    expected_versions: dict[str, str] | None = None,
    now: datetime | None = None,
) -> HarvestSummary:
    now = now or datetime.now(UTC)
    settings = settings or KaggleSettings.from_site_config(worker.site_config)
    expected = pinned_versions() if expected_versions is None else expected_versions
    summary = HarvestSummary()
    for run in sorted(kg.load_runs(worker.storage).values(), key=lambda r: r.created_at):
        if run.status == "harvested":
            continue
        summary.runs += 1
        try:
            _harvest_run(worker, cli, run, settings, expected, now, summary)
        except Exception as exc:  # noqa: BLE001 - report, keep harvesting other runs
            summary.errors.append(
                f"run {run.run_id}: {type(exc).__name__}: {redact_subprocess_text(str(exc))}"
            )
    return summary


def run_kaggle_harvest(
    *,
    site_config_path: str = "config/site_config.yml",
    config_dir: str = "config",
    output_dir: str = "docs",
    base_url: str | None = None,
    cli: kg.KaggleCli | None = None,
) -> dict[str, Any]:
    from citypods.compute.external_worker import config_from_env, preflight_storage_write
    from citypods.config import load_city_configs, load_site_config
    from citypods.state import resolve_state_dir
    from citypods.statesync import pull_state
    from citypods.storage import make_storage

    site_config = load_site_config(site_config_path)
    base_url = base_url or site_config.get("base_url", "")
    output = Path(output_dir)
    storage = make_storage(site_config, base_url, output)
    if storage is None or not getattr(storage, "cas_capable", False):
        raise RuntimeError("kaggle harvest requires CAS-capable routing storage")
    preflight_storage_write(storage, BACKEND)
    state_dir = resolve_state_dir(site_config, output)
    pull_state(storage, state_dir)
    worker = ExternalTranscribeWorker(
        config=config_from_env(BACKEND, site_config=site_config),
        site_config=site_config,
        cities=load_city_configs(config_dir, site_config.get("defaults", {})),
        state_dir=state_dir,
        storage=storage,
    )
    return harvest(worker, cli or kg.KaggleCli()).to_dict()
