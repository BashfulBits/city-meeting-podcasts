import json
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from citypods.gpu_launch.profiles import GPU_CLASSES
from citypods.judging import decision_batch_cloud as cloud
from citypods.judging.decision_batch_transport import PreconditionFailed
from scripts.decision_batch_pilot import (
    _active_windows,
    _karpo_active_windows,
    _karpo_ancillary_projection,
    _karpo_bridge_post,
    _karpo_deployment,
)

JOB = "projects/test/locations/us-central1/jobs/decision-batch"


def test_karpo_job_requires_exact_deployment_pin_and_service_account(monkeypatch):
    digest = "sha256:" + "a" * 64
    pin = {"image_digest": digest, "model": "karpo-9b-fp8"}
    task = {
        "maxRetries": 0,
        "gpuZonalRedundancyDisabled": True,
        "nodeSelector": {"accelerator": "nvidia-l4"},
        "serviceAccount": "worker@example.test",
        "containers": [
            {
                "image": f"registry/image@{digest}",
                "env": [
                    {"name": "CITYPODS_IMAGE_DIGEST", "value": digest},
                    {"name": "CITYPODS_DECISION_GPU", "value": "L4"},
                    {"name": "CITYPODS_KARPO_DEPLOYMENT_PIN", "value": json.dumps(pin)},
                ],
                "resources": {"limits": {"cpu": "4", "memory": "16Gi", "nvidia.com/gpu": "1"}},
            }
        ],
    }

    def read(request):
        if request.full_url.endswith(":testIamPermissions"):
            permissions = ["run.jobs.run", "run.jobs.runWithOverrides"]
            return json.dumps({"permissions": permissions}).encode()
        template = {"taskCount": 1, "parallelism": 1, "template": task}
        return json.dumps({"template": template}).encode()

    monkeypatch.setattr(cloud, "_read", read)
    launcher = cloud.CloudRunLauncher(JOB.replace("us-central1", "us-east4"), lambda: "token")
    launcher.verify_job(
        digest, GPU_CLASSES["L4_KARPO"], deployment_pin=pin, service_account="worker@example.test"
    )
    with pytest.raises(ValueError, match="deployment pin or service account"):
        launcher.verify_job(
            digest,
            GPU_CLASSES["L4_KARPO"],
            deployment_pin=pin,
            service_account="other@example.test",
        )


def test_karpo_rest_submission_pins_overrides_and_classifies_rejections(monkeypatch):
    import io
    from urllib.error import HTTPError

    from citypods.judging.decision_batch_transport import KarpoSubmissionRejected

    job = JOB.replace("us-central1", "us-east4")
    launcher = cloud.CloudRunLauncher(job, lambda: "token")
    execution = f"{job}/executions/run"
    observed = []

    def read(request):
        observed.append(request)
        return json.dumps({"metadata": {"target": execution}}).encode()

    monkeypatch.setattr(cloud, "_read", read)
    monkeypatch.setattr(launcher, "karpo_execution_state", lambda *args: "pending")
    assert launcher.launch_karpo("a" * 64, "attempt", "delayed", 300) == execution
    body = json.loads(observed[0].data)
    assert body["overrides"]["delayExecution"] is True
    assert body["overrides"]["timeout"] == "300s"
    assert {entry["name"] for entry in body["overrides"]["containerOverrides"][0]["env"]} == {
        "DECISION_BATCH_MANIFEST_ID",
        "DECISION_BATCH_ATTEMPT_ID",
    }
    assert launcher.launch_karpo("a" * 64, "attempt", "delayed", 3600) == execution
    assert json.loads(observed[-1].data)["overrides"]["timeout"] == "3600s"
    with pytest.raises(ValueError, match="invalid Karpo launch"):
        launcher.launch_karpo("a" * 64, "attempt", "delayed", 3630)

    def rejected(status, payload):
        def read_error(request):
            raise HTTPError(request.full_url, status, "error", {}, io.BytesIO(payload))

        monkeypatch.setattr(cloud, "_read", read_error)

    rejected(403, b'{"error":{"code":403,"status":"PERMISSION_DENIED"}}')
    with pytest.raises(KarpoSubmissionRejected) as error:
        launcher.launch_karpo("a" * 64, "attempt", "delayed", 300)
    assert error.value.status == 403
    rejected(429, b'{"error":{"code":429,"status":"RESOURCE_EXHAUSTED"}}')
    with pytest.raises(RuntimeError, match="ambiguous"):
        launcher.launch_karpo("a" * 64, "attempt", "delayed", 300)
    rejected(403, b"not google json")
    with pytest.raises(RuntimeError, match="ambiguous"):
        launcher.launch_karpo("a" * 64, "attempt", "delayed", 300)


