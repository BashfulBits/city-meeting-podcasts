"""Tests for the H14 external pull-worker orchestration."""

from __future__ import annotations

import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import citypods.compute.external_worker as ew
from citypods.compute.budget import Budget, cycle_key, month_key
from citypods.compute.external_worker import (
    ExternalTranscribeWorker,
    ExternalWorkerConfig,
    InternalJobTiming,
    InternalTranscribeWorker,
    config_from_env,
)
from citypods.compute.local_process import LocalInferenceWorkerError, ProcessLocalBackend
from citypods.compute.policy import backend_policy
from citypods.config import load_site_config
from citypods.ops.workqueue import (
    BUCKET_DEEP_ARCHIVE,
    BUCKET_FEED_VISIBLE,
    BUCKET_RECENT_ARCHIVE,
    WorkItem,
    load_manifest,
    save_manifest,
)


class _HangingAsr:
    """Module-level fake standing in for ``citypods.asr`` in a real (not thread-faked)
    ``ProcessLocalBackend`` integration test — its ``transcribe`` never returns on its own, so the
    only way the caller unblocks is the worker actually killing the child process."""

    def load_model(self, model, compute_type, cpu_threads):
        return "model"

    def transcribe(
        self, audio_path, model, language, compute_type, beam_size, initial_prompt, cpu_threads
    ):
        time.sleep(30)
        raise AssertionError("should have been terminated before returning")

    def align(self, audio_path, text, model, language, cpu_threads):
        raise NotImplementedError


def _queued(uid: str, *, work_class: str = "transcript-asr") -> WorkItem:
    return WorkItem(
        source_key="src",
        episode_uid=uid,
        work_class=work_class,
        state="queued",
        priority_bucket=BUCKET_FEED_VISIBLE,
    )


def _loop_worker(tmp_path, uids, *, max_claims=1, max_scan=None, work_class="transcript-asr"):
    save_manifest(tmp_path, [_queued(u, work_class=work_class) for u in uids])
    return ExternalTranscribeWorker(
        config=ExternalWorkerConfig(
            backend="modal",
            owner="modal:test",
            max_claims=max_claims,
            max_scan=max_scan,
            work_class=work_class,
        ),
        site_config={
            "defaults": {
                "compute_backends": {"modal": {"monthly_gpu_seconds": 1e9, "max_inflight": 8}}
            }
        },
        cities=[],
        state_dir=tmp_path,
        storage=object(),
    )


def _internal_worker(tmp_path, *, stop_requested=None):
    return InternalTranscribeWorker(
        config=ExternalWorkerConfig(
            backend="github-actions",
            owner="github-actions:test",
            max_claims=1,
            estimated_runtime_seconds_per_audio_second=1.8,
            min_runtime_seconds=180.0,
            device="cpu",
        ),
        site_config={"defaults": {"asr_local_max_duration_hours": 4}},
        cities=[],
        state_dir=tmp_path,
        storage=object(),
        timing=InternalJobTiming(
            start_deadline=None,
            backstop_deadline=None,
            timeout_base_seconds=0.0,
            timeout_per_audio_hour_seconds=0.0,
            timeout_safety_margin=1.0,
            timeout_budget_reserve_seconds=0.0,
        ),
        local_backend=SimpleNamespace(close=lambda: None),
        stop_requested=stop_requested,
    )


def _patch_loop(monkeypatch, worker, *, adopted_uids):
    """Stub out leasing/budget/transcription so run() exercises only the claim-loop bookkeeping.
    ``_run_with_retry`` reports adoption (True) for uids whose artifacts already exist."""
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: object())
    monkeypatch.setattr(ew.work_leases, "release", lambda *a, **k: None)
    monkeypatch.setattr(ew.work_leases, "abandon", lambda *a, **k: None)
    monkeypatch.setattr(ew, "reserve_if_available", lambda *a, **k: True)
    monkeypatch.setattr(ew, "settle_reservation", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_ordered", lambda items: list(items))
    monkeypatch.setattr(worker, "_estimate_gpu_seconds", lambda item: 60.0)
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {})
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)
    monkeypatch.setattr(
        worker,
        "_run_with_retry",
        lambda item, tracker, *, owner: item.episode_uid in adopted_uids,
    )


def test_adopted_items_do_not_consume_max_claims(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=1)
    _patch_loop(monkeypatch, worker, adopted_uids={"a", "b"})

    summary = worker.run()

    # Scans past the two already-done head items to perform the one fresh transcription that
    # ``max_claims=1`` actually asked for, rather than stopping on the first adopted item.
    assert summary.adopted == 2
    assert summary.completed == 3
    assert summary.claimed == 3
    assert summary.failed == 0


def test_max_scan_bounds_stale_manifest_scan(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c", "d", "e"], max_claims=1, max_scan=3)
    _patch_loop(monkeypatch, worker, adopted_uids={"a", "b", "c", "d", "e"})

    summary = worker.run()

    # Every head item is already done; the scan cap stops the run before it walks the whole queue.
    assert summary.claimed == 3
    assert summary.adopted == 3
    assert summary.completed == 3


def test_provider_align_claim_uses_provider_pipeline_version(tmp_path, monkeypatch):
    worker = _loop_worker(
        tmp_path,
        ["a"],
        work_class="provider-transcript-align",
    )
    _patch_loop(monkeypatch, worker, adopted_uids=set())
    versions = []

    def claim(*args, **kwargs):
        versions.append(kwargs["pipeline_version"])
        return object()

    monkeypatch.setattr(ew.work_leases, "claim", claim)

    worker.run()

    assert versions == [f"provider-align:{ew.PROVIDER_ALIGN_PIPELINE_VERSION}"]


def test_config_from_env_reads_max_scan(monkeypatch):
    monkeypatch.delenv("CITYPODS_WORKER_MAX_SCAN", raising=False)
    cfg = config_from_env(
        "modal", site_config={"defaults": {"compute_backends": {"modal": {"max_scan": 12}}}}
    )
    assert cfg.max_scan == 12

    monkeypatch.setenv("CITYPODS_WORKER_MAX_SCAN", "40")
    cfg = config_from_env(
        "modal", site_config={"defaults": {"compute_backends": {"modal": {"max_scan": 12}}}}
    )
    assert cfg.max_scan == 40


def test_config_from_env_max_scan_defaults_none(monkeypatch):
    monkeypatch.delenv("CITYPODS_WORKER_MAX_SCAN", raising=False)
    cfg = config_from_env("modal", site_config={})
    assert cfg.max_scan is None


def test_external_worker_scans_only_feed_visible_transcript_claims(tmp_path):
    save_manifest(
        tmp_path,
        [
            WorkItem(
                source_key="src",
                episode_uid="visible",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
            ),
            WorkItem(
                source_key="src",
                episode_uid="archive",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_DEEP_ARCHIVE,
            ),
            WorkItem(
                source_key="src",
                episode_uid="audio",
                work_class="audio",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
            ),
        ],
    )
    worker = ExternalTranscribeWorker(
        config=ExternalWorkerConfig(backend="modal", owner="modal:test", max_claims=0),
        site_config={},
        cities=[],
        state_dir=tmp_path,
        storage=object(),
    )

    summary = worker.run()

    assert summary.scanned == 0  # max_claims=0 performs no lease probes


def test_effective_max_claims_paces_against_remaining_budget(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=5)
    worker.config = ExternalWorkerConfig(
        backend="modal",
        owner="modal:test",
        max_claims=5,
        min_claims_per_run=1,
        min_runtime_seconds=60.0,
        preferred_days="all",
    )
    worker.site_config = {
        "defaults": {
            "compute_backends": {
                "modal": {
                    "budget": {"monthly_units": 300, "reserve_units": 0},
                    "dispatch": {"max_claims_per_run": 5, "min_claims_per_run": 1},
                }
            }
        }
    }
    worker.storage = SimpleNamespace(cas_capable=True, get_bytes=lambda key: None)
    budget = Budget(month="2026-07")
    # Reserve under the same provider-cycle key a real claim would use (rollover_day_of_month
    # defaults to 1 above), not the bare month key — a bare-month reservation is legacy fossil
    # data and must not be mistaken for this cycle's usage (see budget.py's _cycle_matches).
    budget.reserve("modal:old", "modal", 180.0, cycle=cycle_key(rollover_day_of_month=1))
    monkeypatch.setattr(ew, "load_budget_cas", lambda storage: (budget, None))
    monkeypatch.setattr(ew, "load_worker_telemetry", lambda storage: {"samples": []})
    monkeypatch.setattr(worker, "_remaining_run_slots", lambda now=None: 2)

    cap = worker._effective_max_claims([_queued("a"), _queued("b"), _queued("c")])

    assert cap == 1


def test_effective_max_claims_rolls_budget_month_before_pacing(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=5)
    worker.config = ExternalWorkerConfig(
        backend="modal",
        owner="modal:test",
        max_claims=5,
        min_claims_per_run=1,
        min_runtime_seconds=60.0,
        preferred_days="all",
    )
    worker.site_config = {
        "defaults": {
            "compute_backends": {
                "modal": {
                    "budget": {"monthly_units": 300, "reserve_units": 0},
                    "dispatch": {"max_claims_per_run": 5, "min_claims_per_run": 1},
                }
            }
        }
    }
    worker.storage = SimpleNamespace(cas_capable=True, get_bytes=lambda key: None)
    budget = Budget(month="2026-06")
    budget.reserve("modal:old", "modal", 180.0)
    monkeypatch.setattr(ew, "load_budget_cas", lambda storage: (budget, None))
    monkeypatch.setattr(ew, "load_worker_telemetry", lambda storage: {"samples": []})
    monkeypatch.setattr(worker, "_remaining_run_slots", lambda now=None: 2)

    cap = worker._effective_max_claims([_queued("a"), _queued("b"), _queued("c")])

    assert cap == 2
    assert budget.month == month_key()


def test_effective_max_claims_accounts_for_fixed_run_overhead(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=5)
    worker.config = ExternalWorkerConfig(
        backend="beam",
        owner="beam:test",
        max_claims=5,
        min_claims_per_run=1,
        min_runtime_seconds=60.0,
        fixed_runtime_seconds_per_run=95.0,
        preferred_days="all",
    )
    worker.site_config = {
        "defaults": {
            "compute_backends": {
                "beam": {
                    "budget": {"monthly_units": 400, "reserve_units": 0},
                    "dispatch": {"max_claims_per_run": 5, "min_claims_per_run": 1},
                    "tasks": {"transcript-asr": {"fixed_runtime_seconds_per_run": 95.0}},
                }
            }
        }
    }
    worker.storage = SimpleNamespace(cas_capable=True, get_bytes=lambda key: None)
    monkeypatch.setattr(ew, "load_budget_cas", lambda storage: (Budget(month="2026-07"), None))
    monkeypatch.setattr(ew, "load_worker_telemetry", lambda storage: {"samples": []})
    monkeypatch.setattr(worker, "_remaining_run_slots", lambda now=None: 2)

    cap = worker._effective_max_claims([_queued("a"), _queued("b"), _queued("c")])

    assert cap == 1


def test_effective_max_claims_caps_off_day_fresh_work_while_backlog_remains(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=5)
    worker.config = ExternalWorkerConfig(
        backend="beam",
        owner="beam:test",
        max_claims=5,
        min_claims_per_run=1,
        min_runtime_seconds=60.0,
        preferred_days="odd",
    )
    worker.site_config = {
        "defaults": {
            "compute_backends": {
                "beam": {
                    "budget": {"monthly_units": 1000, "reserve_units": 0},
                    "dispatch": {"max_claims_per_run": 5, "min_claims_per_run": 1},
                }
            }
        }
    }
    worker.storage = SimpleNamespace(cas_capable=True, get_bytes=lambda key: None)
    monkeypatch.setattr(ew, "load_budget_cas", lambda storage: (Budget(month="2026-07"), None))
    monkeypatch.setattr(ew, "load_worker_telemetry", lambda storage: {"samples": []})
    monkeypatch.setattr(worker, "_remaining_run_slots", lambda now=None: 2)
    monkeypatch.setattr(worker, "_is_preferred_day", lambda now=None: False)

    cap = worker._effective_max_claims(
        [_queued("a"), _queued("b"), _queued("c")],
        backlog_present=True,
    )

    assert cap == 1


def test_effective_max_claims_allows_full_off_day_pacing_once_backlog_is_cleared(
    tmp_path, monkeypatch
):
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=5)
    worker.config = ExternalWorkerConfig(
        backend="beam",
        owner="beam:test",
        max_claims=5,
        min_claims_per_run=1,
        min_runtime_seconds=60.0,
        preferred_days="odd",
    )
    worker.site_config = {
        "defaults": {
            "compute_backends": {
                "beam": {
                    "budget": {"monthly_units": 1000, "reserve_units": 0},
                    "dispatch": {"max_claims_per_run": 5, "min_claims_per_run": 1},
                }
            }
        }
    }
    worker.storage = SimpleNamespace(cas_capable=True, get_bytes=lambda key: None)
    monkeypatch.setattr(ew, "load_budget_cas", lambda storage: (Budget(month="2026-07"), None))
    monkeypatch.setattr(ew, "load_worker_telemetry", lambda storage: {"samples": []})
    monkeypatch.setattr(worker, "_remaining_run_slots", lambda now=None: 2)
    monkeypatch.setattr(worker, "_is_preferred_day", lambda now=None: False)

    cap = worker._effective_max_claims(
        [_queued("a"), _queued("b"), _queued("c")],
        backlog_present=False,
    )

    assert cap == 5


