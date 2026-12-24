import gzip
import hashlib
import json
from datetime import UTC, datetime

import pytest

from citypods.judging.backends import Item
from citypods.judging.decision_batch import build_items, canonical_json
from citypods.judging.decision_batch_transport import (
    KarpoSubmissionRejected,
    PreconditionFailed,
    collect,
    fence_unreserved_karpo,
    finalize_karpo,
    migrate_admission_v2,
    put_chunk,
    reserve_and_launch,
    seal_manifest,
    settle_failed,
)
from citypods.judging.tag_task import SUPPORTED
from citypods.judging.tasks import Subject, make_evidence


class Store:
    def __init__(self):
        self.objects = {}
        self.next_generation = 1

    def get(self, key, generation=None):
        obj = self.objects.get(key)
        return obj if obj and (generation is None or generation == obj[1]) else None

    def put(self, key, data, if_generation_match):
        old = self.objects.get(key)
        if (old[1] if old else 0) != if_generation_match:
            raise PreconditionFailed()
        generation = self.next_generation
        self.next_generation += 1
        self.objects[key] = (data, generation)
        return generation


class Launch:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def launch(self, manifest_id, attempt_id, mode):
        self.calls.append((manifest_id, attempt_id, mode))
        if self.fail:
            raise TimeoutError("lost acknowledgement")
        return "operation"


