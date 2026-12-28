"""Kaggle dispatcher: select, claim, reserve and push one kernel run (review/73 §4.3).

``dispatch`` reuses the pull worker's candidate selection and admission
(``ExternalTranscribeWorker`` helpers) and the same lease and budget primitives, but claims a whole
run's worth of items under one owner (``kaggle:<run_id>``) because the kernel, not a worker process,
does the inference. Every failure after a claim rolls back (abandon leases, release the reservation,
mark the run ``error``) so a failed push strands nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from citypods.asr import HF_PREFERRED, HF_PREFERRED_REVISION
from citypods.compute import kaggle as kg
from citypods.compute.budget import load_budget_cas, release_reservation, reserve_if_available
from citypods.compute.external_worker import (
    ExternalTranscribeWorker,
    _lease_pipeline_version,
    config_from_env,
    preflight_storage_write,
)
from citypods.compute.policy import backend_settings
from citypods.config import load_city_configs, load_site_config
from citypods.ops import work_leases
from citypods.stages import _asr_object_key, _asr_recipe_hash, _asr_words_object_key
from citypods.state import resolve_state_dir
from citypods.statesync import pull_state
from citypods.storage import make_storage

BACKEND = "kaggle"
# Kernel boot (pip install, clone, model fetch) before the first item starts.
DEFAULT_BOOT_OVERHEAD_SECONDS = 900.0
# The kernel stops *starting* items this long before the end of its wall budget.
DEFAULT_STOP_MARGIN_SECONDS = 1800.0


def _log(message: str) -> None:
    """Diagnostics go to stderr: stdout carries only the JSON result the workflows parse."""
    print(message, file=sys.stderr, flush=True)


@dataclass(frozen=True)
class KaggleSettings:
    """``defaults.compute_backends.kaggle.dispatch`` / ``.ingest`` with safe defaults."""

    max_wall_seconds: float = 6 * 3600.0
    min_wall_seconds: float = 1800.0
    max_items: int = 400
    lease_ttl_seconds: float = 3 * 3600.0
    boot_overhead_seconds: float = DEFAULT_BOOT_OVERHEAD_SECONDS
    ingest_url: str = ""
    token_ttl_seconds: float = 24 * 3600.0

    @classmethod
    def from_site_config(cls, site_config: dict) -> KaggleSettings:
        raw = backend_settings(site_config, BACKEND)
        dispatch = raw.get("dispatch") if isinstance(raw.get("dispatch"), dict) else {}
        ingest = raw.get("ingest") if isinstance(raw.get("ingest"), dict) else {}
        defaults = cls()

        def num(source: dict, key: str, default: float) -> float:
            try:
                value = float(source.get(key, default))
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default

        return cls(
            max_wall_seconds=num(dispatch, "max_wall_hours_per_run", 6.0) * 3600.0,
            min_wall_seconds=num(dispatch, "min_wall_seconds", defaults.min_wall_seconds),
            max_items=int(num(dispatch, "max_items_per_run", defaults.max_items)),
            lease_ttl_seconds=num(dispatch, "lease_ttl_seconds", defaults.lease_ttl_seconds),
            boot_overhead_seconds=num(
                dispatch, "boot_overhead_seconds", defaults.boot_overhead_seconds
            ),
            ingest_url=str(ingest.get("url") or os.environ.get("KAGGLE_INGEST_URL") or "").strip(),
            token_ttl_seconds=num(ingest, "token_ttl_hours", 24.0) * 3600.0,
        )


@dataclass
class DispatchResult:
    status: (
        str  # pushed | dry-run | run-active | no-quota | no-work | budget-declined | push-failed
    )
    run_id: str = ""
    items: int = 0
    planned_wall_seconds: float = 0.0
    planned_audio_seconds: float = 0.0
    spendable_seconds: float = 0.0
    reason: str = ""
    selected: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "run_id": self.run_id,
            "items": self.items,
            "planned_wall_seconds": round(self.planned_wall_seconds, 1),
            "planned_audio_seconds": round(self.planned_audio_seconds, 1),
            "spendable_seconds": round(self.spendable_seconds, 1),
            "reason": self.reason,
            "selected": self.selected,
        }


def new_run_id(now: datetime) -> str:
    return f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"


def _origin(url: str) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _spendable(worker: ExternalTranscribeWorker, policy, cycle: str, cli: kg.KaggleCli):
    budget, _etag = load_budget_cas(worker.storage)
    used = budget.current_ledger(BACKEND, cycle=cycle).used_units
    quota = cli.quota()
    spendable = kg.spendable_seconds(
        ledger_spendable_seconds=policy.budget.spendable_units - used,
        quota=quota,
        reserve_seconds=policy.budget.reserve_units,
    )
    return spendable, quota


# Extra lease probes beyond Kaggle's own item bound, like the pull workers' ``max_claims + 50``: a
# run that finds nothing claimable cannot walk the whole queue (R2B-01).
_PROBE_HEADROOM = 50
# Stop choosing after this long and push what there is: the workflow job is cancelled at 45 min,
# which also has to fit the state pull and the push.
_SELECT_SECONDS = 20 * 60
# Large record fields that selecting a transcription never reads (most of a source's record file).
_SELECTION_UNUSED = (
    "judging",
    "generated_agenda_candidates",
    "llm_tag_candidates",
    "tags_llm_call_attempts",
    "tags",
    "generated_chapters",
)


def _phased_candidates(
    worker: ExternalTranscribeWorker,
    state: dict,
    *,
    deadline_reached: Callable[[], bool] | None = None,
):
    """Candidates in the pull workers' phases and order (``ExternalTranscribeWorker.run``), so
    Kaggle has no policy of its own: untranscribed episodes in the worker's preferred durations,
    then the other durations, then older-version transcripts to refresh (review/67 §7.6). A phase
    starts only when the previous one *drained*: it was not cut short by the item cap or the probe
    cap, and no item was held back for not fitting the wall budget. The consumer clears
    ``state["drained"]`` for the latter; it simply stops iterating at a cap, which ends the
    generator here."""
    phases = (
        ("untranscribed", worker._base_candidates),
        ("other-duration", worker._other_duration_candidates),
        ("refresh", worker._refresh_candidates),
    )
    for index, (name, source) in enumerate(phases):
        if index and not (state["drained"] and worker._is_preferred_day()):
            return
        if deadline_reached is not None and deadline_reached():
            _log(f"[kaggle-dispatch] selection time spent before phase={name}")
            return
        items, _suppressed = worker._without_suppressed(source())
        if index and not items:
            continue  # nothing to do here; the next phase may still run
        state["phase"], state["drained"] = name, True
        _log(f"[kaggle-dispatch] phase={name} candidates={len(items)}")
        yield from worker._ordered(items)


def _cache_source_records(worker: ExternalTranscribeWorker) -> None:
    """Parse each source's record file once per dispatch instead of several times per candidate.

    Only for a worker that never saves records: the cached copies are trimmed."""
    load = worker._load_source_records
    cache: dict[str, dict] = {}

    def cached(source_key: str) -> dict:
        if source_key not in cache:
            records = load(source_key)
            for record in records.values():
                for field_name in _SELECTION_UNUSED:
                    record.pop(field_name, None)
            cache[source_key] = records
        return cache[source_key]

    worker._load_source_records = cached


def _abandon_all(worker: ExternalTranscribeWorker, owner: str, items) -> None:
    for item in items:
        try:
            work_leases.abandon(
                worker.storage, item.source_key, item.uid, owner=owner, update_index=True
            )
        except Exception as exc:  # noqa: BLE001 - the reaper is the backstop for each lease
            _log(f"[kaggle-dispatch] abandon failed {item.source_key}/{item.uid}: {exc}")


def dispatch(
    worker: ExternalTranscribeWorker,
    cli: kg.KaggleCli,
    *,
    kernel_id: str,
    script_template: str,
    sha: str,
    constraints_sha256: str,
    ingest_secret: str,
    settings: KaggleSettings | None = None,
    now: datetime | None = None,
    work_dir: Path | None = None,
    dry_run: bool = False,
    allow_after_rejection: bool = False,
    token_for: Callable[[str, str, int], str] = kg.mint_token,
    shuffle: random.Random | None = None,
    precompute: bool | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> DispatchResult:
    """Plan, claim, reserve and push one run. Returns what happened; never leaves a half-run.

    ``shuffle`` randomizes the order of the chosen items in the manifest and asks the kernel to
    keep it (``asr.order = "as-given"``). A profiling batch needs long meetings to land after short
    ones, which the kernel's usual longest-first order would hide. ``precompute`` has the kernel run
    VAD and feature extraction in its prefetch threads instead of in the GPU workers: on by
    default, off when sequential decoding is configured, and an error if asked for explicitly
    with it."""
    batched = int(worker.config.batch_size or 0) >= 1
    if precompute and not batched:
        # PrecomputedInputs feed the batched pipeline only; checked before anything is claimed.
        raise ValueError("--precompute needs batched decoding (batch_size >= 1)")
    precompute = batched if precompute is None else precompute
    now = now or datetime.now(UTC)
    settings = settings or KaggleSettings.from_site_config(worker.site_config)
    storage = worker.storage

    runs = kg.load_runs(storage)
    if any(run.active for run in runs.values()):
        return DispatchResult("run-active", reason="a previous run is still unharvested")
    if not allow_after_rejection and runs:
        # Results the harvester could not trust (version drift, bad checksums) requeue their items;
        # dispatching again would loop on the same fault. A human clears this by fixing the cause
        # and passing allow_after_rejection (KAGGLE_ALLOW_AFTER_REJECTION=1).
        last = max(runs.values(), key=lambda r: r.created_at)
        rejected = [u for u, o in last.outcomes.items() if o.startswith("rejected")]
        if rejected:
            return DispatchResult(
                "needs-attention",
                run_id=last.run_id,
                reason=f"{len(rejected)} untrusted result(s) in the previous run",
            )

    policy = worker._budget_policy()
    cycle = worker._budget_cycle_key(policy, now=now)
    spendable, _quota = _spendable(worker, policy, cycle, cli)
    wall_budget = min(settings.max_wall_seconds, spendable)
    if wall_budget < settings.min_wall_seconds:
        return DispatchResult(
            "no-quota",
            spendable_seconds=spendable,
            reason=f"{spendable:.0f}s spendable < {settings.min_wall_seconds:.0f}s minimum run",
        )

    run_id = new_run_id(now)
    owner = f"{BACKEND}:{run_id}"
    phase_state: dict = {"drained": True, "phase": "untranscribed"}
    probes = 0
    probe_cap = max(worker._scan_limit(), settings.max_items + _PROBE_HEADROOM)
    planned_wall = settings.boot_overhead_seconds
    audio_seconds = 0.0
    chosen: list[kg.KaggleRunItem] = []
    claimed: list[kg.KaggleRunItem] = []
    pending_claim: kg.KaggleRunItem | None = None
    reserved = False
    reservation_attempted = False
    prev_load = worker._load_source_records
    _cache_source_records(worker)
    select_until = clock() + _SELECT_SECONDS
    deadline_reached = lambda: clock() >= select_until  # noqa: E731 - tiny local predicate
    prev_term = None
    if threading.current_thread() is threading.main_thread():

        def _on_term(signum, _frame):
            raise SystemExit(128 + signum)

        prev_term = signal.signal(signal.SIGTERM, _on_term)

    def _cleanup_pre_submit() -> None:
        to_abandon = list(claimed)
        if pending_claim is not None:
            to_abandon.append(pending_claim)
        _abandon_all(worker, owner, to_abandon)
        if reserved or reservation_attempted:
            try:
                release_reservation(storage, owner, BACKEND, cycle=cycle)
            except Exception as exc:  # noqa: BLE001 - the reaper returns an orphaned reservation
                _log(f"[kaggle-dispatch] release failed for {owner}: {exc}")

    try:
        try:
            for work_item in _phased_candidates(
                worker, phase_state, deadline_reached=deadline_reached
            ):
                if len(chosen) >= settings.max_items:
                    break
                if deadline_reached():
                    _log(f"[kaggle-dispatch] selection time spent; pushing {len(chosen)} items")
                    break
                try:
                    city, ep, _records = worker._episode_for(work_item)
                except Exception as exc:  # noqa: BLE001 - one bad episode must not stop the run
                    ref = f"{work_item.source_key}/{work_item.episode_uid}"
                    _log(f"[kaggle-dispatch] skipped {ref}: {exc}")
                    continue
                if not ep.hosted_audio_url:
                    continue
                metadata = worker._telemetry_metadata(work_item)
                estimate = worker._estimate_runtime_seconds(
                    work_item, planned_claim_count=1, metadata=metadata
                )
                admitted, reason = worker._admit_claim(
                    work_item, metadata=metadata, estimated_runtime_seconds=estimate
                )
                if not admitted:
                    ref = f"{work_item.source_key}/{work_item.episode_uid}"
                    _log(f"[kaggle-dispatch] skipped {ref}: {reason}")
                    continue
                default_model = (worker.site_config.get("defaults") or {}).get("asr_model")
                if default_model and city.asr_model != default_model:
                    # The kernel runs the one pinned model; the recipe hash names the city's model.
                    _log(
                        f"[kaggle-dispatch] skipped {work_item.source_key}/{work_item.episode_uid}:"
                        f" city model {city.asr_model!r} is not the default {default_model!r}"
                    )
                    continue
                uid = ep.uid or ep.guid
                if uid == kg.RUN_UID or not kg.INGEST_UID.fullmatch(uid) or uid in (".", ".."):
                    _log(
                        f"[kaggle-dispatch] skipped {work_item.source_key}/{uid!r}: "
                        "uid not ingestable"
                    )
                    continue
                if planned_wall + estimate > wall_budget:
                    phase_state["drained"] = False  # still waiting for a run big enough for it
                    continue  # a shorter item further down may still fit
                recipe = _asr_recipe_hash(city, ep, None)
                entry = kg.KaggleRunItem(
                    source_key=work_item.source_key,
                    uid=uid,
                    audio_url=ep.hosted_audio_url,
                    duration_s=worker._audio_seconds(work_item, metadata),
                    recipe=recipe,
                    key_vtt=_asr_object_key(work_item.source_key, uid, recipe),
                    key_words=_asr_words_object_key(work_item.source_key, uid, recipe),
                    language=city.asr_language or "",
                    compute_type=city.asr_compute_type,
                    beam_size=city.asr_beam_size,
                )
                if not dry_run:
                    if probes >= probe_cap:
                        _log(f"[kaggle-dispatch] lease probe allowance spent ({probes}); stopping")
                        break
                    probes += 1
                    pending_claim = entry
                    held = work_leases.claim(
                        storage,
                        work_item.source_key,
                        work_item.episode_uid,
                        owner=owner,
                        ttl_seconds=settings.lease_ttl_seconds,
                        pipeline_version=_lease_pipeline_version(work_item.work_class),
                        update_index=True,
                        suppress_refusals=True,
                        adopt_terminal=True,
                    )
                    if held is None:
                        pending_claim = None
                        continue
                    claimed.append(entry)
                    pending_claim = None
                chosen.append(entry)
                planned_wall += estimate
                audio_seconds += entry.duration_s

            if not chosen:
                return DispatchResult(
                    "no-work", spendable_seconds=spendable, reason="no admissible items"
                )
            if shuffle is not None:
                shuffle.shuffle(chosen)
            result = DispatchResult(
                "dry-run" if dry_run else "pushed",
                run_id=run_id,
                items=len(chosen),
                planned_wall_seconds=planned_wall,
                planned_audio_seconds=audio_seconds,
                spendable_seconds=spendable,
                selected=[f"{i.source_key}/{i.uid}" for i in chosen],
            )
            if dry_run:
                return result

            reservation_attempted = True
            reserved = reserve_if_available(
                storage,
                owner,
                BACKEND,
                # Reserve the most the kernel may burn (its wall budget), not the estimate: the
                # harvester settles down to the real wall time.
                est=wall_budget * worker._estimated_dollars_per_runtime_second(policy),
                cap=policy.budget.spendable_units,
                max_inflight=policy.dispatch.max_inflight,
                cycle=cycle,
            )
        except BaseException:
            # A claim or the reservation raised (R2 error), or the job was cancelled: hand every
            # lease already taken back instead of holding them for the TTL, and return any
            # reservation.
            _cleanup_pre_submit()
            raise
        if not reserved:
            _abandon_all(worker, owner, claimed)
            return DispatchResult(
                "budget-declined",
                spendable_seconds=spendable,
                reason="ledger refused the reservation",
            )

        expires = int((now + timedelta(seconds=settings.token_ttl_seconds)).timestamp())
        run = kg.KaggleRun(
            run_id=run_id,
            sha=sha,
            owner=owner,
            created_at=kg.now_iso(now),
            deadline_at=kg.now_iso(now + timedelta(seconds=settings.token_ttl_seconds)),
            stop_new_items_at=kg.now_iso(
                now + timedelta(seconds=settings.token_ttl_seconds - DEFAULT_STOP_MARGIN_SECONDS)
            ),
            wall_budget_s=wall_budget,
            token_expires_at=expires,
            kernel_ref=kernel_id,
            items=chosen,
        )

        def rollback(reason: str) -> DispatchResult:
            _abandon_all(worker, owner, claimed)
            try:
                release_reservation(storage, owner, BACKEND, cycle=cycle)
            except Exception as exc:  # noqa: BLE001 - the reaper returns an orphaned reservation
                _log(f"[kaggle-dispatch] release failed for {owner}: {exc}")
            try:
                kg.mutate_runs(storage, lambda runs: runs.update({run_id: _errored(run)}))
            except Exception as exc:  # noqa: BLE001
                _log(f"[kaggle-dispatch] could not record the failed run {run_id}: {exc}")
            return DispatchResult(
                "push-failed",
                run_id=run_id,
                items=len(chosen),
                spendable_seconds=spendable,
                reason=reason,
            )

        push_started = False
        try:
            kg.mutate_runs(storage, lambda runs: runs.update({run_id: run}))
            manifest = kg.build_manifest(
                run,
                model_repo=HF_PREFERRED,
                model_revision=HF_PREFERRED_REVISION,
                constraints_sha256=constraints_sha256,
                audio_origins=[_origin(i.audio_url) for i in chosen],
                asr={
                    "batch_size": worker.config.batch_size,
                    **({"order": "as-given"} if shuffle is not None else {}),
                    "prefetch": {"precompute": precompute},
                },
            )
            storage.put_cas(
                kg.manifest_key(run_id),
                (json.dumps(manifest, sort_keys=True) + "\n").encode(),
                "application/json",
                if_none_match="*",
            )
            token = token_for(ingest_secret, run_id, expires)
            script = kg.embed_manifest(
                script_template, manifest, ingest_url=settings.ingest_url, token=token
            )
            folder = (work_dir or Path(tempfile.mkdtemp(prefix="kaggle-kernel-"))) / run_id
            kg.write_kernel_dir(
                folder, kernel_id=kernel_id, title=kernel_id.split("/")[-1], script_source=script
            )
            # Hard backstop on quota burn: the kernel stops starting items one margin before its
            # wall budget, so the session ends within wall budget + one margin at the latest.
            push_started = True
            cli.push(folder, timeout_seconds=int(wall_budget + DEFAULT_STOP_MARGIN_SECONDS))
        except Exception as exc:  # noqa: BLE001 - any failure here must roll the claims back
            from citypods.security import redact_subprocess_text

            return rollback(redact_subprocess_text(f"{type(exc).__name__}: {exc}"))
        except BaseException:
            # Cancellation before submission leaves nothing running on Kaggle: roll back fully.
            # If the push already started, preserve the leases and run record so harvest/reaper
            # can reconcile work Kaggle may have accepted.
            if not push_started:
                rollback("cancelled before push")
            raise
    finally:
        worker._load_source_records = prev_load
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)

    def mark_pushed(runs: dict[str, kg.KaggleRun]) -> None:
        if run_id in runs:
            runs[run_id].status = "pushed"

    kg.mutate_runs(storage, mark_pushed)
    return result


def _errored(run: kg.KaggleRun) -> kg.KaggleRun:
    run.status = "error"
    return run


def constraints_digest(path: str | Path = "constraints/asr.txt") -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def current_sha() -> str:
    sha = os.environ.get("GITHUB_SHA", "").strip()
    if sha:
        return sha
    return subprocess.run(  # noqa: S603,S607 - fixed argv
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def run_kaggle_dispatch(
    *,
    site_config_path: str = "config/site_config.yml",
    config_dir: str = "config",
    output_dir: str = "docs",
    base_url: str | None = None,
    kernel_id: str | None = None,
    script_path: str = "workers/kaggle-asr/run.py",
    dry_run: bool = False,
    max_items: int | None = None,
    shuffle: bool = False,
    precompute: bool | None = None,
    cli: kg.KaggleCli | None = None,
) -> dict[str, Any]:
    if max_items is not None and max_items < 1:
        raise ValueError(f"max_items must be >= 1, got {max_items}")
    site_config = load_site_config(site_config_path)
    base_url = base_url or site_config.get("base_url", "")
    output = Path(output_dir)
    storage = make_storage(site_config, base_url, output)
    if storage is None or not getattr(storage, "cas_capable", False):
        raise RuntimeError("kaggle dispatch requires CAS-capable routing storage")
    preflight_storage_write(storage, BACKEND)
    kernel = kernel_id or os.environ.get("KAGGLE_KERNEL_ID", "")
    if "/" not in kernel:
        raise RuntimeError("set KAGGLE_KERNEL_ID (or --kernel-id) to <owner>/<slug>")
    secret = os.environ.get("KAGGLE_INGEST_SECRET", "")
    if not secret and not dry_run:
        raise RuntimeError("KAGGLE_INGEST_SECRET is required")
    settings = KaggleSettings.from_site_config(site_config)
    if not settings.ingest_url and not dry_run:
        raise RuntimeError("KAGGLE_INGEST_URL (or compute_backends.kaggle.ingest.url) is required")
    if max_items is not None:
        settings = replace(settings, max_items=max_items)
    template_path = Path(script_path)
    if not template_path.exists():
        raise RuntimeError(f"kernel script not found: {script_path}")
    cities = load_city_configs(config_dir, site_config.get("defaults", {}))
    state_dir = resolve_state_dir(site_config, output)
    pull_state(storage, state_dir)
    worker = ExternalTranscribeWorker(
        config=config_from_env(BACKEND, site_config=site_config),
        site_config=site_config,
        cities=cities,
        state_dir=state_dir,
        storage=storage,
    )
    result = dispatch(
        worker,
        cli or kg.KaggleCli(),
        kernel_id=kernel,
        script_template=template_path.read_text(),
        sha=current_sha(),
        constraints_sha256=constraints_digest(),
        ingest_secret=secret,
        settings=settings,
        dry_run=dry_run,
        allow_after_rejection=os.environ.get("KAGGLE_ALLOW_AFTER_REJECTION") == "1",
        shuffle=random.Random() if shuffle else None,  # noqa: S311 - ordering, not security
        precompute=precompute,
    )
    return result.to_dict()