def test_off_day_allows_fresh_claims_only(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"])
    worker.config = ExternalWorkerConfig(
        backend="beam",
        owner="beam:test",
        max_claims=1,
        preferred_days="even",
        fresh_within_days=7.0,
    )
    fresh = WorkItem(
        source_key="src",
        episode_uid="fresh",
        work_class="transcript-asr",
        state="queued",
        priority_bucket=BUCKET_FEED_VISIBLE,
        published=datetime(2026, 7, 7, tzinfo=UTC),
    )
    backlog = WorkItem(
        source_key="src",
        episode_uid="old",
        work_class="transcript-asr",
        state="queued",
        priority_bucket=BUCKET_FEED_VISIBLE,
        published=datetime(2026, 6, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(worker, "_is_preferred_day", lambda now=None: False)

    class _FakeDateTime:
        @staticmethod
        def now(_tz=None):
            return datetime(2026, 7, 7, tzinfo=UTC)

    monkeypatch.setattr(ew, "datetime", _FakeDateTime)

    assert worker._preferred_freshness(fresh) is True
    assert worker._preferred_freshness(backlog) is False


def test_external_worker_prefers_long_meetings_for_claim_scan(tmp_path):
    save_manifest(
        tmp_path,
        [
            WorkItem(
                source_key="src",
                episode_uid="short",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
                duration_hours=1.0,
            ),
            WorkItem(
                source_key="src",
                episode_uid="long",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
                duration_hours=5.0,
            ),
        ],
    )
    worker = ExternalTranscribeWorker(
        config=ExternalWorkerConfig(
            backend="modal",
            owner="modal:test",
            max_claims=0,
            prefer_min_duration_hours=4.0,
        ),
        site_config={},
        cities=[],
        state_dir=tmp_path,
        storage=object(),
    )

    summary = worker.run()

    assert summary.scanned == 0  # max_claims=0 performs no lease probes


def test_telemetry_metadata_uses_canonical_duration_fields(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"], max_claims=0)
    city = SimpleNamespace(asr_model="large-v3-turbo", asr_compute_type="int8")
    ep = SimpleNamespace(
        duration=None,
        audio_duration_served=None,
        source_duration_seconds=7200.0,
        served_duration_seconds=5400.0,
        transcript_timeout_attempts=0,
        transcript_timeout_last_attempt=None,
    )
    monkeypatch.setattr(worker, "_episode_for", lambda item: (city, ep, {}))

    metadata = worker._telemetry_metadata(_queued("a"))

    assert metadata["duration_hours"] == pytest.approx(1.5)
    assert metadata["model"] == "large-v3-turbo"
    assert metadata["compute_type"] == "int8"


def test_telemetry_metadata_surfaces_active_timeout_backoff(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"], max_claims=0)
    city = SimpleNamespace(asr_model="large-v3-turbo", asr_compute_type="int8")
    ep = SimpleNamespace(
        duration=None,
        audio_duration_served=None,
        source_duration_seconds=3600.0,
        served_duration_seconds=3600.0,
        transcript_timeout_attempts=2,
        transcript_timeout_last_attempt=datetime.now(UTC).isoformat(),
    )
    monkeypatch.setattr(worker, "_episode_for", lambda item: (city, ep, {}))

    metadata = worker._telemetry_metadata(_queued("a"))

    assert metadata["timeout_backoff_until"] is not None
    assert metadata["timeout_backoff_until"] > datetime.now(UTC)


def test_telemetry_metadata_has_no_backoff_without_timeout_attempts(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"], max_claims=0)
    city = SimpleNamespace(asr_model="large-v3-turbo", asr_compute_type="int8")
    ep = SimpleNamespace(
        duration=None,
        audio_duration_served=None,
        source_duration_seconds=3600.0,
        served_duration_seconds=3600.0,
        transcript_timeout_attempts=0,
        transcript_timeout_last_attempt=None,
    )
    monkeypatch.setattr(worker, "_episode_for", lambda item: (city, ep, {}))

    metadata = worker._telemetry_metadata(_queued("a"))

    assert metadata["timeout_backoff_until"] is None


def test_modal_billing_uses_workspace_report(monkeypatch, tmp_path):
    worker = _loop_worker(tmp_path, ["a"])
    worker.config = replace(worker.config, provider_run_id="fc-123")
    calls = {}

    class FakeBilling:
        def report(self, **kwargs):
            calls.update(kwargs)
            return [SimpleNamespace(object_id="fc-123", cost=1.25)]

    class FakeWorkspace:
        billing = FakeBilling()

        @classmethod
        def from_context(cls):
            return cls()

    monkeypatch.setitem(sys.modules, "modal", SimpleNamespace(Workspace=FakeWorkspace))

    dollars, source = worker._modal_actual_spend(
        started_at=datetime(2026, 8, 10, tzinfo=UTC),
        finished_at=datetime(2026, 8, 10, 0, 1, tzinfo=UTC),
        fallback_run_elapsed_seconds=999.0,
        policy=worker._budget_policy(),
    )

    assert dollars == pytest.approx(1.25)
    assert source == "modal-billing-report"
    assert calls["resolution"] == "h"


def test_config_from_env_uses_site_config_max_claims_by_default(monkeypatch):
    monkeypatch.delenv("CITYPODS_WORKER_MAX_CLAIMS", raising=False)
    cfg = config_from_env(
        "modal",
        site_config={"defaults": {"compute_backends": {"modal": {"max_claims": 3}}}},
    )
    assert cfg.max_claims == 3


def test_config_from_env_env_override_beats_site_config(monkeypatch):
    monkeypatch.setenv("CITYPODS_WORKER_MAX_CLAIMS", "7")
    cfg = config_from_env(
        "beam",
        site_config={"defaults": {"compute_backends": {"beam": {"max_claims": 2}}}},
    )
    assert cfg.max_claims == 7


def test_renewal_thread_renews_lease_during_inference(tmp_path, monkeypatch):
    """The renewal thread must call ``work_leases.renew`` for the held item while inference runs.
    ``_renew_interval`` is shrunk below its 60s floor so this needs no real long transcription."""
    worker = _loop_worker(tmp_path, ["a"])
    monkeypatch.setattr(worker, "_renew_interval", lambda: 0.01)

    renew_calls: list[dict] = []

    def _fake_renew(storage, source_key, uid, *, owner, ttl_seconds, **kw):
        renew_calls.append({"uid": uid, "owner": owner, "ttl_seconds": ttl_seconds})
        return SimpleNamespace(lease_expiry=datetime(2026, 1, 1, tzinfo=UTC))

    monkeypatch.setattr(ew.work_leases, "renew", _fake_renew)

    def _fake_transcribe(item, tracker):  # block until the renewal thread has fired at least once
        for _ in range(200):
            if renew_calls:
                return False
            time.sleep(0.01)
        return False

    monkeypatch.setattr(worker, "_run_transcribe_item", _fake_transcribe)

    adopted = worker._run_with_renewal(_queued("a"), ew.ResourceTracker(), owner="modal:test:0")

    assert adopted is False
    assert renew_calls, "renewal thread never renewed the lease"
    assert renew_calls[0] == {
        "uid": "a",
        "owner": "modal:test:0",
        "ttl_seconds": worker.config.lease_ttl_seconds,
    }


def test_renewal_thread_stops_after_lease_lost(tmp_path, monkeypatch, capsys):
    """When ``work_leases.renew`` returns None (lease lost — owner changed / reaped), the thread
    surfaces it once and stops renewing rather than re-logging every interval for a long job."""
    worker = _loop_worker(tmp_path, ["a"])
    monkeypatch.setattr(worker, "_renew_interval", lambda: 0.01)

    renew_calls: list[int] = []

    def _fake_renew(storage, source_key, uid, *, owner, ttl_seconds, **kw):
        renew_calls.append(1)
        return None  # we no longer hold the lease

    monkeypatch.setattr(ew.work_leases, "renew", _fake_renew)

    def _fake_transcribe(item, tracker):
        for _ in range(200):  # wait until the first (lost) renewal is observed
            if renew_calls:
                break
            time.sleep(0.01)
        time.sleep(0.05)  # leave time for a buggy thread to spam further renewals
        return False

    monkeypatch.setattr(worker, "_run_transcribe_item", _fake_transcribe)

    worker._run_with_renewal(_queued("a"), ew.ResourceTracker(), owner="modal:test:0")

    assert "lease renew skipped src/a (no longer held)" in capsys.readouterr().out
    assert len(renew_calls) == 1  # returned after the first lost-lease observation, no re-spam


def test_budget_decline_abandons_claim_back_to_queued(tmp_path, monkeypatch):
    """A budget/inflight decline must abandon the claim back to ``queued`` (not mark it failed) and
    stop the run — the item stays available for another worker without waiting out the TTL."""
    worker = _loop_worker(tmp_path, ["a", "b"], max_claims=1)
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: object())
    monkeypatch.setattr(worker, "_ordered", lambda items: list(items))
    monkeypatch.setattr(worker, "_estimate_gpu_seconds", lambda item: 60.0)
    monkeypatch.setattr(ew, "reserve_if_available", lambda *a, **k: False)

    abandon_calls: list[dict] = []

    def _fake_abandon(storage, source_key, uid, *, owner, **kw):
        abandon_calls.append({"uid": uid, "owner": owner})
        return True

    monkeypatch.setattr(ew.work_leases, "abandon", _fake_abandon)

    summary = worker.run()

    assert summary.budget_declined == 1
    assert summary.claimed == 1
    assert summary.completed == 0
    assert summary.failed == 0
    assert abandon_calls == [{"uid": "a", "owner": "modal:test:0"}]


def test_admission_decline_never_claims(tmp_path, monkeypatch):
    """A refused item costs no lease write: claiming and handing it back repeated every run."""
    worker = _loop_worker(tmp_path, ["a"], max_claims=1)
    claims: list[object] = []
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: claims.append(a))
    monkeypatch.setattr(worker, "_ordered", lambda items: list(items))
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {})
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(worker, "_admit_claim", lambda *a, **k: (False, "nope"))

    summary = worker.run()

    assert claims == []
    assert summary.claimed == 0
    assert summary.skipped == 1
    assert summary.completed == 0


def test_admit_claim_declines_item_still_in_timeout_backoff(tmp_path):
    """Regression: a locally timed-out item's backoff (transcript_timeout_backoff_until) was
    recorded but never read back, so ``abandon()``'s instant no-TTL requeue let any worker
    (Modal/Beam included, since this is the base-class check) re-claim and re-time-out the same
    poisoned recording every run."""
    worker = _loop_worker(tmp_path, ["a"])
    future = datetime(2030, 1, 1, tzinfo=UTC)

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0, "timeout_backoff_until": future},
        estimated_runtime_seconds=60.0,
    )

    assert admitted is False
    assert "timeout-backoff" in str(reason)


def test_admit_claim_declines_item_still_in_invalid_word_backoff(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])
    future = datetime(2030, 1, 1, tzinfo=UTC)

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0, "invalid_words_backoff_until": future},
        estimated_runtime_seconds=60.0,
    )

    assert admitted is False
    assert "invalid-word-sidecar-backoff" in str(reason)


def test_admit_claim_allows_item_once_backoff_window_has_lapsed(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])
    past = datetime(2020, 1, 1, tzinfo=UTC)

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0, "timeout_backoff_until": past},
        estimated_runtime_seconds=60.0,
    )

    assert (admitted, reason) == (True, None)


def test_admit_claim_allows_item_with_no_recorded_backoff(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0},
        estimated_runtime_seconds=60.0,
    )

    assert (admitted, reason) == (True, None)


def test_admit_claim_quarantines_same_audio_after_decode_failure(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={
            "duration_hours": 1.0,
            "audio_identity": "audio-key",
            "transcript_media_error": "decode",
            "transcript_media_error_audio_identity": "audio-key",
        },
        estimated_runtime_seconds=60.0,
    )

    assert admitted is False
    assert "media-decode-quarantine" in str(reason)


def test_admit_claim_skips_silent_availability_and_no_speech_quarantine(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0, "media_availability_state": "silent"},
        estimated_runtime_seconds=60.0,
    )
    assert admitted is False
    assert reason == "media-availability-silent"

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={
            "duration_hours": 1.0,
            "audio_identity": "audio-key",
            "transcript_media_error": "no-speech",
            "transcript_media_error_audio_identity": "audio-key",
        },
        estimated_runtime_seconds=60.0,
    )
    assert admitted is False
    assert reason == "media-no-speech-quarantine"

    # Replaced audio clears the quarantine naturally.
    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={
            "duration_hours": 1.0,
            "audio_identity": "new-audio-key",
            "transcript_media_error": "no-speech",
            "transcript_media_error_audio_identity": "audio-key",
        },
        estimated_runtime_seconds=60.0,
    )
    assert admitted is True
    assert reason is None