def test_reservation_covers_billing_month_boundary():
    pending_at = datetime(2026, 12, 1, 1, tzinfo=UTC)
    assert _active_windows(pending_at) == {"canary", "2026-11", "2026-12"}
    assert _karpo_active_windows(pending_at, "canary") == {"karpo-canary", "2026-11", "2026-12"}
    assert _karpo_active_windows(pending_at, "live") == {"2026-11", "2026-12"}
    with pytest.raises(ValueError):
        _karpo_active_windows(datetime(2026, 12, 1), "canary")


def test_karpo_ancillary_projection_fails_closed(monkeypatch):
    for value in (None, "", "-1", "unknown", "8000001"):
        if value is None:
            monkeypatch.delenv("DECISION_BATCH_ANCILLARY_MICRODOLLARS", raising=False)
        else:
            monkeypatch.setenv("DECISION_BATCH_ANCILLARY_MICRODOLLARS", value)
        with pytest.raises(ValueError):
            _karpo_ancillary_projection()
    monkeypatch.setenv("DECISION_BATCH_ANCILLARY_MICRODOLLARS", "2000000")
    assert _karpo_ancillary_projection() == 2_000_000


@pytest.mark.parametrize("env", [[], [{"name": "CITYPODS_KARPO_DEPLOYMENT_PIN", "value": "x"}]])
def test_karpo_deployment_pin_must_be_on_the_job(monkeypatch, env):
    template = {"template": {"template": {"containers": [{"env": env}]}}}
    monkeypatch.setattr(cloud, "_read", lambda _: json.dumps(template).encode())
    with pytest.raises(ValueError, match="deployment pin"):
        cloud.CloudRunLauncher(JOB, lambda: "token").deployment_pin()


def test_karpo_deployment_rejects_a_pin_for_the_other_model(monkeypatch):
    from scripts import decision_batch_pilot as pilot

    launcher = SimpleNamespace(deployment_pin=lambda: {"model": "karpo-12b-fp8"})
    monkeypatch.setattr(pilot, "_karpo_launcher", lambda _: launcher)
    with pytest.raises(ValueError, match="deployment pin"):
        _karpo_deployment("karpo-9b-fp8")


def test_karpo_bridge_uses_fixed_https_target_without_redirects(monkeypatch):
    import citypods.security

    monkeypatch.setenv("LLM_DISPATCH_V2_URL", "https://worker.example")
    monkeypatch.setenv("DECISION_BATCH_BRIDGE_TOKEN", "bridge-secret")
    checked = []
    monkeypatch.setattr(citypods.security, "validate_source_url", checked.append)

    class Session:
        def post(self, url, **kwargs):
            assert url == "https://worker.example/v2/decision-batches:status"
            assert kwargs["allow_redirects"] is False
            assert kwargs["headers"]["Authorization"] == "Bearer bridge-secret"
            return SimpleNamespace(status_code=200, json=lambda: {"status": "idle"})

    result = _karpo_bridge_post("status", {"schema_version": 1}, session=Session())
    assert result == {"status": "idle"}
    assert checked == ["https://worker.example"]
    with pytest.raises(ValueError):
        _karpo_bridge_post("https://example.test", {}, session=Session())


def test_gcs_reads_pinned_generation(monkeypatch):
    calls = []

    def read(request):
        calls.append(request)
        return b'{"generation":"8"}' if len(calls) == 1 else b"data"

    monkeypatch.setattr(cloud, "_read", read)
    store = cloud.GCSObjectStore("test-bucket", lambda: "opaque")
    assert store.get("pending/item.jsonl.gz") == (b"data", 8)
    assert ["8"] == parse_qs(urlsplit(calls[1].full_url).query)["generation"]
    assert "%2F" in calls[0].full_url
    assert calls[1].get_header("Authorization") == "Bearer opaque"


def test_gcs_cas_and_missing_object(monkeypatch):
    def read(request):
        query = parse_qs(urlsplit(request.full_url).query)
        if request.get_method() == "POST":
            assert query["ifGenerationMatch"] == ["0"]
            assert request.data == b"payload"
            raise HTTPError(request.full_url, 412, "precondition", {}, None)
        raise HTTPError(request.full_url, 404, "not found", {}, None)

    monkeypatch.setattr(cloud, "_read", read)
    store = cloud.GCSObjectStore("test-bucket", lambda: "opaque")
    with pytest.raises(PreconditionFailed):
        store.put("body", b"payload", 0)
    assert store.get("body", 10) is None


def test_launcher_checks_acknowledgement(monkeypatch):
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        return SimpleNamespace(returncode=0, stdout=json.dumps({"metadata": {"name": "e"}}))

    monkeypatch.setattr(cloud.subprocess, "run", run)
    launcher = cloud.CloudRunLauncher(JOB, lambda: "opaque")
    assert launcher.launch("m", "a", "regular") == f"{JOB}/executions/e"
    assert "--no-delay-execution" in commands[0]
    assert "--async" in commands[0]
    assert commands[0][5:7] == ["decision-batch", "--project=test"]
    with pytest.raises(ValueError):
        launcher.launch("m,OTHER=value", "a", "delayed")
    assert len(commands) == 1