def test_karpo_launcher_uses_karpo_profile_region(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    monkeypatch.setenv("CITYPODS_BATCH_JOB", "projects/test/locations/us-central1/jobs/legacy")
    launcher = pilot._karpo_launcher("karpo-9b-fp8")
    assert launcher.job == "projects/test/locations/us-east4/jobs/citypods-karpo-9b-fp8-l4"


def test_karpo_reconciliation_never_resubmits_an_ambiguous_attempt(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    store, manifest, karpo, reservations, allowances = karpo_setup()
    with pytest.raises(TimeoutError):
        reserve_and_launch(
            store,
            Launch(fail=True),
            manifest,
            "attempt",
            reservations=reservations,
            allowances=allowances,
            mode="delayed",
            karpo=karpo,
            verify_image=lambda _: None,
        )
    claim = {
        "claim_id": karpo["claim_id"],
        "attempt_id": "attempt",
        "manifest_id": manifest,
        "phase": "bound",
        "execution": None,
    }
    calls = []
    monkeypatch.setattr(
        pilot,
        "_karpo_bridge_post",
        lambda action, body: calls.append((action, body)) or {"status": "claimed", "claim": claim},
    )

    class NoMatch:
        def matching_karpo_executions(self, manifest_id, attempt_id):
            assert (manifest_id, attempt_id) == (manifest, "attempt")
            return []

    monkeypatch.setattr(pilot, "_karpo_launcher", lambda _: NoMatch())
    assert pilot._karpo_reconcile(store, karpo["model"]) == "ambiguous_submission"
    assert [action for action, _ in calls] == ["status"]
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["outstanding_by_model"][karpo["model"]] == "attempt"


def test_karpo_reconciliation_attaches_a_matching_execution(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    store, manifest, karpo, reservations, allowances = karpo_setup()
    with pytest.raises(TimeoutError):
        reserve_and_launch(
            store,
            Launch(fail=True),
            manifest,
            "attempt",
            reservations=reservations,
            allowances=allowances,
            mode="delayed",
            karpo=karpo,
            verify_image=lambda _: None,
        )
    execution = f"{karpo['job']}/executions/run-1"
    claim = {
        "claim_id": karpo["claim_id"],
        "attempt_id": "attempt",
        "manifest_id": manifest,
        "phase": "bound",
        "execution": None,
    }
    calls = []

    def bridge(action, body):
        calls.append((action, body))
        return (
            {"status": "claimed", "claim": claim} if action == "status" else {"status": "applied"}
        )

    class Matched:
        def matching_karpo_executions(self, manifest_id, attempt_id):
            assert (manifest_id, attempt_id) == (manifest, "attempt")
            return [execution]

        def karpo_execution_state(self, name, manifest_id, attempt_id):
            assert (name, manifest_id, attempt_id) == (execution, manifest, "attempt")
            return "running"

    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    monkeypatch.setattr(pilot, "_karpo_launcher", lambda _: Matched())
    assert pilot._karpo_reconcile(store, karpo["model"]) == "running"
    assert calls[-1][1]["action"] == "observe_execution"
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["reservations_by_attempt"]["attempt"]["execution"] == execution


def test_admission_migration_preserves_history_and_rejects_outstanding():
    store = Store()
    key = "dispatch/admission.json"
    old = {
        "schema_version": 1,
        "spent": {"2026-12": 123},
        "attempts": ["old"],
        "selected": {"manifest": {"attempt_id": "old"}},
        "outstanding": {"attempt_id": "live"},
    }
    generation = store.put(key, canonical_json(old).encode(), 0)
    with pytest.raises(ValueError, match="drained"):
        migrate_admission_v2(store)
    old["outstanding"] = None
    store.put(key, canonical_json(old).encode(), generation)
    migrate_admission_v2(store)
    data, generation = store.get(key)
    state = json.loads(data)
    assert state["spent"] == old["spent"]
    assert state["attempts"] == old["attempts"]
    assert state["selected"] == old["selected"]
    assert state["outstanding_by_model"] == {}
    assert state["last_launch_utc_day"] == {}
    assert state["reservations_by_attempt"] == {}
    migrate_admission_v2(store)
    assert store.get(key)[1] == generation


def test_karpo_budget_headroom_includes_unresolved_cross_month_reservations():
    from scripts.decision_batch_pilot import _karpo_budget_headroom

    store = Store()
    migrate_admission_v2(store)
    raw, generation = store.get("dispatch/admission.json")
    state = json.loads(raw)
    state["outstanding_by_model"] = {"karpo-9b-fp8": "active"}
    state["reservations_by_attempt"] = {
        "active": {
            "mode": "live",
            "ancillary_microdollars": 3_000_000,
            "allocations": {"2027-11": 500_000},
            "carry_allocations": {},
        }
    }
    store.put("dispatch/admission.json", canonical_json(state).encode(), generation)
    now = datetime(2027, 12, 15, tzinfo=UTC)
    headroom, allowances = _karpo_budget_headroom(store, "live", now, 2_000_000)
    assert headroom == 4_500_000
    assert allowances == {"2027-12": 5_000_000}
    headroom, allowances = _karpo_budget_headroom(store, "canary", now, 2_000_000)
    assert headroom == 2_000_000
    assert allowances == {"2027-12": 5_000_000, "karpo-canary": 2_000_000}
    raw, generation = store.get("dispatch/admission.json")
    state = json.loads(raw)
    state["spent"]["karpo-canary"] = 100_000
    state["reservations_by_attempt"]["old-canary"] = {
        "mode": "canary",
        "ancillary_microdollars": 3_500_000,
        "allocations": {"2027-11": 100_000, "karpo-canary": 100_000},
        "carry_allocations": {},
    }
    store.put("dispatch/admission.json", canonical_json(state).encode(), generation)
    headroom, allowances = _karpo_budget_headroom(store, "canary", now, 2_000_000)
    assert headroom == 400_000
    assert allowances["karpo-canary"] == 500_000


def setup():
    store = Store()
    subject = Subject("tag", "subject", "episode", None, None, {})
    row = build_items([Item(SUPPORTED, "T1", make_evidence("T1", "evidence"), (subject,))])[0]
    limits = {"max_rows": 10, "max_bytes": 100000, "max_estimated_tokens": 10000}
    chunk = put_chunk(store, [row], **limits)
    manifest = seal_manifest(
        store,
        [chunk],
        model_revision="rev",
        image_digest="digest",
        settings={"max_len": 4096, "launch_mode": "regular"},
        **limits,
    )
    return store, row, chunk, manifest, limits


def karpo_setup():
    from scripts.decision_batch_pilot import _karpo_active_windows

    store, _, chunk, _, limits = setup()
    migrate_admission_v2(store)
    day = datetime.now(UTC).date().isoformat()
    image = "sha256:" + "a" * 64
    karpo = {
        "model": "karpo-9b-fp8",
        "claim_id": "claim",
        "utc_day": day,
        "purpose": "canary",
        "job": "projects/test/locations/us-east4/jobs/citypods-karpo-9b-fp8-l4",
        "timeout": 420,
        "image_digest": image,
        "ancillary_microdollars": 2_000_000,
    }
    settings = {
        "launch_mode": "delayed",
        "karpo": {
            "model": karpo["model"],
            "claim_id": karpo["claim_id"],
            "utc_day": day,
            "mode": "canary",
        },
    }
    manifest = seal_manifest(
        store, [chunk], model_revision="revision", image_digest=image, settings=settings, **limits
    )
    windows = _karpo_active_windows(datetime.now(UTC), "canary")
    reservations = dict.fromkeys(windows, 139_536)
    allowances = {
        window: 2_000_000 if window == "karpo-canary" else 6_000_000 for window in windows
    }
    return store, manifest, karpo, reservations, allowances


def test_karpo_december_2026_has_a_one_time_twenty_dollar_cap():
    from citypods.judging.decision_batch_transport import monthly_cap_microdollars

    assert monthly_cap_microdollars("2026-12") == 20_000_000
    assert monthly_cap_microdollars("2027-01") == 8_000_000


def test_unreserved_bound_attempt_fence_prevents_later_reservation():
    store, manifest, karpo, reservations, allowances = karpo_setup()
    kwargs = {"model": karpo["model"], "claim_id": karpo["claim_id"], "attempt_id": "attempt"}
    assert fence_unreserved_karpo(store, **kwargs) == "applied"
    assert fence_unreserved_karpo(store, **kwargs) == "replay"
    with pytest.raises(ValueError, match="attempt ID already used"):
        reserve_and_launch(
            store,
            Launch(),
            manifest,
            "attempt",
            reservations=reservations,
            allowances=allowances,
            mode="delayed",
            karpo=karpo,
            verify_image=lambda _: None,
        )


def test_karpo_one_hour_reservation_is_charged_at_the_worst_case_rate():
    store, manifest, karpo, reservations, allowances = karpo_setup()
    karpo["timeout"] = 3600
    reservations = dict.fromkeys(reservations, 1_063_962)

    class Accepted:
        def launch(self, *_args):
            return f"{karpo['job']}/executions/run"

    reserve_and_launch(
        store,
        Accepted(),
        manifest,
        "attempt",
        reservations=reservations,
        allowances=allowances,
        mode="delayed",
        karpo=karpo,
        verify_image=lambda _: None,
    )
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["reservations_by_attempt"]["attempt"]["timeout"] == 3600
    assert all(state["spent"][window] == 1_063_962 for window in reservations)


def test_unreserved_fence_refuses_a_reserved_claim():
    store, manifest, karpo, reservations, allowances = karpo_setup()
    with pytest.raises(TimeoutError):
        reserve_and_launch(
            store,
            Launch(fail=True),
            manifest,
            "attempt",
            reservations=reservations,
            allowances=allowances,
            mode="delayed",
            karpo=karpo,
            verify_image=lambda _: None,
        )
    with pytest.raises(ValueError, match="has a reservation"):
        fence_unreserved_karpo(
            store, model=karpo["model"], claim_id=karpo["claim_id"], attempt_id="attempt"
        )


def test_unreserved_fence_rechecks_after_a_competing_reservation(monkeypatch):
    store, manifest, karpo, reservations, allowances = karpo_setup()
    original_put = store.put
    conflicted = False

    def competing_put(key, data, generation):
        nonlocal conflicted
        if key == "dispatch/admission.json" and not conflicted:
            conflicted = True
            monkeypatch.setattr(store, "put", original_put)
            with pytest.raises(TimeoutError):
                reserve_and_launch(
                    store,
                    Launch(fail=True),
                    manifest,
                    "attempt",
                    reservations=reservations,
                    allowances=allowances,
                    mode="delayed",
                    karpo=karpo,
                    verify_image=lambda _: None,
                )
            raise PreconditionFailed()
        return original_put(key, data, generation)

    monkeypatch.setattr(store, "put", competing_put)
    with pytest.raises(ValueError, match="has a reservation"):
        fence_unreserved_karpo(
            store, model=karpo["model"], claim_id=karpo["claim_id"], attempt_id="attempt"
        )


def test_bridge_fences_before_releasing_bound_claim(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    store, _, karpo, _, _ = karpo_setup()
    claim = {
        "claim_id": karpo["claim_id"],
        "attempt_id": "attempt",
        "phase": "bound",
        "execution": None,
    }

    def bridge(action, body):
        state = json.loads(store.get("dispatch/admission.json")[0])
        assert "attempt" in state["attempts"]
        assert action == "settle" and body["packets"] == {"retain": [], "rejected": []}
        return {"status": "applied"}

    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    assert pilot._karpo_release_bound(store, karpo["model"], claim) == "applied"


def test_disabled_scheduled_tick_does_not_migrate_the_legacy_ledger(monkeypatch, capsys):
    from scripts import decision_batch_pilot as pilot

    store = Store()
    legacy = {"schema_version": 1, "spent": {}, "attempts": [], "selected": {}, "outstanding": None}
    store.put("dispatch/admission.json", canonical_json(legacy).encode(), 0)
    before = store.get("dispatch/admission.json")
    monkeypatch.setenv("CITYPODS_BATCH_BUCKET", "example-bucket")
    monkeypatch.delenv("DECISION_BATCH_KARPO_LIVE_ENABLED", raising=False)
    monkeypatch.setattr(pilot, "_access_token", lambda: "token")
    monkeypatch.setattr(pilot, "GCSObjectStore", lambda *_: store)
    monkeypatch.setattr(pilot, "_karpo_bridge_post", lambda *_: {"status": "idle"})
    assert pilot.main(["karpo-tick"]) == 0
    assert store.get("dispatch/admission.json") == before
    assert json.loads(capsys.readouterr().out)["decision_batches"] == {
        "karpo-9b-fp8": "idle",
        "karpo-12b-fp8": "idle",
    }


def test_bridge_admission_binds_before_reserving_and_submits_once(monkeypatch):
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from citypods.gpu_launch.profiles import load_profiles
    from scripts import decision_batch_pilot as pilot
    from tests.test_decision_batch_worker import RequestError, _cloud_module

    store = Store()
    migrate_admission_v2(store)
    model = "karpo-9b-fp8"
    payload = pilot._karpo_canary_packets(model, "smoke")[0]
    policy = LLMRequestPolicy(allowed_route_ids=("cloud_run_karpo_9b_fp8",))
    claim = {
        "model": model,
        "mode": "canary",
        "claim_id": "claim",
        "utc_day": datetime.now(UTC).date().isoformat(),
        "packets": [
            {
                "job_id": "one",
                "request_digest": _dispatch_request_digest(payload, policy),
                "payload": payload,
            }
        ],
    }
    pin = {
        "checkpoint": load_profiles()[model].revision,
        "manifest_sha256": "a" * 64,
        "image_digest": "sha256:" + "b" * 64,
    }
    operations = []
    cloud = _cloud_module(monkeypatch)

    class Model:
        def decide_batch(self, requests):
            return [
                {"answers": {qid: {"type": "noul", "noul": 0.8} for qid in request["questions"]}}
                for request in requests
            ]

    class Launcher:
        def max_questions(self):

            return 5000

        job = "projects/test/locations/us-east4/jobs/citypods-karpo-9b-fp8-l4"

        def verify_job(self, *args, **kwargs):
            pass

        def karpo_execution_state(self, execution, manifest_id, attempt_id):
            assert execution == f"{self.job}/executions/run"
            return "succeeded"

        def launch_karpo(self, manifest_id, attempt_id, mode, task_timeout=None):
            state = json.loads(store.get("dispatch/admission.json")[0])
            assert operations[-1]["action"] == "bind_attempt"
            assert state["outstanding_by_model"][model] == attempt_id
            manifest = json.loads(store.get(f"manifests/{manifest_id}.json")[0])
            assert manifest["gpu"] == "L4"
            cloud.run_cloud(
                store,
                manifest_id,
                attempt_id,
                "run",
                pin["image_digest"],
                lambda _: (Model(), RequestError),
                model_revision=pin["checkpoint"],
            )
            return f"{self.job}/executions/run"

    def bridge(action, body):
        if action == "claim":
            return {"status": "claimed", "claim": claim, "offset": body["offset"], "total": 1}
        if action == "status":
            if operations and operations[-1]["action"] == "observe_execution":
                return {"status": "claimed", "claim": {**operations[-1], "phase": "submitted"}}
            return {"status": "claimed", "claim": {"claim_id": "claim", "phase": "claimed"}}
        operations.append(body)
        return {"status": "applied", "completed": body.get("action") == "finish_page"}

    monkeypatch.setattr(pilot, "_karpo_deployment", lambda _: (Launcher(), pin))
    monkeypatch.setattr(pilot, "_karpo_launcher", lambda _: Launcher())
    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    monkeypatch.setenv("DECISION_BATCH_ANCILLARY_MICRODOLLARS", "2000000")
    monkeypatch.setenv("DECISION_BATCH_KARPO_RUNTIME_SA", "runtime@example.iam.gserviceaccount.com")
    assert pilot._karpo_admit(store, model, "canary") == "submitted"
    assert [op["action"] for op in operations] == ["bind_attempt", "observe_execution"]
    assert pilot._karpo_reconcile(store, model) == "succeeded"
    assert operations[-1]["action"] == "finish_pages"
    assert operations[-2]["packets"][0]["output"]["answers"]
    assert not json.loads(store.get("dispatch/admission.json")[0])["outstanding_by_model"]


def test_bridge_budget_hold_releases_unbound_claim(monkeypatch):
    from citypods.compute.llm import _dispatch_request_digest
    from citypods.compute.llm_policy import LLMRequestPolicy
    from citypods.gpu_launch.profiles import load_profiles
    from scripts import decision_batch_pilot as pilot

    store = Store()
    migrate_admission_v2(store)
    state_bytes, generation = store.get("dispatch/admission.json")
    state = json.loads(state_bytes)
    windows = pilot._karpo_active_windows(datetime.now(UTC), "canary")
    state["spent"] = {
        window: (2_000_000 if window == "karpo-canary" else 6_000_000) for window in windows
    }
    store.put("dispatch/admission.json", canonical_json(state).encode(), generation)
    model = "karpo-9b-fp8"
    payload = pilot._karpo_canary_packets(model, "smoke")[0]
    policy = LLMRequestPolicy(allowed_route_ids=("cloud_run_karpo_9b_fp8",))
    claim = {
        "model": model,
        "mode": "canary",
        "claim_id": "claim",
        "utc_day": datetime.now(UTC).date().isoformat(),
        "packets": [
            {
                "job_id": "one",
                "request_digest": _dispatch_request_digest(payload, policy),
                "payload": payload,
            }
        ],
    }
    pin = {
        "checkpoint": load_profiles()[model].revision,
        "manifest_sha256": "a" * 64,
        "image_digest": "sha256:" + "b" * 64,
    }
    operations = []

    class Launcher:
        def max_questions(self):

            return 5000

        job = "projects/test/locations/us-east4/jobs/citypods-karpo-9b-fp8-l4"

        def verify_job(self, *args, **kwargs):
            pass

        def launch_karpo(self, *args, **kwargs):
            raise AssertionError("budget hold must not submit")

    def bridge(action, body):
        if action == "claim":
            return {"status": "claimed", "claim": claim, "offset": body["offset"], "total": 1}
        if action == "status":
            return {"status": "claimed", "claim": {"claim_id": "claim", "phase": "claimed"}}
        operations.append(body)
        return {"status": "applied"}

    monkeypatch.setattr(pilot, "_karpo_deployment", lambda _: (Launcher(), pin))
    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    monkeypatch.setenv("DECISION_BATCH_ANCILLARY_MICRODOLLARS", "2000000")
    monkeypatch.setenv("DECISION_BATCH_KARPO_RUNTIME_SA", "runtime@example.iam.gserviceaccount.com")
    assert pilot._karpo_admit(store, model, "canary") == "budget_hold"
    assert [op["action"] for op in operations] == ["release_unlaunched"]
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert not state["attempts"]
    assert not state["outstanding_by_model"]


def test_karpo_reservation_is_fenced_on_ambiguous_submission():
    store, manifest, karpo, reservations, allowances = karpo_setup()
    launcher = Launch(fail=True)
    kwargs = dict(
        reservations=reservations,
        allowances=allowances,
        mode="delayed",
        karpo=karpo,
        verify_image=lambda digest: None,
    )
    with pytest.raises(TimeoutError):
        reserve_and_launch(store, launcher, manifest, "attempt", **kwargs)
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["outstanding_by_model"][karpo["model"]] == "attempt"
    assert state["reservations_by_attempt"]["attempt"]["state"] == "reserved"
    with pytest.raises(ValueError, match="already used"):
        reserve_and_launch(store, launcher, manifest, "attempt", **kwargs)
    assert len(launcher.calls) == 1


def test_karpo_authenticated_rejection_is_recorded_and_settled(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    store, manifest, karpo, reservations, allowances = karpo_setup()

    class Rejected:
        def launch(self, *_):
            raise KarpoSubmissionRejected(403)

    with pytest.raises(KarpoSubmissionRejected):
        reserve_and_launch(
            store,
            Rejected(),
            manifest,
            "attempt",
            reservations=reservations,
            allowances=allowances,
            mode="delayed",
            karpo=karpo,
            verify_image=lambda _: None,
        )
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["reservations_by_attempt"]["attempt"]["rejection"] == {"http_status": 403}
    assert state["spent"]
    claim = {
        "claim_id": karpo["claim_id"],
        "attempt_id": "attempt",
        "manifest_id": manifest,
        "phase": "bound",
        "execution": None,
    }
    operations = []

    def bridge(action, body):
        if action == "status":
            return {"status": "claimed", "claim": claim}
        operations.append(body)
        return {"status": "applied"}

    monkeypatch.setattr(pilot, "_karpo_bridge_post", bridge)
    assert pilot._karpo_reconcile(store, karpo["model"]) == "rejected"
    assert operations[0]["rejection"] == {"http_status": 403}
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert not state["outstanding_by_model"]
    assert state["reservations_by_attempt"]["attempt"]["state"] == "failed"
    assert state["spent"]


def test_karpo_reservation_blocks_unknown_or_understated_cost():
    store, manifest, karpo, reservations, allowances = karpo_setup()
    launcher = Launch()
    kwargs = dict(
        reservations=reservations,
        allowances=allowances,
        mode="delayed",
        verify_image=lambda digest: None,
    )
    for invalid in (None, -1, 8_000_001):
        with pytest.raises(ValueError):
            reserve_and_launch(
                store,
                launcher,
                manifest,
                "attempt",
                karpo={**karpo, "ancillary_microdollars": invalid},
                **kwargs,
            )
    with pytest.raises(ValueError, match="budget"):
        reserve_and_launch(
            store,
            launcher,
            manifest,
            "attempt",
            karpo=karpo,
            **{**kwargs, "reservations": dict.fromkeys(reservations, 1)},
        )
    assert not launcher.calls


def test_karpo_receipt_selection_keeps_the_slot_until_settlement():
    store, manifest, karpo, reservations, allowances = karpo_setup()

    class Acknowledged:
        def launch(self, manifest_id, attempt_id, mode):
            return f"{karpo['job']}/executions/execution"

    reserve_and_launch(
        store,
        Acknowledged(),
        manifest,
        "attempt",
        reservations=reservations,
        allowances=allowances,
        mode="delayed",
        karpo=karpo,
        verify_image=lambda digest: None,
    )
    row = json.loads(
        gzip.decompress(
            store.get(next(key for key in store.objects if key.startswith("pending/")))[0]
        )
    )
    completion(store, manifest, row)
    receipt = collect(store, manifest, "attempt")
    assert collect(store, manifest, "attempt") == receipt
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["outstanding_by_model"][karpo["model"]] == "attempt"
    assert state["reservations_by_attempt"]["attempt"]["terminal_receipt_id"] == receipt
    finish = {
        "model": karpo["model"],
        "claim_id": karpo["claim_id"],
        "attempt_id": "attempt",
        "manifest_id": manifest,
        "execution": f"{karpo['job']}/executions/execution",
        "receipt_id": receipt,
    }
    with pytest.raises(ValueError, match="not confirmed"):
        finalize_karpo(store, settlement_status="stale", **finish)
    assert finalize_karpo(store, settlement_status="applied", **finish) == "applied"
    assert finalize_karpo(store, settlement_status="replay", **finish) == "replay"
    final = json.loads(store.get("dispatch/admission.json")[0])
    assert karpo["model"] not in final["outstanding_by_model"]
    assert final["spent"] == state["spent"]


def test_karpo_receipt_maps_original_qids_and_detects_tampering():
    from scripts.decision_batch_pilot import _karpo_collect_packets

    store, row, chunk, _, limits = setup()
    binding = {
        "job_id": "job",
        "request_digest": "b" * 64,
        "questions": {
            "original:qid": {"item_id": row["item_id"], "evidence_digest": row["evidence_digest"]}
        },
    }
    manifest = seal_manifest(
        store,
        [chunk],
        model_revision="revision",
        image_digest="image",
        settings={"karpo": {"bindings": [binding]}},
        **limits,
    )
    migrate_admission_v2(store)
    key = "dispatch/admission.json"
    data, generation = store.get(key)
    state = json.loads(data)
    execution = (
        "projects/test/locations/us-east4/jobs/citypods-karpo-9b-fp8-l4/executions/execution"
    )
    state["outstanding_by_model"]["karpo-9b-fp8"] = "attempt"
    state["reservations_by_attempt"]["attempt"] = {
        "model": "karpo-9b-fp8",
        "manifest_id": manifest,
        "execution": execution,
    }
    store.put(key, canonical_json(state).encode(), generation)
    completion(store, manifest, row)
    receipt = collect(store, manifest, "attempt")
    result = _karpo_collect_packets(store, receipt, manifest, "attempt", execution)
    assert result == [
        {
            "job_id": "job",
            "request_digest": "b" * 64,
            "output": {"answers": {"original:qid": {"noul": 0.5}}},
        }
    ]
    output_key = f"attempts/{manifest}/attempt/result.jsonl.gz"
    _, generation = store.get(output_key)
    store.put(output_key, b"tampered", generation)
    with pytest.raises(ValueError, match="output generation or digest"):
        _karpo_collect_packets(store, receipt, manifest, "attempt", execution)


def test_karpo_receipt_reports_a_grade_as_its_expected_level():
    from citypods.judging import moment_task
    from scripts.decision_batch_pilot import _karpo_collect_packets

    store = Store()
    subject = Subject("moment", "subject", "episode", None, None, {})
    item = Item(moment_task.USEFULNESS, "T1", make_evidence("T1", "evidence"), (subject,))
    row = build_items([item])[0]
    limits = {"max_rows": 10, "max_bytes": 100000, "max_estimated_tokens": 10000}
    binding = {
        "job_id": "job",
        "request_digest": "b" * 64,
        "questions": {
            "qid": {"item_id": row["item_id"], "evidence_digest": row["evidence_digest"]}
        },
    }
    manifest = seal_manifest(
        store,
        [put_chunk(store, [row], **limits)],
        model_revision="revision",
        image_digest="image",
        settings={"karpo": {"bindings": [binding]}},
        **limits,
    )
    migrate_admission_v2(store)
    key = "dispatch/admission.json"
    data, generation = store.get(key)
    state = json.loads(data)
    execution = "projects/t/locations/us-east4/jobs/j/executions/execution"
    state["outstanding_by_model"]["karpo-9b-fp8"] = "attempt"
    state["reservations_by_attempt"]["attempt"] = {
        "model": "karpo-9b-fp8",
        "manifest_id": manifest,
        "execution": execution,
    }
    store.put(key, canonical_json(state).encode(), generation)
    probabilities = {"0": 0.1, "1": 0.2, "2": 0.3, "3": 0.4}
    answer = {"type": "score", "score": 3, "expected_level": 2.0, "probabilities": probabilities}
    completion(
        store,
        manifest,
        row,
        result={"schema_version": 1, "item_id": row["item_id"], "status": "ok", "answer": answer},
    )
    receipt = collect(store, manifest, "attempt")
    packets = _karpo_collect_packets(store, receipt, manifest, "attempt", execution)
    assert packets[0]["output"]["answers"] == {
        "qid": {"score": 2.0, "probabilities": probabilities}
    }


def test_karpo_models_reserve_independent_slots_against_one_budget():
    store, first_manifest, first, reservations, allowances = karpo_setup()

    class Acknowledged:
        def __init__(self, job):
            self.job = job

        def launch(self, manifest_id, attempt_id, mode):
            return f"{self.job}/executions/{attempt_id}"

    second = {
        **first,
        "model": "karpo-12b-fp8",
        "claim_id": "second-claim",
        "job": "projects/test/locations/us-east4/jobs/citypods-karpo-12b-fp8-l4",
    }
    chunk_key = next(key for key in store.objects if key.startswith("pending/"))
    data, generation = store.get(chunk_key)
    chunk = {
        "key": chunk_key,
        "generation": generation,
        "sha256": hashlib.sha256(data).hexdigest(),
        "count": 1,
    }
    settings = {
        "launch_mode": "delayed",
        "karpo": {
            "model": second["model"],
            "claim_id": second["claim_id"],
            "utc_day": second["utc_day"],
            "mode": "canary",
        },
    }
    manifest = seal_manifest(
        store,
        [chunk],
        model_revision="revision",
        image_digest=second["image_digest"],
        settings=settings,
        max_rows=10,
        max_bytes=100000,
        max_estimated_tokens=10000,
    )
    for attempt, spec, manifest_id in (
        ("first", first, first_manifest),
        ("second", second, manifest),
    ):
        reserve_and_launch(
            store,
            Acknowledged(spec["job"]),
            manifest_id,
            attempt,
            mode="delayed",
            reservations=reservations,
            allowances=allowances,
            karpo=spec,
            verify_image=lambda digest: None,
        )
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["outstanding_by_model"] == {"karpo-9b-fp8": "first", "karpo-12b-fp8": "second"}
    assert all(state["spent"][window] == 2 * amount for window, amount in reservations.items())


def test_karpo_reservation_rechecks_after_cas_conflict(monkeypatch):
    store, manifest, karpo, reservations, allowances = karpo_setup()
    original = store.put
    conflicts = []

    def put(key, data, generation):
        if key == "dispatch/admission.json" and not conflicts:
            conflicts.append(True)
            raise PreconditionFailed()
        return original(key, data, generation)

    class Acknowledged:
        def launch(self, manifest_id, attempt_id, mode):
            return f"{karpo['job']}/executions/execution"

    monkeypatch.setattr(store, "put", put)
    reserve_and_launch(
        store,
        Acknowledged(),
        manifest,
        "attempt",
        mode="delayed",
        reservations=reservations,
        allowances=allowances,
        karpo=karpo,
        verify_image=lambda digest: None,
    )
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert conflicts == [True]
    assert all(state["spent"][window] == amount for window, amount in reservations.items())


def test_karpo_carries_unresolved_attempt_before_holding_next_launch():
    from scripts.decision_batch_pilot import _karpo_active_windows

    store, first_manifest, first, reservations, allowances = karpo_setup()

    class Acknowledged:
        def __init__(self, job):
            self.job = job

        def launch(self, manifest_id, attempt_id, mode):
            return f"{self.job}/executions/{attempt_id}"

    reserve_and_launch(
        store,
        Acknowledged(first["job"]),
        first_manifest,
        "first",
        mode="delayed",
        reservations=reservations,
        allowances=allowances,
        karpo=first,
        verify_image=lambda digest: None,
    )
    key = "dispatch/admission.json"
    data, generation = store.get(key)
    state = json.loads(data)
    state["reservations_by_attempt"]["first"]["allocations"] = {
        "1900-01": 139_536,
        "karpo-canary": 139_536,
    }
    state["spent"] = {"1900-01": 139_536, "karpo-canary": 139_536}
    store.put(key, canonical_json(state).encode(), generation)

    second = {
        **first,
        "model": "karpo-12b-fp8",
        "claim_id": "second-claim",
        "purpose": "live",
        "job": "projects/test/locations/us-east4/jobs/citypods-karpo-12b-fp8-l4",
    }
    chunk_key = next(key for key in store.objects if key.startswith("pending/"))
    chunk_data, chunk_generation = store.get(chunk_key)
    chunk = {
        "key": chunk_key,
        "generation": chunk_generation,
        "sha256": hashlib.sha256(chunk_data).hexdigest(),
        "count": 1,
    }
    settings = {
        "launch_mode": "delayed",
        "karpo": {
            "model": second["model"],
            "claim_id": second["claim_id"],
            "utc_day": second["utc_day"],
            "mode": "live",
        },
    }
    manifest = seal_manifest(
        store,
        [chunk],
        model_revision="revision",
        image_digest=second["image_digest"],
        settings=settings,
        max_rows=10,
        max_bytes=100000,
        max_estimated_tokens=10000,
    )
    months = _karpo_active_windows(datetime.now(UTC), "live")
    pending = dict.fromkeys(months, 139_536)
    launch_kwargs = dict(
        mode="delayed", reservations=pending, karpo=second, verify_image=lambda digest: None
    )
    with pytest.raises(ValueError, match="allowance exhausted"):
        reserve_and_launch(
            store,
            Acknowledged(second["job"]),
            manifest,
            "second",
            allowances=dict.fromkeys(months, 0),
            **launch_kwargs,
        )
    state = json.loads(store.get(key)[0])
    assert state["reservations_by_attempt"]["first"]["carry_allocations"] == pending
    assert all(state["spent"][month] == 139_536 for month in months)
    reserve_and_launch(
        store,
        Acknowledged(second["job"]),
        manifest,
        "second",
        allowances=dict.fromkeys(months, 6_000_000),
        **launch_kwargs,
    )
    state = json.loads(store.get(key)[0])
    assert all(state["spent"][month] == 279_072 for month in months)


def launch(store, manifest, launcher, attempt="attempt", amount=10):
    return reserve_and_launch(
        store,
        launcher,
        manifest,
        attempt,
        mode="regular",
        reservations={"2026-01": amount},
        allowances={"2026-01": 20},
    )


def test_admission_migration_empty_and_old_launchers_fail_closed():
    empty = Store()
    migrate_admission_v2(empty)
    assert json.loads(empty.get("dispatch/admission.json")[0])["schema_version"] == 2
    store, _, _, manifest, _ = setup()
    migrate_admission_v2(store)
    launcher = Launch()
    with pytest.raises(ValueError, match="schema 1"):
        launch(store, manifest, launcher)
    assert not launcher.calls


def test_admission_migration_loses_cas_without_clobbering_concurrent_change():
    class RacingStore(Store):
        def put(self, key, data, if_generation_match):
            if key == "dispatch/admission.json" and if_generation_match:
                raise PreconditionFailed()
            return super().put(key, data, if_generation_match)

    store = RacingStore()
    old = {"schema_version": 1, "spent": {"2026-12": 123}, "outstanding": None}
    store.put("dispatch/admission.json", canonical_json(old).encode(), 0)
    with pytest.raises(PreconditionFailed):
        migrate_admission_v2(store)
    assert json.loads(store.get("dispatch/admission.json")[0]) == old


def completion(store, manifest, row, *, attempt="attempt", result=None):
    prefix = f"attempts/{manifest}/{attempt}"
    claim = {
        "schema_version": 1,
        "manifest_id": manifest,
        "attempt_id": attempt,
        "execution_id": "execution",
    }
    store.put(f"{prefix}/claim.json", canonical_json(claim).encode(), 0)
    if result is None:
        result = {
            "schema_version": 1,
            "item_id": row["item_id"],
            "status": "ok",
            "answer": {"type": "noul", "noul": 0.5},
        }
    data = gzip.compress((canonical_json(result) + "\n").encode(), mtime=0)
    key = f"{prefix}/result.jsonl.gz"
    generation = store.put(key, data, 0)
    complete = {
        **claim,
        "key": key,
        "generation": generation,
        "sha256": hashlib.sha256(data).hexdigest(),
        "count": 1,
        "telemetry": {},
    }
    store.put(f"{prefix}/completion.json", canonical_json(complete).encode(), 0)


def test_chunks_manifest_repeat_and_limits():
    store, row, chunk, manifest, limits = setup()
    assert put_chunk(store, [row], **limits) == chunk
    assert (
        seal_manifest(
            store,
            [chunk],
            model_revision="rev",
            image_digest="digest",
            settings={"max_len": 4096, "launch_mode": "regular"},
            **limits,
        )
        == manifest
    )
    for rows, options in (([], limits), ([row, row], limits), ([row], {**limits, "max_bytes": 2})):
        with pytest.raises(ValueError):
            put_chunk(store, rows, **options)
    with pytest.raises(ValueError):
        seal_manifest(
            store,
            [{**chunk, "generation": 999}],
            model_revision="rev",
            image_digest="digest",
            settings={},
            **limits,
        )


def test_launch_checks_manifest_image_before_reserving():
    store, _, _, manifest, _ = setup()
    checked = []

    def reject_image(digest):
        checked.append(digest)
        raise ValueError("job image mismatch")

    with pytest.raises(ValueError, match="job image mismatch"):
        reserve_and_launch(
            store,
            None,
            manifest,
            "attempt",
            mode="regular",
            reservations={"2026-01": 10},
            allowances={"2026-01": 20},
            verify_image=reject_image,
        )
    assert checked == ["digest"]
    assert store.get("dispatch/admission.json") is None


def test_ambiguous_launch_fenced_and_allowance():
    store, _, _, manifest, _ = setup()
    launcher = Launch(fail=True)
    with pytest.raises(TimeoutError):
        launch(store, manifest, launcher)
    with pytest.raises(ValueError, match="outstanding"):
        launch(store, manifest, launcher, attempt="another")
    assert len(launcher.calls) == 1
    state = json.loads(store.get("dispatch/admission.json")[0])
    assert state["spent"] == {"2026-01": 10}
    assert state["outstanding"]["mode"] == "regular"


def test_collect_replay_and_budget():
    store, row, _, manifest, _ = setup()
    launch(store, manifest, Launch())
    completion(store, manifest, row)
    receipt = collect(store, manifest, "attempt")
    assert collect(store, manifest, "attempt") == receipt
    with pytest.raises(ValueError, match="selected"):
        launch(store, manifest, Launch(), attempt="next", amount=11)


def test_partial_and_wrong_output_never_release_admission():
    store, row, _, manifest, _ = setup()
    launch(store, manifest, Launch())
    with pytest.raises(ValueError, match="completion missing"):
        collect(store, manifest, "attempt")
    completion(
        store,
        manifest,
        row,
        result={"schema_version": 1, "item_id": "wrong", "status": "too_large"},
    )
    with pytest.raises(ValueError):
        collect(store, manifest, "attempt")
    with pytest.raises(ValueError, match="outstanding"):
        launch(store, manifest, Launch(), attempt="next")


def test_failed_settlement_keeps_spend_and_blocks_reuse():
    store, _, _, manifest, _ = setup()
    launch(store, manifest, Launch())
    with pytest.raises(ValueError):
        settle_failed(store, manifest, "wrong")
    settle_failed(store, manifest, "attempt")
    with pytest.raises(ValueError, match="already used"):
        launch(store, manifest, Launch())
    with pytest.raises(ValueError, match="allowance"):
        launch(store, manifest, Launch(), attempt="next", amount=11)
    launch(store, manifest, Launch(), attempt="next", amount=10)


def test_concurrent_dispatch_cas_loser_does_not_launch():
    store, _, _, manifest, _ = setup()
    original_put = store.put

    def race(key, data, if_generation_match):
        if key == "dispatch/admission.json" and if_generation_match == 0:
            original_put(key, b'{"schema_version":1,"spent":{},"outstanding":{}}', 0)
        return original_put(key, data, if_generation_match)

    store.put = race
    launcher = Launch()
    with pytest.raises(PreconditionFailed):
        launch(store, manifest, launcher)
    assert launcher.calls == []


def test_wrong_output_generation_keeps_fence():
    store, row, _, manifest, _ = setup()
    launch(store, manifest, Launch())
    completion(store, manifest, row)
    key = f"attempts/{manifest}/attempt/completion.json"
    old, generation = store.get(key)
    changed = json.loads(old)
    changed["generation"] += 1
    store.put(key, canonical_json(changed).encode(), generation)
    with pytest.raises(ValueError, match="generation or digest"):
        collect(store, manifest, "attempt")
    with pytest.raises(ValueError, match="outstanding"):
        launch(store, manifest, Launch(), attempt="next")


def test_finalize_karpo_reconciles_actual_microdollars_when_provided():
    from scripts import decision_batch_pilot as pilot

    store, manifest, karpo, reservations, allowances = karpo_setup()
    execution = f"{karpo['job']}/executions/execution"

    class _ExecLauncher:
        def launch(self, *_args):
            return execution

    reserve_and_launch(
        store,
        _ExecLauncher(),
        manifest,
        attempt_id="attempt",
        mode="delayed",
        verify_image=lambda _d: None,
        karpo=karpo,
        reservations=reservations,
        allowances=allowances,
    )
    row = json.loads(
        gzip.decompress(
            store.get(next(key for key in store.objects if key.startswith("pending/")))[0]
        )
    )
    completion(store, manifest, row)
    receipt = collect(store, manifest, "attempt")
    finalize_karpo(
        store,
        model=karpo["model"],
        claim_id=karpo["claim_id"],
        attempt_id="attempt",
        manifest_id=manifest,
        execution=execution,
        receipt_id=receipt,
        settlement_status="applied",
        actual_microdollars=62_211,
        usage_metrics={"billable_instance_seconds": 205.55},
    )
    state = json.loads(store.get("dispatch/admission.json")[0])
    attempt = state["reservations_by_attempt"]["attempt"]
    assert attempt["original_allocations"] == reservations
    assert attempt["allocations"] == {k: min(v, 62_211) for k, v in reservations.items()}
    assert attempt["reconciled_microdollars"] == 62_211
    assert attempt["monitoring_usage"] == {"billable_instance_seconds": 205.55}

    class FakeLauncher:
        def karpo_execution_usage(self, _exec):
            return {
                "billable_instance_seconds": 205.547749,
                "cpu_allocation_seconds": 882.202148,
                "memory_allocation_gib_seconds": 3288.763986,
            }

    cost, _ = pilot._karpo_monitoring_cost_microdollars(FakeLauncher(), execution)
    assert cost == 54096  # 205.55 GPU-s, 882.2 vCPU-s, 3,288.8 GiB-s at the delayed us-east4 rates


def test_admission_stops_at_the_daily_launch_limit_without_claiming(monkeypatch):
    """Every extra tick on a launched day used to claim and release the whole queue."""
    from scripts import decision_batch_pilot as pilot

    store = Store()
    migrate_admission_v2(store)
    model = "karpo-9b-fp8"
    state = json.loads(store.get("dispatch/admission.json")[0])
    today = datetime.now(UTC).date().isoformat()
    state["last_launch_utc_day"][model] = today
    state["launch_count_by_model"] = {model: {"utc_day": today, "count": 4}}
    store.put(
        "dispatch/admission.json",
        json.dumps(state).encode(),
        store.get("dispatch/admission.json")[1],
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("must not touch the Worker or the deployment")

    monkeypatch.setattr(pilot, "_karpo_deployment", forbidden)
    monkeypatch.setattr(pilot, "_karpo_export_claim", forbidden)
    monkeypatch.setattr(pilot, "_karpo_bridge_post", forbidden)
    assert pilot._karpo_admit(store, model, "live") == "daily_limit"
    # Another model, or yesterday's launch, is not affected.
    assert not pilot._daily_limit_reached(store, "karpo-12b-fp8")
    state["last_launch_utc_day"][model] = "2000-01-01"
    store.put(
        "dispatch/admission.json",
        json.dumps(state).encode(),
        store.get("dispatch/admission.json")[1],
    )
    assert not pilot._daily_limit_reached(store, model)


def test_launch_count_starts_at_one_for_a_ledger_without_counts():
    from citypods.judging.decision_batch_transport import karpo_launches_on

    state = {"last_launch_utc_day": {"karpo-9b-fp8": "2026-12-23"}}
    assert karpo_launches_on(state, "karpo-9b-fp8", "2026-12-23") == 1
    assert karpo_launches_on(state, "karpo-9b-fp8", "2026-12-24") == 0
    state["launch_count_by_model"] = {"karpo-9b-fp8": {"utc_day": "2026-12-23", "count": 3}}
    assert karpo_launches_on(state, "karpo-9b-fp8", "2026-12-23") == 3