def test_telemetry_metadata_ignores_stale_silent_availability_fingerprint(tmp_path):
    from citypods.availability import MediaAvailability

    worker = _loop_worker(tmp_path, ["a"])
    ep = SimpleNamespace(
        uid="a",
        guid="a",
        audio_key="audio-b",
        hosted_audio_url="https://audio.example/b.m4a",
        media_kind="audio",
        source_duration_seconds=3600.0,
        duration=3600.0,
        served_duration_seconds=None,
        audio_duration_served=None,
        transcript_timeout_attempts=0,
        transcript_timeout_last_attempt=None,
        transcript_invalid_words_attempts=0,
        transcript_invalid_words_last_attempt=None,
        transcript_media_error=None,
        transcript_media_error_last_attempt=None,
        transcript_media_error_audio_identity=None,
        resolved_audio_url=lambda: "https://audio.example/b.m4a",
        media_availability=MediaAvailability(
            state="silent",
            reason="silent",
            profile="default",
            source_fingerprint="stale-fingerprint-from-audio-a",
        ),
    )
    city = SimpleNamespace(asr_model="m", asr_compute_type="int8")
    worker._episode_for = lambda _item: (city, ep, {})

    meta = worker._telemetry_metadata(_queued("a"))
    assert meta["media_availability_state"] is None


def test_selection_episode_for_caches_trimmed_records_without_mutating_source(tmp_path):
    worker = _loop_worker(tmp_path, ["a", "b"])
    source = {
        "a": {
            "uid": "a",
            "guid": "a",
            "title": "A",
            "judging": {"huge": 1},
            "tags": ["x"],
            "generated_chapters": [{"t": 0}],
        },
        "b": {"uid": "b", "guid": "b", "title": "B", "llm_tag_candidates": [1, 2, 3]},
    }
    loads = []

    def load(source_key):
        loads.append(source_key)
        return source

    worker._load_source_records = load
    worker._city_for = lambda _item: SimpleNamespace(asr_model="m", asr_compute_type="int8")

    _city_a, ep_a = worker._selection_episode_for(_queued("a"))
    _city_b, ep_b = worker._selection_episode_for(_queued("b"))

    assert loads == ["src"]
    assert ep_a.uid == "a" and ep_b.uid == "b"
    # Cached copy is trimmed, original dict is untouched.
    cached = worker._selection_records_cache["src"]
    assert "judging" not in cached["a"] and "tags" not in cached["a"]
    assert "generated_chapters" not in cached["a"]
    assert "llm_tag_candidates" not in cached["b"]
    assert "judging" in source["a"] and "tags" in source["a"]

    # Saving invalidates the cache for that source so writers never leave stale selection data.
    worker._save_queued_records("src", source)
    assert "src" not in worker._selection_records_cache


def test_decode_error_classifier_unwraps_local_inference_worker_error():
    # ProcessLocalBackend (the killable local-subprocess ASR backend used on GitHub Actions)
    # can't cross the process boundary with the worker's original exception object — it
    # re-raises a LocalInferenceWorkerError instead. The classifier must look at that wrapper's
    # preserved name/message, not the wrapper's own RuntimeError type, or on-runner decode
    # failures never get quarantined and keep re-failing every run.
    wrapped = LocalInferenceWorkerError("IndexError", "tuple index out of range", "Traceback...")
    assert ew._is_deterministic_media_decode_error(wrapped) is True

    other = LocalInferenceWorkerError("ValueError", "something unrelated", "Traceback...")
    assert ew._is_deterministic_media_decode_error(other) is False

    for name in ("DecoderNotFoundError", "InvalidDataError", "StreamNotFoundError"):
        wrapped = LocalInferenceWorkerError(name, "decode failed", "Traceback...")
        assert ew._is_deterministic_media_decode_error(wrapped) is True


def test_decode_error_classifier_still_matches_direct_exceptions():
    assert ew._is_deterministic_media_decode_error(IndexError("tuple index out of range")) is True
    assert ew._is_deterministic_media_decode_error(ValueError("nope")) is False


def test_rate_limit_classifier_unwraps_direct_and_child_process_errors():
    import requests

    direct = requests.exceptions.HTTPError(
        "429 Client Error: Too Many Requests", response=SimpleNamespace(status_code=429)
    )
    assert ew._is_rate_limited_error(direct) is True
    wrapped = LocalInferenceWorkerError(
        "HTTPError", "429 Client Error: Too Many Requests", "Traceback..."
    )
    assert ew._is_rate_limited_error(wrapped) is True
    assert ew._is_rate_limited_error(ValueError("429 unrelated text")) is False


def test_admit_claim_retries_when_audio_identity_changed(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={
            "duration_hours": 1.0,
            "audio_identity": "new-audio-key",
            "transcript_media_error": "decode",
            "transcript_media_error_audio_identity": "old-audio-key",
        },
        estimated_runtime_seconds=60.0,
    )

    assert (admitted, reason) == (True, None)


def test_internal_worker_admit_claim_inherits_backoff_check(tmp_path):
    """``InternalTranscribeWorker._admit_claim`` must chain to the shared base-class backoff gate,
    not just its own local-duration/backstop checks — otherwise the GitHub worker (the one that
    actually writes the backoff) would be the one worker class that ignores it."""
    worker = _internal_worker(tmp_path)
    future = datetime(2030, 1, 1, tzinfo=UTC)

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0, "timeout_backoff_until": future},
        estimated_runtime_seconds=60.0,
    )

    assert admitted is False
    assert "timeout-backoff" in str(reason)


def test_claim_loop_deferred_claim_does_not_consume_a_max_worked_slot(tmp_path, monkeypatch):
    """Regression: ``ClaimDeferred`` (timeout/stop-requested/backstop-spent) used to increment
    ``worked`` the same as a genuine completed/failed attempt, so with a finite ``max_claims`` a run
    full of timeouts could stop early and report itself "done" without producing any transcripts."""
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=1)
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: object())
    monkeypatch.setattr(ew.work_leases, "abandon", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_ordered", lambda items: list(items))
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {})
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)

    def _always_deferred(item, tracker, *, owner):
        raise ew.ClaimDeferred("timeout")

    monkeypatch.setattr(worker, "_run_with_retry", _always_deferred)

    summary, claims = worker._run_claim_loop(
        [_queued("a"), _queued("b"), _queued("c")],
        max_worked=1,
        should_stop=None,
    )

    assert summary.claimed == 3
    assert summary.deferred == 3
    assert summary.completed == 0
    assert summary.failed == 0
    assert len(claims) == 3


def test_internal_worker_prefers_shorter_known_eligible_recordings(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    monkeypatch.setattr(
        worker,
        "_manifest",
        lambda: [
            WorkItem(
                source_key="src",
                episode_uid="unknown",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
                duration_hours=0.0,
            ),
            WorkItem(
                source_key="src",
                episode_uid="too-long",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
                duration_hours=5.0,
            ),
            WorkItem(
                source_key="src",
                episode_uid="mid",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
                duration_hours=2.0,
            ),
            WorkItem(
                source_key="src",
                episode_uid="short",
                work_class="transcript-asr",
                state="queued",
                priority_bucket=BUCKET_FEED_VISIBLE,
                duration_hours=1.0,
            ),
        ],
    )

    candidates = worker._base_candidates()

    assert [item.episode_uid for item in candidates] == ["short", "mid"]


def test_transcribe_worker_defers_asr_comparisons_until_normal_asr_is_empty(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    normal = WorkItem(
        source_key="src",
        episode_uid="normal",
        work_class="transcript-asr",
        state="queued",
        priority_bucket=BUCKET_FEED_VISIBLE,
        duration_hours=1.0,
    )
    comparison = WorkItem(
        source_key="src",
        episode_uid="comparison",
        work_class="transcript-asr-comparison",
        state="queued",
        priority_bucket=BUCKET_FEED_VISIBLE,
        duration_hours=1.0,
    )
    monkeypatch.setattr(worker, "_manifest", lambda: [normal, comparison])
    assert worker._base_candidates() == [normal]

    monkeypatch.setattr(worker, "_manifest", lambda: [comparison])
    assert worker._base_candidates() == [comparison]


def test_internal_worker_declines_claim_that_cannot_finish_before_backstop(tmp_path):
    worker = _internal_worker(tmp_path)
    worker.timing = InternalJobTiming(
        start_deadline=None,
        backstop_deadline=time.monotonic() + 60.0,
        timeout_base_seconds=0.0,
        timeout_per_audio_hour_seconds=0.0,
        timeout_safety_margin=1.0,
        timeout_budget_reserve_seconds=0.0,
    )

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0},
        estimated_runtime_seconds=120.0,
    )

    assert admitted is False
    assert "insufficient-backstop" in str(reason)


def test_internal_worker_admission_uses_scheduled_handoff_before_backstop(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    monkeypatch.setattr(ew.time, "monotonic", lambda: 100.0)
    worker.timing = InternalJobTiming(
        start_deadline=250.0,
        handoff_deadline=200.0,
        handoff_reserve_seconds=10.0,
        backstop_deadline=400.0,
        timeout_base_seconds=0.0,
        timeout_per_audio_hour_seconds=0.0,
        timeout_safety_margin=1.0,
        timeout_budget_reserve_seconds=0.0,
    )

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0},
        estimated_runtime_seconds=91.0,
    )
    assert admitted is False
    assert "insufficient-backstop" in str(reason)

    admitted, reason = worker._admit_claim(
        _queued("a"),
        metadata={"duration_hours": 1.0},
        estimated_runtime_seconds=90.0,
    )
    assert (admitted, reason) == (True, None)


def test_internal_timing_without_handoff_keeps_backstop_only(monkeypatch):
    monkeypatch.setattr(ew.time, "monotonic", lambda: 100.0)
    timing = InternalJobTiming(
        start_deadline=None,
        backstop_deadline=200.0,
        timeout_base_seconds=0.0,
        timeout_per_audio_hour_seconds=0.0,
        timeout_safety_margin=1.0,
        timeout_budget_reserve_seconds=0.0,
    )
    assert timing.estimated_fits_backstop(100.0) == (True, 100.0)