def test_terminal_execution_must_match_attempt(monkeypatch):
    response = {
        "completionTime": "2026-11-15T00:00:00Z",
        "conditions": [{"type": "Completed", "state": "CONDITION_FAILED"}],
        "template": {
            "containers": [
                {
                    "env": [
                        {"name": "DECISION_BATCH_MANIFEST_ID", "value": "m"},
                        {"name": "DECISION_BATCH_ATTEMPT_ID", "value": "a"},
                    ],
                }
            ],
        },
    }
    monkeypatch.setattr(cloud, "_read", lambda request: json.dumps(response).encode())
    launcher = cloud.CloudRunLauncher(JOB, lambda: "opaque")
    assert launcher.execution_state(f"{JOB}/executions/e", "m", "a") == "CONDITION_FAILED"
    with pytest.raises(ValueError, match="does not match"):
        launcher.execution_state(f"{JOB}/executions/e", "m", "wrong")
    with pytest.raises(ValueError, match="configured job"):
        launcher.execution_state(f"{JOB}2/executions/e", "m", "a")


def test_karpo_execution_state_requires_matching_complete_execution(monkeypatch):
    execution = f"{JOB}/executions/e"
    response = {
        "name": execution,
        "template": {
            "containers": [
                {
                    "env": [
                        {"name": "DECISION_BATCH_MANIFEST_ID", "value": "m"},
                        {"name": "DECISION_BATCH_ATTEMPT_ID", "value": "a"},
                    ]
                }
            ]
        },
    }
    monkeypatch.setattr(cloud, "_read", lambda request: json.dumps(response).encode())
    launcher = cloud.CloudRunLauncher(JOB, lambda: "token")
    assert launcher.karpo_execution_state(execution, "m", "a") == "pending"
    response["startTime"] = "2026-12-03T00:00:00Z"
    assert launcher.karpo_execution_state(execution, "m", "a") == "running"
    response.update(
        {
            "completionTime": "2026-12-03T00:01:00Z",
            "succeededCount": 1,
            "conditions": [{"type": "Completed", "state": "CONDITION_SUCCEEDED"}],
        }
    )
    assert launcher.karpo_execution_state(execution, "m", "a") == "succeeded"
    assert launcher.karpo_execution_state(execution, "m", "wrong") == "unknown"
    response["runningCount"] = 1
    assert launcher.karpo_execution_state(execution, "m", "a") == "unknown"
    response.update(
        {
            "runningCount": 0,
            "succeededCount": 0,
            "cancelledCount": 1,
            "conditions": [{"type": "Completed", "state": "CONDITION_FAILED"}],
        }
    )
    assert launcher.karpo_execution_state(execution, "m", "a") == "cancelled"


def test_karpo_execution_cancelled_before_start_is_final(monkeypatch):
    """A delayed execution cancelled in the GPU queue has no start or completion time."""
    execution = f"{JOB}/executions/e"
    env = [
        {"name": "DECISION_BATCH_MANIFEST_ID", "value": "m"},
        {"name": "DECISION_BATCH_ATTEMPT_ID", "value": "a"},
    ]
    response = {
        "name": execution,
        "template": {"containers": [{"env": env}]},
        "cancelledCount": 1,
        "conditions": [
            {"type": "Started", "state": "CONDITION_RECONCILING"},
            {"type": "Completed", "state": "CONDITION_FAILED"},
        ],
    }
    monkeypatch.setattr(cloud, "_read", lambda request: json.dumps(response).encode())
    launcher = cloud.CloudRunLauncher(JOB, lambda: "token")
    assert launcher.karpo_execution_state(execution, "m", "a") == "cancelled"
    # Started but not yet complete is still not final.
    response["startTime"] = "2026-12-30T00:00:00Z"
    assert launcher.karpo_execution_state(execution, "m", "a") == "unknown"


def test_karpo_execution_lookup_matches_full_attempt_and_pages(monkeypatch):
    def entry(name, attempt):
        return {
            "name": f"{JOB}/executions/{name}",
            "template": {
                "containers": [
                    {
                        "env": [
                            {"name": "DECISION_BATCH_MANIFEST_ID", "value": "m"},
                            {"name": "DECISION_BATCH_ATTEMPT_ID", "value": attempt},
                        ]
                    }
                ]
            },
        }

    def read(request):
        page = parse_qs(urlsplit(request.full_url).query).get("pageToken")
        body = (
            {"executions": [entry("other", "other")], "nextPageToken": "next"}
            if not page
            else {
                "executions": [entry("match", "a")],
            }
        )
        return json.dumps(body).encode()

    monkeypatch.setattr(cloud, "_read", read)
    launcher = cloud.CloudRunLauncher(JOB, lambda: "token")
    assert launcher.matching_karpo_executions("m", "a") == [f"{JOB}/executions/match"]
    assert launcher.matching_karpo_executions("m", "missing") == []