def test_internal_worker_align_passes_timed_segments_to_local_inference(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    captured = {}
    result = object()

    def _capture(item, ep, job, tracker):
        captured["job"] = job
        return result

    monkeypatch.setattr(worker, "_run_local_inference_with_timeout", _capture)
    city = SimpleNamespace(
        asr_model="large-v3-turbo",
        asr_alignment_model="WAV2VEC2_ASR_BASE_960H",
        asr_language="en",
        asr_compute_type="int8",
    )
    ep = SimpleNamespace(uid="a", guid="a", duration=3600.0)
    timed_segments = [{"start": 2.0, "end": 5.0, "text": "Hello world"}]

    actual = worker._align_provider_text(
        _queued("a"),
        city,
        ep,
        tmp_path / "audio.m4a",
        "Hello world",
        "recipe",
        ew.ResourceTracker(),
        timed_segments=timed_segments,
    )

    assert actual is result
    assert captured["job"].inputs["timed_segments"] == timed_segments
    assert captured["job"].inputs["model"] == "WAV2VEC2_ASR_BASE_960H"


def test_provider_align_logs_per_file_realtime_speed(tmp_path, capsys):
    worker = _loop_worker(tmp_path, ["a"])
    item = _queued("a", work_class="provider-transcript-align")
    ep = SimpleNamespace(
        duration=3600.0,
        source_duration_seconds=None,
        served_duration_seconds=None,
        audio_duration_served=None,
    )

    worker._log_alignment_speed(item, ep, time.monotonic() - 2.0)

    output = capsys.readouterr().out
    assert "provider-align done src/a" in output
    assert "audio_s=3600.0" in output
    assert "elapsed_s=" in output
    assert "realtime_x=" in output


def test_provider_align_ineligible_routes_future_manifest_to_asr():
    ep = SimpleNamespace(
        provider_transcript={"candidate": {"key": "provider.txt", "status": "candidate"}}
    )

    ew._mark_provider_align_ineligible(ep, "recipe", "alignment-window-or-coverage")

    candidate = ep.provider_transcript["candidate"]
    assert candidate["align_ineligible_pipeline_version"] == "provider-align:7"
    assert candidate["align_ineligible_reason"] == "alignment-window-or-coverage"
    assert candidate["align_spec_hash"] == "recipe"


def test_oversized_provider_align_emits_actions_notice(capsys):
    exc = ew.AlignmentQualityError("alignment section is too long: 601.0s > 600.0s")

    ew._note_oversized_alignment_section("github-actions", exc)

    assert (
        "::notice title=Provider-align section too long::"
        "alignment section is too long: 601.0s > 600.0s"
    ) in capsys.readouterr().out


def test_external_worker_align_uses_alignment_model(monkeypatch, tmp_path):
    worker = _loop_worker(tmp_path, ["a"])
    captured = {}
    result = object()

    def _align(audio_path, text, model, language, cpu_threads, compute_type, **kwargs):
        captured.update(
            audio_path=audio_path,
            text=text,
            model=model,
            language=language,
            cpu_threads=cpu_threads,
            compute_type=compute_type,
            kwargs=kwargs,
        )
        return result

    import citypods.asr as asr_mod

    monkeypatch.setattr(asr_mod, "align", _align)
    city = SimpleNamespace(
        asr_model="large-v3-turbo",
        asr_alignment_model="WAV2VEC2_ASR_BASE_960H",
        asr_language="en",
        asr_compute_type="int8",
    )

    actual = worker._align_provider_text(
        _queued("a"),
        city,
        SimpleNamespace(uid="a", guid="a", duration=60.0),
        tmp_path / "audio.m4a",
        "Hello world",
        "recipe",
        ew.ResourceTracker(),
    )

    assert actual is result
    assert captured["model"] == "WAV2VEC2_ASR_BASE_960H"


def test_internal_worker_timeout_records_backoff_and_defers(tmp_path, monkeypatch):
    terminated = {"value": False}
    timeout_markers: list[str] = []

    class _FakeLocalBackend:
        def run_inference(self, job):
            assert job.task == "transcribe"
            for _ in range(200):
                if terminated["value"]:
                    raise ew.InferenceProcessTerminated("terminated")
                time.sleep(0.01)
            raise AssertionError("timeout path never terminated the local backend")

        def terminate_active(self):
            terminated["value"] = True

        def close(self):
            return None

    worker = InternalTranscribeWorker(
        config=ExternalWorkerConfig(
            backend="github-actions",
            owner="github-actions:test",
            max_claims=1,
            device="cpu",
            cpu_threads=1,
        ),
        site_config={"defaults": {"asr_local_max_duration_hours": 4}},
        cities=[],
        state_dir=tmp_path,
        storage=object(),
        timing=InternalJobTiming(
            start_deadline=None,
            backstop_deadline=None,
            timeout_base_seconds=0.05,
            timeout_per_audio_hour_seconds=0.0,
            timeout_safety_margin=1.0,
            timeout_budget_reserve_seconds=0.0,
        ),
        local_backend=_FakeLocalBackend(),
        stop_requested=lambda: False,
    )
    city = SimpleNamespace(
        asr_model="large-v3-turbo",
        asr_language="en",
        asr_compute_type="int8",
        asr_beam_size=5,
    )
    ep = SimpleNamespace(uid="a", guid="a", duration=3600.0)
    monkeypatch.setattr(ew, "episode_duration_hours", lambda ep: (1.0, "source"))
    monkeypatch.setattr(ew, "_asr_recipe_hash", lambda *a, **k: "recipe")
    monkeypatch.setattr(
        worker,
        "_record_timeout_backoff",
        lambda item: timeout_markers.append(item.episode_uid),
    )

    with pytest.raises(ew.ClaimDeferred, match="timeout"):
        worker._transcribe_fresh(
            _queued("a"),
            city,
            ep,
            tmp_path / "audio.m4a",
            ew.ResourceTracker(),
        )

    assert terminated["value"] is True
    assert timeout_markers == ["a"]


@pytest.mark.skipif(
    "spawn" not in __import__("multiprocessing").get_all_start_methods(),
    reason="requires the spawn start method",
)
def test_internal_worker_transcribe_fresh_kills_a_real_subprocess_on_timeout(tmp_path, monkeypatch):
    """End-to-end companion to test_internal_worker_timeout_records_backoff_and_defers: that test
    fakes ``local_backend`` with a thread, so it never exercises the actual killable-subprocess
    mechanism (``ProcessLocalBackend``) the timeout guard depends on in production. This wires a
    real one in so the polling loop in ``_transcribe_fresh`` is proven against a genuine spawned
    child process, not a stand-in. Uses ``start_method="spawn"`` (the default `run_internal_worker`
    actually ships, not ``"fork"``): ``_infer`` runs alongside a lease-renewal thread, and forking a
    multi-threaded process is the classic fork-safety hazard (inherited locked resources) spawn
    exists to avoid, so a fork-based test would validate a different, accidentally-safer config."""
    local_backend = ProcessLocalBackend(start_method="spawn", asr=_HangingAsr())
    timeout_markers: list[str] = []
    worker = InternalTranscribeWorker(
        config=ExternalWorkerConfig(
            backend="github-actions",
            owner="github-actions:test",
            max_claims=1,
            device="cpu",
            cpu_threads=1,
        ),
        site_config={"defaults": {"asr_local_max_duration_hours": 4}},
        cities=[],
        state_dir=tmp_path,
        storage=object(),
        timing=InternalJobTiming(
            start_deadline=None,
            backstop_deadline=None,
            timeout_base_seconds=0.2,
            timeout_per_audio_hour_seconds=0.0,
            timeout_safety_margin=1.0,
            timeout_budget_reserve_seconds=0.0,
        ),
        local_backend=local_backend,
        stop_requested=lambda: False,
    )
    city = SimpleNamespace(
        asr_model="large-v3-turbo",
        asr_language="en",
        asr_compute_type="int8",
        asr_beam_size=5,
    )
    ep = SimpleNamespace(uid="a", guid="a", duration=3600.0)
    monkeypatch.setattr(ew, "episode_duration_hours", lambda ep: (1.0, "source"))
    monkeypatch.setattr(ew, "_asr_recipe_hash", lambda *a, **k: "recipe")
    monkeypatch.setattr(
        worker,
        "_record_timeout_backoff",
        lambda item: timeout_markers.append(item.episode_uid),
    )

    try:
        with pytest.raises(ew.ClaimDeferred, match="timeout"):
            worker._transcribe_fresh(
                _queued("a"),
                city,
                ep,
                tmp_path / "audio.m4a",
                ew.ResourceTracker(),
            )

        assert timeout_markers == ["a"]
        # The killed worker was actually replaced, not left wedged: a fresh child (or none until
        # the next call) is usable, not the same process still busy in the 30s sleep.
        assert local_backend._process is None or not local_backend._process.is_alive()
    finally:
        local_backend.close()


def _patch_transcribe_item(monkeypatch, worker, *, exists):
    """Stub the artifact/record plumbing around ``_run_transcribe_item`` so a test can drive either
    the adopted (``exists=True``) or the fresh-transcription (``exists=False``) branch without real
    audio, a model, or storage. Returns the captured ``push_records_merged`` call list."""
    ep = SimpleNamespace(uid="a", hosted_audio_url="https://audio/a.m4a")
    city = SimpleNamespace(
        asr_model="large-v3-turbo",
        asr_language="en",
        asr_compute_type="int8",
        asr_beam_size=5,
    )
    monkeypatch.setattr(worker, "_episode_for", lambda item: (city, ep, {}))
    monkeypatch.setattr(ew, "_asr_recipe_hash", lambda *a, **k: "recipe")
    monkeypatch.setattr(ew, "_asr_object_key", lambda *a, **k: "asr-key")
    monkeypatch.setattr(ew, "_asr_words_object_key", lambda *a, **k: "words-key")
    monkeypatch.setattr(ew, "_adopt_asr_keys", lambda *a, **k: None)
    monkeypatch.setattr(ew, "_download_audio_file", lambda *a, **k: None)
    monkeypatch.setattr(
        worker,
        "_model_with_workers",
        lambda city, tracker=None, *, num_workers=1: object(),
    )
    valid_words = b'{"segments":[{"words":[{"w":"ok","s":0,"e":1}]}]}'
    monkeypatch.setattr(
        ew, "transcribe", lambda *a, **k: SimpleNamespace(vtt=b"WEBVTT", words=valid_words)
    )
    monkeypatch.setattr(ew, "episode_to_record", lambda e: {"uid": e.uid})
    monkeypatch.setattr(ew, "save_records", lambda *a, **k: None)
    worker.storage = SimpleNamespace(
        exists=lambda key: exists,
        get_file=lambda key, path: path.write_bytes(valid_words) or True,
        put_file=lambda key, path, mime: f"https://cdn/{key}",
    )

    push_calls: list[dict] = []

    def _fake_push(
        storage,
        state_dir,
        sources,
        *,
        protected_blocks,
        lane=None,
        owned_uids,
        raise_on_transient=False,
    ):
        push_calls.append({"sources": sources, "owned_uids": owned_uids})
        return 1

    monkeypatch.setattr(ew, "push_records_merged", _fake_push)
    return push_calls


def test_fresh_transcription_pushes_owned_record(tmp_path, monkeypatch):
    """Regression (GH#706): a fresh transcription MUST push its owned transcript block back to
    canonical storage. A stray ``return`` once orphaned the ``push_records_merged`` call, so the
    artifact landed but the record silently lost its ``transcript`` block on every external run.

    GH#1019: the push is now batched rather than immediate, so this exercises the explicit
    end-of-run-style flush a caller (``run()``) always performs."""
    worker = _loop_worker(tmp_path, ["a"])
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=False)

    adopted = worker._run_transcribe_item(_queued("a"), ew.ResourceTracker())
    assert push_calls == [], "a single item under the batch bounds must not push immediately"
    worker._flush_pending_transcripts()

    assert adopted is False
    assert push_calls == [{"sources": ["src"], "owned_uids": {"src": frozenset({"a"})}}], (
        "fresh transcription did not durably push its owned transcript record once flushed"
    )


def test_adopted_item_pushes_owned_record(tmp_path, monkeypatch):
    """Adoption (artifacts already in storage) must also push the record: the local ``save_records``
    only touches the ephemeral worker filesystem, so without the push an adopted item stays
    record-less. The push runs after the adopt/transcribe join and returns the adoption flag."""
    worker = _loop_worker(tmp_path, ["a"])
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=True)

    adopted = worker._run_transcribe_item(_queued("a"), ew.ResourceTracker())
    worker._flush_pending_transcripts()

    assert adopted is True
    assert push_calls == [{"sources": ["src"], "owned_uids": {"src": frozenset({"a"})}}]


def test_asr_comparison_does_not_replace_the_served_provider_transcript(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"])
    _patch_transcribe_item(monkeypatch, worker, exists=True)
    worker.storage.public_url = lambda key: f"https://cdn/{key}"
    ep = SimpleNamespace(
        transcript_key="provider-key",
        transcript_selection="provider-aligned",
    )

    worker._store_asr_comparison(ep, "asr-key", "words-key", "recipe")

    assert ep.transcript_key == "provider-key"
    assert ep.transcript_selection == "provider-aligned"
    assert ep.transcript_asr_comparison["key"] == "asr-key"


def test_provider_align_worker_materializes_a_link_only_provider_source(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"])
    objects: dict[str, bytes] = {}

    class _Storage:
        def exists(self, key):
            return key in objects

        def put_file(self, key, path, _mime):
            objects[key] = path.read_bytes()
            return self.public_url(key)

        @staticmethod
        def public_url(key):
            return f"https://cdn/{key}"

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def get(_url, timeout):
            assert timeout == 30
            return SimpleNamespace(status_code=200, content=b"Provided transcript wording")

    worker.storage = _Storage()
    ep = SimpleNamespace(
        uid="a",
        guid="g",
        links={"transcript": "https://provider.example/transcript.txt"},
        provider_transcript={},
    )
    validated = []
    monkeypatch.setattr(ew, "make_session", lambda: _Session())
    monkeypatch.setattr(
        ew, "validate_source_url", lambda url, **kwargs: validated.append((url, kwargs))
    )

    artifact = worker._fetch_provider_source(
        WorkItem(source_key="src", episode_uid="a", work_class="provider-transcript-align"), ep
    )

    assert validated == [("https://provider.example/transcript.txt", {"resolve": True})]
    assert artifact["format"] == "txt"
    assert objects[artifact["key"]] == b"Provided transcript wording"
    assert ep.provider_transcript["candidate"]["key"] == artifact["key"]


def test_transcript_batch_coalesces_multiple_items_into_one_push(tmp_path, monkeypatch):
    """GH#1019: several successful items for the same source must coalesce into a single
    push_records_merged() call instead of one whole-source fetch+merge+put per episode."""
    worker = _loop_worker(tmp_path, ["a", "b", "c"])
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=False)

    for uid in ("a", "b", "c"):
        worker._run_transcribe_item(_queued(uid), ew.ResourceTracker())
    assert push_calls == [], "batch below both size and age bounds must not flush yet"

    worker._flush_pending_transcripts()

    assert push_calls == [
        {"sources": ["src"], "owned_uids": {"src": frozenset({"a", "b", "c"})}}
    ], "three episodes on one source should coalesce into a single push"


def test_transcript_batch_flushes_at_size_bound(tmp_path, monkeypatch):
    """GH#1019: the batch flushes on its own once it reaches ``_TRANSCRIPT_BATCH_MAX_ITEMS``,
    without needing an explicit caller-side flush."""
    uids = [chr(ord("a") + i) for i in range(ew._TRANSCRIPT_BATCH_MAX_ITEMS)]
    worker = _loop_worker(tmp_path, uids)
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=False)

    for uid in uids:
        worker._run_transcribe_item(_queued(uid), ew.ResourceTracker())

    assert len(push_calls) == 1
    assert push_calls[0]["owned_uids"] == {"src": frozenset(uids)}
    assert worker._pending_transcript_records == {}


def test_transcript_batch_flushes_at_age_bound(tmp_path, monkeypatch):
    """GH#1019: a single slow-arriving item still flushes once ``_TRANSCRIPT_BATCH_MAX_SECONDS``
    has elapsed, so a quiet source isn't held open indefinitely waiting for a fifth episode."""
    worker = _loop_worker(tmp_path, ["a"])
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=False)
    monkeypatch.setattr(
        ew.time, "monotonic", lambda: 10_000.0 + ew._TRANSCRIPT_BATCH_MAX_SECONDS + 1
    )
    worker._pending_transcript_since = 10_000.0

    worker._run_transcribe_item(_queued("a"), ew.ResourceTracker())

    assert push_calls == [{"sources": ["src"], "owned_uids": {"src": frozenset({"a"})}}]


def test_transcript_batch_survives_realistic_per_item_gaps(tmp_path, monkeypatch):
    """Regression: an earlier ``_TRANSCRIPT_BATCH_MAX_SECONDS`` (120s) was shorter than every
    backend's own ``min_runtime_seconds`` floor (180-240s, config/site_config.yml) — every
    transcription takes at least that long, so the age bound tripped after just the second queued
    item and the batch never reached its size cap in practice. Simulates the worst-case realistic
    gap (240s between each item completing) across a full batch and asserts it still coalesces to
    one push, not one-per-item."""
    uids = [chr(ord("a") + i) for i in range(ew._TRANSCRIPT_BATCH_MAX_ITEMS)]
    worker = _loop_worker(tmp_path, uids)
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=False)
    clock = {"t": 10_000.0}
    monkeypatch.setattr(ew.time, "monotonic", lambda: clock["t"])

    for uid in uids:
        worker._run_transcribe_item(_queued(uid), ew.ResourceTracker())
        clock["t"] += 240.0  # the slowest backend's min_runtime_seconds floor

    assert len(push_calls) == 1, (
        "realistic per-item gaps must not fragment the batch below its own size cap"
    )
    assert push_calls[0]["owned_uids"] == {"src": frozenset(uids)}


def test_transcript_batch_retains_pending_records_on_failed_flush(tmp_path, monkeypatch):
    """GH#1019: the whole batching design leans on a failed flush leaving records queued rather than
    dropping them, so a later flush (in-process) retries the same records instead of silently losing
    them. A push that raises must not clear ``_pending_transcript_records``; the next flush attempt
    then succeeds and clears it, proving the retry path is genuinely idempotent, not untested."""
    worker = _loop_worker(tmp_path, ["a"])
    _patch_transcribe_item(monkeypatch, worker, exists=False)
    attempts = {"n": 0}

    def _flaky_push(
        storage,
        state_dir,
        sources,
        *,
        protected_blocks,
        lane=None,
        owned_uids,
        raise_on_transient=False,
    ):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("transient push failure")
        return len(sources)

    monkeypatch.setattr(ew, "push_records_merged", _flaky_push)

    worker._run_transcribe_item(_queued("a"), ew.ResourceTracker())
    assert worker._pending_transcript_records != {}, "queuing must not have flushed yet"

    with pytest.raises(RuntimeError, match="transient push failure"):
        worker._flush_pending_transcripts()
    assert worker._pending_transcript_records == {"src": {"a": {"uid": "a"}}}, (
        "a failed flush must leave the batch queued for the next attempt to retry"
    )

    worker._flush_pending_transcripts()
    assert worker._pending_transcript_records == {}, "a subsequent successful flush must clear it"
    assert attempts["n"] == 2


def test_run_flushes_pending_transcripts_at_end_of_run(tmp_path, monkeypatch):
    """GH#1019: ``run()`` must drain any still-pending batch before returning, even if it never hit
    the size/age bound, so a short run's completions aren't left unpushed in memory. Uses an empty
    candidate manifest so the claim loop itself does nothing — only the end-of-run flush matters."""
    from tests._cas_fake import MemCAS

    worker = _loop_worker(tmp_path, [])
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=False)
    worker.storage = storage = MemCAS()
    wl = ew.work_leases
    wl.claim(
        storage,
        "src",
        "a",
        owner="modal:test:0",
        ttl_seconds=600,
        pipeline_version=ew.ASR_PIPELINE_VERSION,
    )
    worker._claim_owner_by_uid[("src", "a")] = "modal:test:0"
    worker._pending_transcript_records = {"src": {"a": {"uid": "a"}}}

    worker.run()

    assert push_calls == [{"sources": ["src"], "owned_uids": {"src": frozenset({"a"})}}]
    assert worker._pending_transcript_records == {}
    # The end-of-run drain settles the claim once both the record and the budget are durable.
    assert wl.read_lease(storage, "src", "a")[0].state == "done"
    assert worker._pending_lease_settles == []


def test_benchmark_transcription_skips_record_persist(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"])
    push_calls = _patch_transcribe_item(monkeypatch, worker, exists=False)

    adopted = worker._run_transcribe_item(
        _queued("a"),
        ew.ResourceTracker(),
        persist_results=False,
    )

    assert adopted is False
    assert push_calls == []


def test_model_cache_keys_num_workers(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, [])
    worker.config = ExternalWorkerConfig(
        backend="modal",
        owner="modal:test",
        cpu_threads=4,
        device="cuda",
    )
    city = SimpleNamespace(asr_model="large-v3-turbo", asr_compute_type="float16")
    loads: list[dict] = []

    class _FakeWhisperModel:
        def __init__(self, model_source, *, device, compute_type, cpu_threads, num_workers):
            loads.append(
                {
                    "model_source": model_source,
                    "device": device,
                    "compute_type": compute_type,
                    "cpu_threads": cpu_threads,
                    "num_workers": num_workers,
                }
            )

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        SimpleNamespace(WhisperModel=_FakeWhisperModel),
    )

    model_a = worker._model_with_workers(city, num_workers=1)
    model_b = worker._model_with_workers(city, num_workers=1)
    model_c = worker._model_with_workers(city, num_workers=2)

    assert model_a is model_b
    assert model_c is not model_a
    assert [row["num_workers"] for row in loads] == [1, 2]


def test_characterization_filters_to_requested_uids(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c"], max_claims=3)
    worker.config = ExternalWorkerConfig(
        backend="modal",
        owner="modal:test",
        max_claims=3,
    )
    claimed: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        ew.work_leases,
        "claim",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("benchmark path must not claim")),
    )
    monkeypatch.setattr(ew.work_leases, "release", lambda *a, **k: None)
    monkeypatch.setattr(ew.work_leases, "abandon", lambda *a, **k: None)
    monkeypatch.setattr(
        ew,
        "reserve_if_available",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("benchmark path must not reserve")),
    )
    monkeypatch.setattr(
        ew,
        "settle_reservation",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("benchmark path must not settle")),
    )
    monkeypatch.setattr(worker, "_estimate_gpu_seconds", lambda item: 60.0)
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {})
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)
    monkeypatch.setattr(worker, "_city_for", lambda item: SimpleNamespace())
    monkeypatch.setattr(
        worker,
        "_model_with_workers",
        lambda city, tracker=None, *, num_workers=1: object(),
    )

    def _fake_run(item, tracker, *, model_num_workers=1, persist_results=True, allow_adopt=True):
        claimed.append((item.episode_uid, persist_results, allow_adopt))
        return False

    monkeypatch.setattr(worker, "_run_transcribe_item", _fake_run)

    summary = ew._run_characterization(
        worker,
        mode="sequential",
        claim_count=2,
        concurrency=1,
        source_keys=("src",),
        episode_uids=("b", "c"),
        persist_results=False,
    )

    assert summary["claimed"] == 2
    assert summary["requested_episode_uids"] == ["b", "c"]
    assert summary["persist_results"] is False
    assert sorted(claimed) == [("b", False, False), ("c", False, False)]


def test_characterization_targets_archive_and_finished_for_benchmark(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, [], max_claims=2)
    save_manifest(
        tmp_path,
        [replace(_queued("a"), priority_bucket=BUCKET_DEEP_ARCHIVE, state="done")],
    )
    claimed: list[str] = []
    monkeypatch.setattr(
        ew.work_leases,
        "claim",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("benchmark path must not claim")),
    )
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {})
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)
    monkeypatch.setattr(worker, "_city_for", lambda item: SimpleNamespace())
    monkeypatch.setattr(
        worker,
        "_model_with_workers",
        lambda city, tracker=None, *, num_workers=1: object(),
    )

    def _fake_run(item, tracker, *, model_num_workers=1, persist_results=True, allow_adopt=True):
        claimed.append(item.episode_uid)
        return False

    monkeypatch.setattr(worker, "_run_transcribe_item", _fake_run)

    summary = ew._run_characterization(
        worker,
        mode="sequential",
        claim_count=2,
        concurrency=1,
        source_keys=(),
        episode_uids=("a",),
        persist_results=False,
    )

    assert summary["scanned"] == 1
    assert summary["claimed"] == 1
    assert claimed == ["a"]


def test_characterization_no_persist_skips_claims_even_without_targeting(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b"], max_claims=2)
    worker.config = ExternalWorkerConfig(
        backend="modal",
        owner="modal:test",
        max_claims=2,
    )
    claimed: list[str] = []
    monkeypatch.setattr(
        ew.work_leases,
        "claim",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("benchmark path must not claim")),
    )
    monkeypatch.setattr(
        ew,
        "reserve_if_available",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("benchmark path must not reserve")),
    )
    monkeypatch.setattr(
        ew,
        "settle_reservation",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("benchmark path must not settle")),
    )
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {})
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)
    monkeypatch.setattr(worker, "_city_for", lambda item: SimpleNamespace())
    monkeypatch.setattr(
        worker,
        "_model_with_workers",
        lambda city, tracker=None, *, num_workers=1: object(),
    )

    def _fake_run(item, tracker, *, model_num_workers=1, persist_results=True, allow_adopt=True):
        claimed.append(item.episode_uid)
        return False

    monkeypatch.setattr(worker, "_run_transcribe_item", _fake_run)

    summary = ew._run_characterization(
        worker,
        mode="sequential",
        claim_count=2,
        concurrency=1,
        source_keys=(),
        episode_uids=(),
        persist_results=False,
    )

    assert summary["claimed"] == 2
    assert sorted(claimed) == ["a", "b"]


@pytest.mark.parametrize("internal", [False, True])
def test_storage_outage_defers_claim_and_requeues_without_failure(tmp_path, monkeypatch, internal):
    worker = _internal_worker(tmp_path) if internal else _loop_worker(tmp_path, ["a"])
    abandoned = []
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: object())
    monkeypatch.setattr(ew.work_leases, "abandon", lambda *a, **k: abandoned.append((a, k)))
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {"duration_hours": 1.0})
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)
    attempts = []

    def unavailable(item, tracker, *, owner):
        attempts.append(item)
        raise ew.StorageReadUnavailable("transcripts/provider.txt", TimeoutError("storage outage"))

    monkeypatch.setattr(worker, "_run_with_renewal", unavailable)
    summary, claims = worker._run_claim_loop([_queued("a")], max_worked=1, should_stop=None)

    assert len(attempts) == 1  # storage retries are already exhausted by the adapter
    assert len(abandoned) == 1
    assert abandoned[0][1]["update_index"] is True
    assert summary.deferred == 1
    assert summary.failed == summary.completed == 0
    assert claims[0].outcome == "deferred"


@pytest.mark.parametrize("internal", [False, True])
@pytest.mark.parametrize("cap", [0, 3])
@pytest.mark.parametrize("state", ["failed", "leased"])
def test_scan_cap_bounds_real_terminal_lease_reads(tmp_path, monkeypatch, internal, cap, state):
    from tests._cas_fake import MemCAS

    worker = _internal_worker(tmp_path) if internal else _loop_worker(tmp_path, [])
    worker.config = replace(worker.config, max_scan=cap)
    worker.storage = storage = MemCAS()
    # Admission comes before the lease probe, so the records must admit the item.
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {"duration_hours": 1.0})
    items = [_queued(str(i)) for i in range(100)]
    for item in items:
        lease = ew.work_leases.WorkLease(
            source_key=item.source_key,
            uid=item.episode_uid,
            state=state,
            lease_expiry=datetime(2030, 1, 1, tzinfo=UTC) if state == "leased" else None,
            pipeline_version=ew._lease_pipeline_version(item.work_class),
        )
        storage.put_cas(
            ew.work_leases.lease_key(item.source_key, item.episode_uid),
            ew.work_leases._serialize(lease),
            "application/json",
        )
    writes_before = storage.class_a

    summary, claims = worker._run_claim_loop(items, max_worked=1, should_stop=None)

    # R2B-01's read bound survives in both modes: refusals are still capped, they just stop
    # spending the *claim* budget for internal workers, which get a bounded refusal allowance on
    # top of it (2026-12-03: 256 probes, 0 claims, 4-minute runs).
    # No claim is ever acquired in this fixture, so an internal worker performs exactly its
    # refusal allowance and never touches the claim budget at all.
    expected_reads = cap if not internal else ew._INTERNAL_SKIP_ALLOWANCE_FACTOR * cap
    # R2B-02: a *terminal* refusal also records a suppression entry (one bucket read + one CAS
    # write per refusal) so the same finished item is not probed again next run; a merely held
    # lease seeds nothing. The bound is still proportional to the configured budget, never to the
    # 100-item backlog.
    terminal = state == "failed"  # a same-recipe done lease is adopted now, not refused
    # The scan pays one fixed snapshot read of ``SUPPRESSION_BUCKET_COUNT`` buckets up front
    # (R2B-02), then the bounded probes; a terminal refusal adds one bucket read because it seeds
    # an entry.
    snapshot_reads = ew.work_leases.SUPPRESSION_BUCKET_COUNT
    ledger_reads = 1 if internal and cap else 0  # the internal worker reads its rate once
    assert storage.class_b == snapshot_reads + ledger_reads + expected_reads * (
        2 if terminal else 1
    )
    assert summary.skipped == expected_reads  # every read in this fixture is a refusal
    assert summary.scanned == (cap if not internal else 0)
    assert storage.class_a == writes_before + (expected_reads if terminal else 0)
    assert summary.claimed == summary.completed == summary.failed == 0
    assert claims == []