def test_canary_refuses_more_tasks_or_retries_than_reserved(monkeypatch):
    digest = "sha256:" + "a" * 64
    task = {
        "maxRetries": 0,
        "timeout": "300s",
        "gpuZonalRedundancyDisabled": True,
        "nodeSelector": {"accelerator": "nvidia-l4"},
        "containers": [
            {
                "image": f"registry/project/image@{digest}",
                "env": [{"name": "CITYPODS_IMAGE_DIGEST", "value": digest}],
                "resources": {"limits": {"cpu": "4", "memory": "16Gi", "nvidia.com/gpu": "1"}},
            }
        ],
    }
    template = {"taskCount": 1, "parallelism": 1, "template": task}
    permissions = ["run.jobs.run", "run.jobs.runWithOverrides"]

    def read(request):
        if request.full_url.endswith(":testIamPermissions"):
            assert json.loads(request.data)["permissions"] == [
                "run.jobs.run",
                "run.jobs.runWithOverrides",
            ]
            return json.dumps({"permissions": permissions}).encode()
        return json.dumps({"template": template}).encode()

    monkeypatch.setattr(cloud, "_read", read)
    launcher = cloud.CloudRunLauncher(JOB, lambda: "opaque")
    launcher.verify_canary_job(digest)
    virginia = cloud.CloudRunLauncher(JOB.replace("us-central1", "us-east4"), lambda: "opaque")
    virginia.verify_canary_job(digest)
    unsupported = cloud.CloudRunLauncher(
        JOB.replace("us-central1", "europe-west1"), lambda: "opaque"
    )
    with pytest.raises(ValueError, match="canary envelope"):
        unsupported.verify_canary_job(digest)
    permissions.pop()
    with pytest.raises(PermissionError):
        launcher.verify_canary_job(digest)
    task["containers"][0]["env"][0]["value"] = "sha256:" + "b" * 64
    with pytest.raises(ValueError, match="image or resource"):
        launcher.verify_canary_job(digest)
    task["maxRetries"] = 1
    with pytest.raises(ValueError, match="canary envelope"):
        launcher.verify_canary_job(digest)


def test_karpo_execution_usage_queries_monitoring_and_fails_closed(monkeypatch):
    execution = f"{JOB}/executions/exec-1"
    responses = {
        "billable_instance_time": {"timeSeries": [{"points": [{"value": {"doubleValue": 205.5}}]}]},
        "cpu%2Fallocation_time": {"timeSeries": [{"points": [{"value": {"doubleValue": 882.2}}]}]},
        "memory%2Fallocation_time": {
            "timeSeries": [{"points": [{"value": {"doubleValue": 3288.76}}]}]
        },
    }

    def read(request):
        url = request.full_url
        if url.endswith(f"/{execution}"):
            return json.dumps(
                {
                    "startTime": "2026-12-05T05:15:28Z",
                    "completionTime": "2026-12-05T05:19:47Z",
                }
            ).encode()
        for key, body in responses.items():
            if key in url:
                return json.dumps(body).encode()
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(cloud, "_read", read)
    launcher = cloud.CloudRunLauncher(JOB, lambda: "opaque")
    usage = launcher.karpo_execution_usage(execution, min_age_seconds=0)
    assert usage == {
        "billable_instance_seconds": 205.5,
        "cpu_allocation_seconds": 882.2,
        "memory_allocation_gib_seconds": 3288.76,
    }

    # Fails closed when metrics are missing or HTTP fails.
    responses["billable_instance_time"] = {"timeSeries": []}
    assert launcher.karpo_execution_usage(execution, min_age_seconds=0) is None


def test_karpo_inspect_queries_both_models_read_only(monkeypatch, capsys):
    import scripts.decision_batch_pilot as pilot

    calls = []
    monkeypatch.setattr(
        pilot,
        "_karpo_bridge_post",
        lambda action, body: calls.append((action, body)) or {"model": body["model"]},
    )
    monkeypatch.setattr(pilot, "_access_token", lambda: pytest.fail("needs no cloud token"))
    pilot.main(["karpo-inspect"])
    assert calls == [
        ("inspect", {"schema_version": 1, "model": "karpo-9b-fp8"}),
        ("inspect", {"schema_version": 1, "model": "karpo-12b-fp8"}),
    ]
    assert capsys.readouterr().out.count('"karpo_inspect"') == 2