def test_denied_and_adopted_claims_share_the_same_scan_budget(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a", "b", "c", "d"], max_scan=3)
    _patch_loop(monkeypatch, worker, adopted_uids={"b"})
    attempts = []

    def claim(storage, source, uid, **kwargs):
        attempts.append(uid)
        return object() if uid == "b" else None

    monkeypatch.setattr(ew.work_leases, "claim", claim)
    summary = worker.run()

    assert attempts == ["a", "b", "c"]
    assert summary.scanned == 3
    assert summary.skipped == 2
    assert summary.adopted == summary.claimed == 1


def test_internal_refusals_stay_bounded_without_consuming_the_claim_budget(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    worker.config = replace(worker.config, max_claims=sys.maxsize)
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: None)
    summary, _ = worker._run_claim_loop(
        [_queued(str(i)) for i in range(2000)], max_worked=None, should_stop=None
    )
    # An idle run still cannot walk the whole queue: refusals have their own finite allowance.
    assert summary.scanned == 0
    assert summary.skipped == ew._INTERNAL_SKIP_ALLOWANCE_FACTOR * 256


def test_internal_claim_budget_survives_a_dense_refusal_block(tmp_path, monkeypatch):
    """A block of terminal leases must not end the run before it reaches claimable work.

    Regression for the 2026-12-03 production shape: three transcribe workers each exhausted the
    256-probe budget on refused leases, claimed nothing, and exited after four minutes of a
    290-minute window.
    """
    worker = _internal_worker(tmp_path)
    _patch_loop(monkeypatch, worker, adopted_uids=set())
    attempts = []

    def claim(storage, source, uid, **kwargs):
        attempts.append(uid)
        return None if int(uid) < 280 else object()

    monkeypatch.setattr(ew.work_leases, "claim", claim)
    # Duration metadata is not part of this fixture; admit the one real claim directly so the
    # assertion is about scan accounting, not about the duration gate.
    monkeypatch.setattr(worker, "_admit_claim", lambda *a, **k: (True, None))
    items = [_queued(str(i)) for i in range(300)]

    summary, claims = worker._run_claim_loop(items, max_worked=1, should_stop=None)

    assert len(attempts) == 281  # walked past 280 refusals to the first claimable item
    assert summary.skipped == 280
    assert summary.scanned == summary.claimed == 1  # one acquired claim, not 256 dead probes
    assert len(claims) == 1


def test_internal_scan_windows_cover_queue_across_runs_and_slots(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    worker.config = replace(worker.config, max_scan=3)
    items = [_queued(str(i)) for i in range(17)]
    monkeypatch.setenv("CITYPODS_INTERNAL_WORKER_COUNT", "2")
    seen = set()
    for run in range(3):
        monkeypatch.setenv("GITHUB_RUN_NUMBER", str(run))
        windows = []
        for slot in range(2):
            monkeypatch.setenv("CITYPODS_INTERNAL_WORKER_SLOT", str(slot))
            window = {item.episode_uid for item in worker._ordered(items)[:3]}
            assert len(window) == 3
            windows.append(window)
            seen.update(window)
        assert windows[0].isdisjoint(windows[1])
    assert seen == {item.episode_uid for item in items}


def test_internal_scan_without_actions_metadata_retains_owner_rotation(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    monkeypatch.delenv("GITHUB_RUN_NUMBER", raising=False)
    items = [_queued(str(i)) for i in range(17)]
    assert worker._ordered(items) == ew.work_leases.ordered_candidates(items, worker.config.owner)


@pytest.mark.parametrize(
    ("argument", "environment", "policy_cap", "expected", "error"),
    [
        (None, None, None, 256, None),
        (None, None, 128, 128, None),
        (None, "64", 128, 64, None),
        (7, "64", 128, 7, None),
        (0, "64", 128, 0, None),
        (None, "0", 128, 0, None),
        (None, "abc", 128, None, "CITYPODS_WORKER_MAX_SCAN must be an integer"),
        (None, "-1", 128, None, "must be a non-negative integer"),
        (-1, "64", 128, None, "must be a non-negative integer"),
    ],
)
def test_internal_entrypoint_resolves_scan_budget(
    tmp_path, monkeypatch, argument, environment, policy_cap, expected, error
):
    if environment is None:
        monkeypatch.delenv("CITYPODS_WORKER_MAX_SCAN", raising=False)
    else:
        monkeypatch.setenv("CITYPODS_WORKER_MAX_SCAN", environment)
    site_config = {"defaults": {"compute_backends": {"github-actions": {"max_scan": policy_cap}}}}
    monkeypatch.setattr(ew, "load_site_config", lambda path: site_config)
    monkeypatch.setattr(ew, "load_city_configs", lambda *a: [])
    monkeypatch.setattr(ew, "resolve_state_dir", lambda *a: tmp_path)
    monkeypatch.setattr(ew, "make_storage", lambda *a: SimpleNamespace(cas_capable=True))
    monkeypatch.setattr(ew, "pull_state", lambda *a: None)
    captured = {}

    class Worker:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def _base_candidates(self):
            return []

        def _run_claim_loop(self, *a, **k):
            return ew.ClaimLoopSummary(), []

        def close(self):
            pass

    monkeypatch.setattr(ew, "InternalTranscribeWorker", Worker)
    if error is not None:
        with pytest.raises(ValueError, match=error):
            ew.run_internal_worker(max_scan=argument)
        assert captured == {}  # fail before creating a worker, not a successful no-op
    else:
        ew.run_internal_worker(max_scan=argument)
        assert captured["config"].max_scan == expected


def test_internal_scan_exhaustion_flushes_partial_transcript_batch(tmp_path, monkeypatch):
    worker = _internal_worker(tmp_path)
    worker.config = replace(worker.config, max_scan=0)
    worker._pending_transcript_records = {"src": {"a": {"uid": "a"}}}
    worker._pending_transcript_since = 1.0
    events = []

    def push(storage, state_dir, sources, **kwargs):
        events.append("flush")
        assert sources == ["src"]
        assert kwargs["owned_uids"] == {"src": frozenset({"a"})}
        return 1

    monkeypatch.setattr(ew, "push_records_merged", push)
    monkeypatch.setattr(worker.local_backend, "close", lambda: events.append("close"))
    summary, _ = worker._run_claim_loop([_queued("a")], max_worked=None, should_stop=None)
    worker.close()

    assert summary.scanned == 0
    assert events == ["flush", "close"]
    assert worker._pending_transcript_records == {}


def test_internal_close_releases_inference_process_even_when_final_flush_fails(
    tmp_path, monkeypatch, capsys
):
    worker = _internal_worker(tmp_path)
    worker._pending_transcript_records = {"src": {"a": {"uid": "a"}}}
    events = []

    def unavailable(*args, **kwargs):
        raise ew.TransientStateSyncError("storage unavailable")

    monkeypatch.setattr(ew, "push_records_merged", unavailable)
    monkeypatch.setattr(worker.local_backend, "close", lambda: events.append("close"))
    worker.close()

    assert events == ["close"]
    assert worker._pending_transcript_records == {"src": {"a": {"uid": "a"}}}
    assert "end-of-run transcript batch flush failed" in capsys.readouterr().out


@pytest.mark.parametrize("value", [-1, "abc", 1.5, True])
def test_worker_config_rejects_invalid_scan_budget(value):
    with pytest.raises(ValueError, match="max_scan.*must be a non-negative integer"):
        ExternalWorkerConfig(backend="modal", owner="modal:test", max_scan=value)


@pytest.mark.parametrize("value", ["-1", "abc"])
def test_external_worker_env_scan_errors_are_actionable(monkeypatch, value):
    monkeypatch.setenv("CITYPODS_WORKER_MAX_SCAN", value)
    with pytest.raises(ValueError, match="CITYPODS_WORKER_MAX_SCAN"):
        config_from_env("modal", site_config={})


class _CasStore:
    """Minimal CAS surface for the suppression snapshot (the ledger must never list)."""

    cas_capable = True

    def __init__(self):
        self.objs = {}
        self.etags = {}
        self._n = 0

    def _bump(self, key):
        self._n += 1
        self.etags[key] = f'"e{self._n}"'
        return self.etags[key]

    def get_bytes(self, key):
        if key not in self.objs:
            return None
        return self.objs[key], self.etags[key]

    def put_cas(self, key, data, content_type, *, if_none_match=None, if_match=None):
        from citypods.storage import CASConflict

        exists = key in self.objs
        if if_none_match == "*" and exists:
            raise CASConflict(key)
        if if_match is not None and (not exists or self.etags.get(key) != if_match):
            raise CASConflict(key)
        self.objs[key] = data
        return "mem://" + key, self._bump(key)

    def list_objects(self, prefix=""):
        raise AssertionError("the suppression snapshot must never list the R2 prefix")


def _scan_worker(tmp_path, storage):
    return ExternalTranscribeWorker(
        config=ExternalWorkerConfig(
            backend="modal", owner="modal:test", max_claims=1, work_class="transcript-asr"
        ),
        site_config={"defaults": {}},
        cities=[],
        state_dir=tmp_path,
        storage=storage,
    )


def test_scan_skips_only_failed_suppression_and_never_record_drift(tmp_path, monkeypatch):
    storage = _CasStore()
    wl = ew.work_leases
    now = datetime.now(UTC)
    for uid, state in (("done-item", "done"), ("failed-item", "failed")):
        wl.claim(
            storage,
            "src",
            uid,
            owner="w",
            ttl_seconds=60,
            pipeline_version=ew.ASR_PIPELINE_VERSION,
            now=now,
        )
        wl.release(storage, "src", uid, owner="w", state=state, suppress=True, now=now)
    worker = _scan_worker(tmp_path, storage)
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: None)

    summary, _claims = worker._run_claim_loop(
        [_queued("done-item"), _queued("failed-item"), _queued("live")],
        max_worked=1,
        should_stop=None,
    )

    # A failed entry is a completed attempt the sweep must not retry, so its probe is skipped. A
    # done entry on a *candidate* is by definition record drift (the manifest is rebuilt from the
    # records), so it is probed and re-claimed rather than hidden — hiding it is what made the
    # drift permanent and the operator requeue necessary.
    assert summary.suppressed == 1
    assert summary.claimed == 0  # claim patched to refuse, so both probes are counted as skips
    assert summary.skipped == 2


def test_scan_keeps_candidates_without_a_suppression_snapshot(tmp_path):
    # Never-created snapshot (or any read trouble) must fail open to the full candidate list.
    worker = _scan_worker(tmp_path, _CasStore())

    kept, suppressed = worker._without_suppressed([_queued("a"), _queued("b")])

    assert [item.episode_uid for item in kept] == ["a", "b"]
    assert suppressed == 0


def test_discovery_scan_ignores_suppression_written_for_another_recipe(tmp_path):
    storage = _CasStore()
    wl = ew.work_leases
    now = datetime.now(UTC)
    wl.claim(storage, "src", "a", owner="w", ttl_seconds=60, pipeline_version="older", now=now)
    wl.release(storage, "src", "a", owner="w", state="failed", suppress=True, now=now)
    worker = _scan_worker(tmp_path, storage)

    kept, suppressed = worker._without_suppressed([_queued("a")])

    # A bump invalidates the snapshot by namespace, so the old entry can never hide the new recipe.
    assert [item.episode_uid for item in kept] == ["a"]
    assert suppressed == 0


def test_done_lease_on_a_queued_candidate_is_reclaimed_adopted_and_settled(tmp_path, monkeypatch):
    """A ``done`` lease must not lock out the item its own queue still lists.

    The 2026-12 production shape: the reaper inferred ``done`` from an artifact after a record push
    was lost, so the records kept queueing the episode while ``claim`` refused it. Adoption only
    runs inside a *claimed* run, so nothing could ever repair the record and an operator requeue was
    the only way out. Here the candidate is re-claimed, adopted, and settled ``done`` again only
    once its record is durably pushed.
    """
    from tests._cas_fake import MemCAS

    worker = _loop_worker(tmp_path, ["a"])
    worker.storage = storage = MemCAS()
    wl = ew.work_leases
    now = datetime.now(UTC)
    wl.claim(
        storage,
        "src",
        "a",
        owner="old",
        ttl_seconds=60,
        pipeline_version=ew.ASR_PIPELINE_VERSION,
        now=now,
    )
    wl.release(storage, "src", "a", owner="old", state="done", suppress=True, now=now)
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {"duration_hours": 1.0})
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(worker, "_admit_claim", lambda *a, **k: (True, None))
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)
    monkeypatch.setattr(worker, "_run_with_renewal", lambda item, tracker, *, owner: True)

    summary, _claims = worker._run_claim_loop([_queued("a")], max_worked=1, should_stop=None)

    assert summary.suppressed == 0  # the done entry no longer hides a queued candidate
    assert summary.claimed == 1 and summary.adopted == 1
    assert wl.read_lease(storage, "src", "a")[0].state == "leased"  # not done yet

    # The adoption re-queues the record; the flush proves the push landed, but the lease only
    # settles once the run drains it *after* its budget settlement (see _settle_claims_done).
    worker._pending_transcript_records = {"src": {"a": {"uid": "a"}}}
    monkeypatch.setattr(ew, "push_records_merged", lambda *a, **k: 1)
    worker._flush_pending_transcripts()

    assert wl.read_lease(storage, "src", "a")[0].state == "leased"
    worker._settle_claims_done()

    assert wl.read_lease(storage, "src", "a")[0].state == "done"
    assert worker._pending_lease_settles == []


def test_denied_admission_leaves_no_claim_owner_hook(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"])
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: object())
    monkeypatch.setattr(ew.work_leases, "abandon", lambda *a, **k: True)
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {"duration_hours": 1.0})
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(worker, "_admit_claim", lambda *a, **k: (False, "insufficient-backstop"))

    summary, claims = worker._run_claim_loop([_queued("a")], max_worked=1, should_stop=None)

    assert summary.claimed == 0 and summary.skipped == 1
    assert claims == []
    # Nothing ran and no record will ever flush for this claim, so the settle hook must be dropped:
    # a stale entry would sit in the map for the rest of the run and could settle a uid whose
    # record a later claim re-queues.
    assert worker._claim_owner_by_uid == {}


def test_failed_record_flush_leaves_the_lease_for_the_reaper(tmp_path, monkeypatch):
    from tests._cas_fake import MemCAS

    worker = _loop_worker(tmp_path, ["a"])
    worker.storage = storage = MemCAS()
    wl = ew.work_leases
    wl.claim(
        storage,
        "src",
        "a",
        owner="modal:test:0",
        ttl_seconds=600,
        pipeline_version=ew.ASR_PIPELINE_VERSION,
        update_index=True,
    )
    worker._claim_owner_by_uid[("src", "a")] = "modal:test:0"
    worker._pending_transcript_records = {"src": {"a": {"uid": "a"}}}

    def unavailable(*args, **kwargs):
        raise ew.TransientStateSyncError("storage unavailable")

    monkeypatch.setattr(ew, "push_records_merged", unavailable)

    with pytest.raises(ew.TransientStateSyncError):
        worker._flush_pending_transcripts()

    # ``done`` is only written once the record push lands: a failed flush leaves the lease to
    # expire, so the reaper hands the item back and a later run retries the push.
    assert wl.read_lease(storage, "src", "a")[0].state == "leased"
    assert ("src", "a") in worker._claim_owner_by_uid


def _refresh_worker(tmp_path, monkeypatch, *, queued, stale, max_claims=2, enabled=True):
    worker = _loop_worker(tmp_path, queued, max_claims=max_claims)
    save_manifest(
        tmp_path,
        [_queued(u) for u in queued]
        + [replace(_queued(u), state="done", refresh=True) for u in stale],
    )
    worker.site_config["defaults"]["asr_refresh_stale_transcripts"] = enabled
    monkeypatch.setattr(worker, "_manifest", lambda: load_manifest(tmp_path))
    monkeypatch.setattr(worker, "_effective_max_claims", lambda *a, **k: max_claims)
    monkeypatch.setattr(worker, "_is_preferred_day", lambda *a, **k: True)
    _patch_loop(monkeypatch, worker, adopted_uids=set())
    ran: list[str] = []
    monkeypatch.setattr(
        worker, "_run_with_retry", lambda item, tracker, *, owner: ran.append(item.episode_uid)
    )
    return worker, ran


def test_untranscribed_episodes_are_taken_before_older_transcripts(tmp_path, monkeypatch):
    worker, ran = _refresh_worker(tmp_path, monkeypatch, queued=["new"], stale=["old1", "old2"])

    summary = worker.run()

    assert ran[0] == "new" and len(ran) == 2 and ran[1].startswith("old")
    assert summary.refreshed == 1


def _tiered_worker(tmp_path, monkeypatch, *, backend, quarantined=()):
    items = [
        _queued("comparison", work_class="transcript-asr-comparison"),
        replace(_queued("archive"), priority_bucket=BUCKET_RECENT_ARCHIVE),
        _queued("new"),
    ]
    worker, ran = _refresh_worker(tmp_path, monkeypatch, queued=[], stale=[], max_claims=5)
    save_manifest(tmp_path, items)
    worker.config = replace(worker.config, backend=backend)
    compute = worker.site_config["defaults"]["compute_backends"]
    compute[backend] = compute["modal"]
    admit = worker._admit_claim

    def _admit(item, **kwargs):
        if item.episode_uid in quarantined:
            return False, "media-no-speech-quarantine"
        return admit(item, **kwargs)

    monkeypatch.setattr(worker, "_admit_claim", _admit)
    return worker, ran


def test_tpu_takes_feed_then_archive_then_comparisons(tmp_path, monkeypatch):
    worker, ran = _tiered_worker(tmp_path, monkeypatch, backend="gcp-tpu")

    worker.run()

    assert ran == ["new", "archive", "comparison"]


def test_tpu_quarantined_items_do_not_hold_back_later_tiers(tmp_path, monkeypatch):
    worker, ran = _tiered_worker(tmp_path, monkeypatch, backend="gcp-tpu", quarantined={"new"})

    summary = worker.run()

    assert ran == ["archive", "comparison"]
    assert summary.claimed == 2


def test_tpu_takes_archive_episodes_outside_the_duration_preference(tmp_path, monkeypatch):
    worker, ran = _tiered_worker(tmp_path, monkeypatch, backend="gcp-tpu")
    worker.config = replace(worker.config, prefer_min_duration_hours=4.0)

    worker.run()

    assert ran == ["new", "archive", "comparison"]


def test_other_backends_still_stop_at_the_feed_window(tmp_path, monkeypatch):
    worker, ran = _tiered_worker(tmp_path, monkeypatch, backend="modal")

    worker.run()

    assert ran == ["new"]


def test_older_transcripts_wait_while_the_backlog_exceeds_the_claim_cap(tmp_path, monkeypatch):
    worker, ran = _refresh_worker(
        tmp_path, monkeypatch, queued=["a", "b", "c"], stale=["old"], max_claims=2
    )

    worker.run()

    assert ran == ["a", "b"]


def test_older_transcripts_are_kept_when_refresh_is_off(tmp_path, monkeypatch):
    worker, ran = _refresh_worker(tmp_path, monkeypatch, queued=[], stale=["old"], enabled=False)

    worker.run()

    assert ran == []


def test_campaign_budget_never_rolls_over(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])
    worker.site_config["defaults"]["compute_backends"]["modal"] = {
        "budget": {"monthly_dollars": 250.0, "campaign": "gcp-2026-12"}
    }
    december = datetime(2026, 12, 15, tzinfo=UTC)
    january = datetime(2027, 1, 2, tzinfo=UTC)

    assert worker._budget_cycle_key(now=december) == worker._budget_cycle_key(now=january)
    assert worker._remaining_run_slots(december) == 1


def test_weekly_budget_rolls_over_on_the_weekly_boundary(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])
    worker.site_config["defaults"]["compute_backends"]["modal"] = {
        "budget": {"cycle": "weekly", "weekly_units": 108000, "rollover_weekday": 5}
    }
    friday = datetime(2026, 12, 18, 23, 59, tzinfo=UTC)
    saturday = datetime(2026, 12, 19, 0, 0, tzinfo=UTC)
    next_friday = datetime(2026, 12, 25, 23, 59, tzinfo=UTC)

    assert worker._budget_cycle_key(now=friday) == "2026-12-12"
    assert worker._budget_cycle_key(now=saturday) == "2026-12-19"
    assert worker._budget_cycle_key(now=next_friday) == "2026-12-19"


def test_campaign_wins_over_a_weekly_cycle(tmp_path):
    worker = _loop_worker(tmp_path, ["a"])
    worker.site_config["defaults"]["compute_backends"]["modal"] = {
        "budget": {"cycle": "weekly", "monthly_dollars": 10.0, "campaign": "c1"}
    }

    assert worker._budget_cycle_key(now=datetime(2026, 12, 18, tzinfo=UTC)) == "campaign:c1"


def test_other_durations_are_taken_before_older_transcripts(tmp_path, monkeypatch):
    worker, ran = _refresh_worker(tmp_path, monkeypatch, queued=["short"], stale=["old"])
    worker.config = replace(worker.config, prefer_min_duration_hours=4.0)
    save_manifest(
        tmp_path,
        [
            replace(_queued("long"), duration_hours=6.0),
            replace(_queued("short"), duration_hours=1.0),
            replace(_queued("old"), state="done", refresh=True, duration_hours=6.0),
        ],
    )
    worker.config = replace(worker.config, max_claims=3)
    monkeypatch.setattr(worker, "_effective_max_claims", lambda *a, **k: 3)

    worker.run()

    assert ran == ["long", "short", "old"]


def test_gcp_campaign_config_is_capped_and_batched():
    site_config = load_site_config("config/site_config.yml")
    gcp = ew.config_from_env("gcp-batch", site_config=site_config)
    policy = backend_policy(site_config, "gcp-batch")

    tpu_policy = backend_policy(site_config, "gcp-tpu", work_class="transcript-diarize")

    assert policy.budget.monthly_dollars + tpu_policy.budget.monthly_dollars == 250.0
    assert policy.budget.campaign and policy.budget.campaign == tpu_policy.budget.campaign
    assert gcp.batch_size == 8
    assert ew.config_from_env("modal", site_config=site_config).batch_size == 8
    # Beam Cloud is decommissioned: no production backend block, so no spendable budget.
    assert ew.config_from_env("beam", site_config=site_config).batch_size == 0
    assert backend_policy(site_config, "beam").budget.spendable_dollars == 0
    assert policy.dispatch.max_inflight >= policy.dispatch.max_claims_per_run


def test_campaign_spend_survives_a_month_rollover_and_reload():
    budget = Budget(month="2026-12")
    budget.reserve("a", "gcp-batch", 12.0, cycle="campaign:x")
    budget.roll_month(datetime(2027, 1, 2, tzinfo=UTC))
    reloaded = Budget.from_dict(budget.to_dict())

    assert reloaded.current_ledger("gcp-batch", cycle="campaign:x").used_units == 12.0


# --- storage failures: defer, stop after a run of them, and prove writes work first ---------------


def _client_error(status: int, code: str = "InternalError"):
    from botocore.exceptions import ClientError

    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutObject"
    )


def test_storage_infrastructure_errors_are_told_apart_from_episode_problems():
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError

    infra = [
        ConnectionClosedError(endpoint_url="https://s3.example/x"),
        EndpointConnectionError(endpoint_url="https://s3.example/x"),
        _client_error(403, "AccessDenied"),
        _client_error(503, "ServiceUnavailable"),
        _client_error(429, "SlowDown"),
    ]
    for exc in infra:
        assert ew._is_storage_infrastructure_error(exc), exc
    for exc in (_client_error(404, "NoSuchKey"), ValueError("bad audio"), RuntimeError("x")):
        assert not ew._is_storage_infrastructure_error(exc), exc
    try:
        raise RuntimeError("upload failed") from _client_error(403, "AccessDenied")
    except RuntimeError as wrapped:
        assert ew._is_storage_infrastructure_error(wrapped)  # found through the cause chain


def _storage_failure_worker(tmp_path, monkeypatch, uids, behaviour):
    worker = _loop_worker(tmp_path, uids, max_claims=10)
    abandoned, released = [], []
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: object())
    monkeypatch.setattr(
        ew.work_leases, "abandon", lambda storage, sk, uid, **k: abandoned.append(uid)
    )
    monkeypatch.setattr(
        ew.work_leases, "release", lambda storage, sk, uid, **k: released.append((uid, k["state"]))
    )
    monkeypatch.setattr(worker, "_ordered", lambda items: list(items))
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {})
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(worker, "_append_telemetry_sample", lambda **k: None)

    def run(item, tracker, *, owner):
        outcome = behaviour[item.episode_uid]
        if outcome == "storage":
            raise ew.ClaimDeferred("storage-infrastructure")
        if outcome == "bad":
            raise ValueError("this episode is broken")
        return False

    monkeypatch.setattr(worker, "_run_with_retry", run)
    return worker, abandoned, released


def test_storage_failures_return_the_episode_to_the_queue_instead_of_failing_it(
    tmp_path, monkeypatch
):
    worker, abandoned, released = _storage_failure_worker(
        tmp_path, monkeypatch, ["a", "b"], {"a": "storage", "b": "ok"}
    )
    summary, _ = worker._run_claim_loop(
        [_queued("a"), _queued("b")], max_worked=10, should_stop=None
    )
    assert (summary.deferred, summary.failed, summary.completed) == (1, 0, 1)
    assert abandoned == ["a"] and ("a", "failed") not in released
    assert summary.aborted == ""


def test_a_run_of_storage_failures_stops_the_run_with_the_rest_untouched(
    tmp_path, monkeypatch, capsys
):
    uids = ["a", "b", "c", "d", "e"]
    worker, abandoned, released = _storage_failure_worker(
        tmp_path, monkeypatch, uids, dict.fromkeys(uids, "storage")
    )
    summary, _ = worker._run_claim_loop([_queued(u) for u in uids], max_worked=10, should_stop=None)
    assert summary.claimed == ew.MAX_CONSECUTIVE_STORAGE_FAILURES == 3
    assert summary.aborted == "3 consecutive storage failures"
    assert abandoned == ["a", "b", "c"] and released == []  # nothing marked failed, d and e unread
    assert not summary.exhausted
    assert "returned to the queue, not marked failed" in capsys.readouterr().out


def test_a_success_resets_the_storage_failure_count(tmp_path, monkeypatch):
    behaviour = {"a": "storage", "b": "storage", "c": "ok", "d": "storage", "e": "storage"}
    worker, abandoned, _ = _storage_failure_worker(
        tmp_path, monkeypatch, list(behaviour), behaviour
    )
    summary, _ = worker._run_claim_loop(
        [_queued(u) for u in behaviour], max_worked=10, should_stop=None
    )
    assert summary.aborted == "" and summary.claimed == 5 and summary.completed == 1


def test_an_episode_that_is_itself_broken_still_fails_and_does_not_trip_the_stop(
    tmp_path, monkeypatch
):
    uids = ["a", "b", "c", "d"]
    worker, _, released = _storage_failure_worker(
        tmp_path, monkeypatch, uids, dict.fromkeys(uids, "bad")
    )
    summary, _ = worker._run_claim_loop([_queued(u) for u in uids], max_worked=10, should_stop=None)
    assert (summary.failed, summary.aborted) == (4, "")
    assert [state for _, state in released] == ["failed"] * 4


def test_other_outcomes_break_a_streak_of_storage_failures(tmp_path, monkeypatch):
    behaviour = {"a": "storage", "b": "storage", "c": "bad", "d": "storage", "e": "storage"}
    worker, _, _ = _storage_failure_worker(tmp_path, monkeypatch, list(behaviour), behaviour)
    summary, _ = worker._run_claim_loop(
        [_queued(u) for u in behaviour], max_worked=10, should_stop=None
    )
    assert (summary.aborted, summary.claimed, summary.failed) == ("", 5, 1)


def test_the_real_summary_serializer_carries_the_abort_reason():
    summary = ew.ExternalWorkerSummary(backend="gcp-batch", owner="o")
    assert summary.to_dict()["aborted"] == ""
    summary.aborted = "3 consecutive storage failures"
    assert summary.to_dict()["aborted"] == "3 consecutive storage failures"


def test_the_abort_reason_survives_merging_passes():
    first = ew.ClaimLoopSummary()
    first.add(ew.ClaimLoopSummary(aborted="3 consecutive storage failures"))
    assert first.aborted == "3 consecutive storage failures"


def test_preflight_writes_and_confirms_a_small_object(tmp_path):
    from citypods.storage.local import LocalStorage

    storage = LocalStorage(root=tmp_path, url_prefix="https://cdn")
    ew.preflight_storage_write(storage, "gcp-batch")
    assert storage.exists("worker-preflight/gcp-batch.txt")


def test_preflight_fails_the_run_before_any_claim_when_the_write_is_refused(tmp_path):
    class ReadOnly:
        def put_file(self, key, path, content_type):
            raise _client_error(403, "AccessDenied")

        def exists(self, key):
            return False

    with pytest.raises(RuntimeError, match="storage write preflight failed for gcp-batch"):
        ew.preflight_storage_write(ReadOnly(), "gcp-batch")


def test_preflight_explains_backblaze_unparseable_refusal():
    class ConnectionClosedError(Exception):
        pass

    class Refused:
        def put_file(self, key, path, content_type):
            raise ConnectionClosedError("Connection was closed before a valid response")

        def exists(self, key):
            return False

    with pytest.raises(RuntimeError, match="lacks write access"):
        ew.preflight_storage_write(Refused(), "gcp-tpu")


def test_preflight_fails_when_the_object_just_written_is_not_there(tmp_path):
    class Vanishing:
        def put_file(self, key, path, content_type):
            return "url"

        def exists(self, key):
            return False

    with pytest.raises(RuntimeError, match="not readable"):
        ew.preflight_storage_write(Vanishing(), "modal")


def test_run_worker_checks_storage_writes_before_building_the_worker(tmp_path, monkeypatch):
    class ReadOnly:
        cas_capable = True

        def put_file(self, key, path, content_type):
            raise _client_error(403, "AccessDenied")

        def exists(self, key):
            return False

    monkeypatch.setattr(ew, "load_site_config", lambda path: {})
    monkeypatch.setattr(ew, "make_storage", lambda *a, **k: ReadOnly())

    def fail(*args, **kwargs):
        raise AssertionError("the worker must not be configured when the preflight fails")

    monkeypatch.setattr(ew, "config_from_env", fail)
    with pytest.raises(RuntimeError, match="storage write preflight failed"):
        ew.run_worker(backend="gcp-batch", output_dir=str(tmp_path))


def test_diarize_run_worker_preflights_public_coordination_and_private(tmp_path, monkeypatch):
    probed = []

    class Target:
        def __init__(self, name):
            self.name = name

        def put_file(self, key, path, content_type):
            probed.append(self.name)

        def exists(self, key):
            return True

    class Routing:
        cas_capable = True
        coordination = Target("r2")

        def put_file(self, key, path, content_type):
            probed.append("public")  # record commits (state/) are written here

        def exists(self, key):
            return True

    monkeypatch.setattr(ew, "load_site_config", lambda path: {})
    monkeypatch.setattr(ew, "make_storage", lambda *a, **k: Routing())
    monkeypatch.setattr("citypods.storage.private_b2_from_env", lambda: Target("private"))

    class Stop(Exception):
        pass

    def stop(*a, **k):
        raise Stop

    monkeypatch.setattr(ew, "config_from_env", stop)
    monkeypatch.setenv("CITYPODS_WORKER_WORK_CLASS", "transcript-diarize")
    with pytest.raises(Stop):
        ew.run_worker(backend="gcp-tpu", output_dir=str(tmp_path))
    assert probed == ["public", "r2", "private"]


def test_gcp_task_exits_nonzero_when_the_run_stopped_on_storage_failures(monkeypatch):
    import sys

    from scripts.compute import gcp_batch_app

    monkeypatch.setitem(
        sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: 1)
    )
    monkeypatch.setattr(
        ew, "run_worker", lambda **kw: {"completed": 1, "aborted": "3 consecutive storage failures"}
    )
    assert gcp_batch_app.main() == 2
    monkeypatch.setattr(ew, "run_worker", lambda **kw: {"completed": 4, "aborted": ""})
    assert gcp_batch_app.main() == 0


def test_every_worker_class_can_record_an_invalid_words_backoff():
    """The claim loop calls it for all backends. It once lived on the internal worker only, so the
    first wordless recording crashed a TPU run."""
    from citypods.compute.tpu_asr_worker import ExternalTpuAsrWorker

    for worker in (ew.ExternalTranscribeWorker, ExternalTpuAsrWorker, InternalTranscribeWorker):
        assert callable(getattr(worker, "_record_invalid_words_backoff", None))


def test_invalid_words_backoff_is_persisted_by_the_base_worker(monkeypatch):
    worker = ew.ExternalTranscribeWorker.__new__(ew.ExternalTranscribeWorker)
    worker.config = SimpleNamespace(backend="gcp-tpu")
    ep = SimpleNamespace(uid="a", guid="a", transcript_invalid_words_attempts=0)
    pushed: list[str] = []
    monkeypatch.setattr(worker, "_episode_for", lambda item: (None, ep, {}))
    monkeypatch.setattr(
        worker,
        "_push_owned_transcript_record",
        lambda item, episode, records, ref_uid: pushed.append(ref_uid),
    )

    worker._record_invalid_words_backoff(_queued("a"))

    assert ep.transcript_invalid_words_attempts == 1
    assert ep.transcript_invalid_words_last_attempt
    assert pushed == ["a"]


def test_flush_accepts_a_source_the_push_skipped_as_unchanged(tmp_path, monkeypatch):
    """An unchanged record file is not counted by the push. Treating that as a failed flush left
    the batch queued for good, and every later recording in the run was marked failed."""
    worker = _loop_worker(tmp_path, ["a"])
    _patch_transcribe_item(monkeypatch, worker, exists=False)
    monkeypatch.setattr(ew, "push_records_merged", lambda *a, **k: 0)
    monkeypatch.setattr(ew, "unsaved_record_sources", lambda state_dir, keys: [])
    worker._run_transcribe_item(_queued("a"), ew.ResourceTracker())

    worker._flush_pending_transcripts()

    assert worker._pending_transcript_records == {}


def test_failed_flush_is_transient_not_the_episodes_fault(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"])
    _patch_transcribe_item(monkeypatch, worker, exists=False)
    monkeypatch.setattr(ew, "push_records_merged", lambda *a, **k: 0)
    monkeypatch.setattr(ew, "unsaved_record_sources", lambda state_dir, keys: list(keys))
    worker._run_transcribe_item(_queued("a"), ew.ResourceTracker())

    with pytest.raises(ew.TransientStateSyncError):
        worker._flush_pending_transcripts()

    assert worker._pending_transcript_records


@pytest.mark.parametrize("worker_factory", ["external", "internal"])
def test_audio_server_errors_are_deferred(tmp_path, monkeypatch, worker_factory):
    import requests

    worker = (
        _loop_worker(tmp_path, ["a"])
        if worker_factory == "external"
        else _internal_worker(tmp_path)
    )
    response = requests.Response()
    response.status_code = 500

    def _fail(*a, **k):
        raise requests.exceptions.HTTPError("500 Server Error", response=response)

    monkeypatch.setattr(worker, "_run_with_renewal", _fail)

    with pytest.raises(ew.ClaimDeferred, match="audio-unavailable"):
        worker._run_with_retry(_queued("a"), ew.ResourceTracker(), owner="o")


def test_missing_audio_is_still_a_failure():
    import requests

    response = requests.Response()
    response.status_code = 404

    error = requests.exceptions.HTTPError("404", response=response)

    assert not ew._is_audio_unavailable_error(error)
    assert ew._is_audio_unavailable_error(requests.exceptions.ConnectionError())


def test_spent_backstop_refuses_without_claiming_or_estimating(tmp_path, monkeypatch):
    """Past its backstop a run walks the rest of the queue; that must cost no storage at all."""
    worker = _internal_worker(tmp_path)
    worker.timing = replace(worker.timing, backstop_deadline=time.monotonic() - 1)
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {"duration_hours": 1.0})

    def _unexpected(*a, **k):
        raise AssertionError("no claim or ledger read for a spent backstop")

    monkeypatch.setattr(ew.work_leases, "claim", _unexpected)
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", _unexpected)

    summary, claims = worker._run_claim_loop(
        [_queued("a"), _queued("b")], max_worked=1, should_stop=None
    )

    assert summary.claimed == 0 and summary.skipped == 2
    assert claims == []


def test_window_spent_while_claiming_hands_the_claim_back(tmp_path, monkeypatch):
    worker = _loop_worker(tmp_path, ["a"])
    answers = iter([(True, None), (False, "insufficient-backstop")])
    abandoned: list[str] = []
    monkeypatch.setattr(ew.work_leases, "claim", lambda *a, **k: object())
    monkeypatch.setattr(ew.work_leases, "abandon", lambda *a, **k: abandoned.append(a[2]))
    monkeypatch.setattr(worker, "_telemetry_metadata", lambda item: {"duration_hours": 1.0})
    monkeypatch.setattr(worker, "_estimate_runtime_seconds", lambda *a, **k: 60.0)
    monkeypatch.setattr(worker, "_admit_claim", lambda *a, **k: next(answers))

    summary, claims = worker._run_claim_loop([_queued("a")], max_worked=1, should_stop=None)

    assert abandoned == ["a"]
    assert summary.skipped == 1 and claims == []
    assert worker._claim_owner_by_uid == {}
