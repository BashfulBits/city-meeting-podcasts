"""Google Cloud adapters for the deferred decision pilot."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from citypods.gpu_launch.profiles import GpuClass
from citypods.judging.decision_batch_transport import KarpoSubmissionRejected, PreconditionFailed

STORAGE = "https://storage.googleapis.com"
RUN = "https://run.googleapis.com/v2"
MONITORING = "https://monitoring.googleapis.com/v3"
METADATA = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
LAUNCH_FLAGS = {"regular": "--no-delay-execution", "delayed": "--delay-execution"}
JOB_RE = re.compile(r"projects/[a-z0-9-]+/locations/[a-z0-9-]+/jobs/[a-z0-9-]+")
IDENTIFIER_RE = re.compile(r"[a-zA-Z0-9_-]{1,128}")


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read(request: Request) -> bytes:
    with build_opener(_NoRedirects()).open(request, timeout=30) as response:
        data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("Google API response exceeds byte limit")
    return data


def metadata_access_token() -> str:
    """Use the Cloud Run job service identity, with no key files."""
    return json.loads(_read(Request(METADATA, headers={"Metadata-Flavor": "Google"})))[
        "access_token"
    ]


def _authorized(url: str, token: str, data: bytes | None = None) -> Request:
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/octet-stream"
    return Request(url, data=data, headers=headers)


class GCSObjectStore:
    """Read immutable generations and write using Google Cloud Storage preconditions."""

    def __init__(self, bucket: str, access_token: Callable[[], str]) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", bucket):
            raise ValueError("invalid GCS bucket name")
        self.bucket = bucket
        self.access_token = access_token

    def get(self, key: str, generation: int | None = None) -> tuple[bytes, int] | None:
        url = f"{STORAGE}/storage/v1/b/{self.bucket}/o/{quote(key, safe='')}"
        token = self.access_token()
        try:
            if generation is None:
                metadata = json.loads(_read(_authorized(f"{url}?fields=generation", token)))
                generation = int(metadata["generation"])
            query = urlencode({"alt": "media", "generation": generation})
            return _read(_authorized(f"{url}?{query}", token)), generation
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def put(self, key: str, data: bytes, if_generation_match: int) -> int:
        query = urlencode(
            {
                "uploadType": "media",
                "name": key,
                "ifGenerationMatch": if_generation_match,
                "fields": "generation",
            }
        )
        url = f"{STORAGE}/upload/storage/v1/b/{self.bucket}/o?{query}"
        try:
            return int(json.loads(_read(_authorized(url, self.access_token(), data)))["generation"])
        except HTTPError as exc:
            if exc.code == 412:
                raise PreconditionFailed(key) from None
            raise


def cloud_run_command(
    *,
    mode: str,
    job: str,
    region: str,
    manifest_id: str,
    attempt_id: str,
    task_timeout: int | None = None,
) -> list[str]:
    """Build an asynchronous call using a preconfigured job and bounded override values."""
    if not JOB_RE.fullmatch(job) or job.split("/")[3] != region:
        raise ValueError("expected a fully qualified job in the configured region")
    if not IDENTIFIER_RE.fullmatch(manifest_id) or not IDENTIFIER_RE.fullmatch(attempt_id):
        raise ValueError("invalid manifest or attempt ID")
    _, project, _, _, _, job_name = job.split("/")
    timeout = []
    if task_timeout is not None:
        if type(task_timeout) is not int or not 30 <= task_timeout <= 3600:
            raise ValueError("task timeout must be an integer from 30 to 3600 seconds")
        timeout = [f"--task-timeout={task_timeout}s"]
    return [
        "gcloud",
        "beta",
        "run",
        "jobs",
        "execute",
        job_name,
        f"--project={project}",
        f"--region={region}",
        "--async",
        LAUNCH_FLAGS[mode],
        *timeout,
        f"--update-env-vars=DECISION_BATCH_MANIFEST_ID={manifest_id},"
        f"DECISION_BATCH_ATTEMPT_ID={attempt_id}",
    ]


class CloudRunLauncher:
    def __init__(self, job: str, access_token: Callable[[], str]) -> None:
        if not JOB_RE.fullmatch(job):
            raise ValueError("expected a fully qualified Cloud Run job")
        self.job = job
        self.access_token = access_token

    def verify_canary_job(self, image_digest: str) -> None:
        """Fail closed if the billed resources differ from the reserved canary envelope."""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
            raise ValueError("an immutable canary image digest is required")
        url = f"{RUN}/{self.job}"
        job = json.loads(_read(_authorized(url, self.access_token())))
        execution = job.get("template", {})
        task = execution.get("template", {})
        containers = task.get("containers", [])
        if (
            self.job.split("/")[3] not in {"us-central1", "us-east4"}
            or execution.get("taskCount") != 1
            or execution.get("parallelism") != 1
            or task.get("maxRetries") != 0
            or task.get("timeout") != "300s"
            or task.get("gpuZonalRedundancyDisabled") is not True
            or task.get("nodeSelector", {}).get("accelerator") != "nvidia-l4"
            or len(containers) != 1
        ):
            raise ValueError("Cloud Run job does not match the one-task L4 canary envelope")
        container = containers[0]
        env = {entry["name"]: entry.get("value") for entry in container.get("env", [])}
        if (
            not container["image"].endswith(f"@{image_digest}")
            or env.get("CITYPODS_IMAGE_DIGEST") != image_digest
            or container.get("resources", {}).get("limits")
            != {"cpu": "4", "memory": "16Gi", "nvidia.com/gpu": "1"}
        ):
            raise ValueError("canary image or resource limits differ from the reservation")
        required = ["run.jobs.run", "run.jobs.runWithOverrides"]
        request = _authorized(
            f"{url}:testIamPermissions",
            self.access_token(),
            json.dumps({"permissions": required}).encode(),
        )
        request.add_header("Content-Type", "application/json")
        allowed = json.loads(_read(request)).get("permissions", [])
        if not set(required).issubset(allowed):
            raise PermissionError("dispatcher lacks Cloud Run launch permissions")

    def max_questions(self) -> int:
        """The per-execution question ceiling the Job's image was deployed with."""
        job = json.loads(_read(_authorized(f"{RUN}/{self.job}", self.access_token())))
        containers = job.get("template", {}).get("template", {}).get("containers") or [{}]
        env = {entry["name"]: entry.get("value") for entry in containers[0].get("env", [])}
        value = env.get("CITYPODS_MAX_QUESTIONS", "")
        return int(value) if value.isdecimal() else 1000

    def deployment_pin(self) -> dict:
        """The Karpo deployment pin stored in the Job's own environment."""
        job = json.loads(_read(_authorized(f"{RUN}/{self.job}", self.access_token())))
        try:
            containers = job["template"]["template"]["containers"]
            env = {entry["name"]: entry.get("value") for entry in containers[0]["env"]}
            return json.loads(env["CITYPODS_KARPO_DEPLOYMENT_PIN"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise ValueError("trusted Karpo deployment pin is missing or invalid") from None

    def verify_job(
        self,
        image_digest: str,
        gpu: GpuClass,
        *,
        deployment_pin: dict | None = None,
        service_account: str | None = None,
    ) -> None:
        """Fail closed unless the job is the one-task envelope the planner priced for ``gpu``."""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_digest):
            raise ValueError("an immutable image digest is required")
        url = f"{RUN}/{self.job}"
        job = json.loads(_read(_authorized(url, self.access_token())))
        execution = job.get("template", {})
        task = execution.get("template", {})
        containers = task.get("containers", [])
        if (
            self.job.split("/")[3] != gpu.region
            or execution.get("taskCount") != 1
            or execution.get("parallelism") != 1
            or task.get("maxRetries") != 0
            or task.get("gpuZonalRedundancyDisabled") is not True
            or task.get("nodeSelector", {}).get("accelerator") != gpu.accelerator
            or len(containers) != 1
        ):
            raise ValueError(f"Cloud Run job does not match the one-task {gpu.name} envelope")
        container = containers[0]
        env = {entry["name"]: entry.get("value") for entry in container.get("env", [])}
        limits = {"cpu": str(gpu.cpu), "memory": f"{gpu.memory_gib}Gi", "nvidia.com/gpu": "1"}
        declared_gpu = "L4" if deployment_pin is not None and gpu.name == "L4_KARPO" else gpu.name
        if (
            not container["image"].endswith(f"@{image_digest}")
            or env.get("CITYPODS_IMAGE_DIGEST") != image_digest
            or env.get("CITYPODS_DECISION_GPU") != declared_gpu
            or container.get("resources", {}).get("limits") != limits
        ):
            raise ValueError("job image, GPU declaration or resource limits differ from the plan")
        if (deployment_pin is None) != (service_account is None):
            raise ValueError("Karpo verification requires both deployment pin and service account")
        if deployment_pin is not None:
            try:
                actual_pin = json.loads(env.get("CITYPODS_KARPO_DEPLOYMENT_PIN") or "null")
            except (TypeError, ValueError):
                raise ValueError("invalid Karpo deployment pin") from None
            if (
                not service_account
                or actual_pin != deployment_pin
                or deployment_pin.get("image_digest") != image_digest
                or task.get("serviceAccount") != service_account
            ):
                raise ValueError("Karpo deployment pin or service account differs from the plan")
        required = ["run.jobs.run", "run.jobs.runWithOverrides"]
        request = _authorized(
            f"{url}:testIamPermissions",
            self.access_token(),
            json.dumps({"permissions": required}).encode(),
        )
        request.add_header("Content-Type", "application/json")
        allowed = json.loads(_read(request)).get("permissions", [])
        if not set(required).issubset(allowed):
            raise PermissionError("dispatcher lacks Cloud Run launch permissions")

    def launch(
        self, manifest_id: str, attempt_id: str, mode: str, task_timeout: int | None = None
    ) -> str:
        command = cloud_run_command(
            mode=mode,
            job=self.job,
            region=self.job.split("/")[3],
            manifest_id=manifest_id,
            attempt_id=attempt_id,
            task_timeout=task_timeout,
        )
        completed = subprocess.run(
            [*command, "--format=json", "--quiet"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if completed.returncode:
            raise RuntimeError("Cloud Run launch acknowledgement unavailable")
        # The beta SDK returns a v1 Execution resource, including for --async.
        name = json.loads(completed.stdout).get("metadata", {}).get("name")
        if not isinstance(name, str) or not IDENTIFIER_RE.fullmatch(name):
            raise ValueError("Cloud Run launch acknowledgement lacks an execution name")
        return f"{self.job}/executions/{name}"

    def launch_karpo(
        self, manifest_id: str, attempt_id: str, mode: str, task_timeout: int | None = None
    ) -> str:
        """Submit once through the authenticated API; ambiguous replies remain reserved."""
        if (
            mode != "delayed"
            or not re.fullmatch(r"[0-9a-f]{64}", manifest_id)
            or not IDENTIFIER_RE.fullmatch(attempt_id)
            or type(task_timeout) is not int
            or not 30 <= task_timeout <= 3600
        ):
            raise ValueError("invalid Karpo launch overrides")
        body = {
            "overrides": {
                "delayExecution": True,
                "timeout": f"{task_timeout}s",
                "containerOverrides": [
                    {
                        "env": [
                            {"name": "DECISION_BATCH_MANIFEST_ID", "value": manifest_id},
                            {"name": "DECISION_BATCH_ATTEMPT_ID", "value": attempt_id},
                        ]
                    }
                ],
            }
        }
        request = _authorized(
            f"{RUN}/{self.job}:run", self.access_token(), json.dumps(body).encode()
        )
        request.add_header("Content-Type", "application/json")
        try:
            result = json.loads(_read(request))
        except HTTPError as exc:
            if exc.code in (400, 401, 403, 404, 409, 422):
                try:
                    error = json.loads(exc.read(65537)).get("error", {})
                except (ValueError, AttributeError):
                    error = {}
                if (
                    isinstance(error, dict)
                    and error.get("code") == exc.code
                    and isinstance(error.get("status"), str)
                ):
                    raise KarpoSubmissionRejected(exc.code) from None
            raise RuntimeError("Cloud Run submission outcome is ambiguous") from None
        if not isinstance(result, dict):
            raise RuntimeError("Cloud Run submission outcome is ambiguous")
        metadata = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        response = result.get("response") if isinstance(result.get("response"), dict) else {}
        prefix = f"{self.job}/executions/"
        candidates = (metadata.get("name"), metadata.get("target"), response.get("name"))
        for candidate in candidates:
            if (
                isinstance(candidate, str)
                and candidate.startswith(prefix)
                and IDENTIFIER_RE.fullmatch(candidate[len(prefix) :])
            ):
                if self.karpo_execution_state(candidate, manifest_id, attempt_id) != "unknown":
                    return candidate
        raise RuntimeError("Cloud Run submission outcome is ambiguous")

    def execution_state(self, execution: str, manifest_id: str, attempt_id: str) -> str | None:
        """Read a matching execution's terminal Completed condition, if present."""
        prefix = f"{self.job}/executions/"
        if not execution.startswith(prefix) or not IDENTIFIER_RE.fullmatch(
            execution[len(prefix) :]
        ):
            raise ValueError("execution must belong to the configured job")
        description = json.loads(_read(_authorized(f"{RUN}/{execution}", self.access_token())))
        containers = description.get("template", {}).get("containers", [])
        if len(containers) != 1:
            raise ValueError("execution must contain one worker container")
        env = {entry["name"]: entry.get("value") for entry in containers[0].get("env", [])}
        if (
            env.get("DECISION_BATCH_MANIFEST_ID") != manifest_id
            or env.get("DECISION_BATCH_ATTEMPT_ID") != attempt_id
        ):
            raise ValueError("execution does not match the attempt")
        if not description.get("completionTime"):
            return None
        return next(
            (
                condition.get("state")
                for condition in description.get("conditions", [])
                if condition.get("type") == "Completed"
            ),
            None,
        )

    def karpo_execution_state(self, execution: str, manifest_id: str, attempt_id: str) -> str:
        """Read fenced v2 execution state; incomplete or contradictory state is not final."""
        prefix = f"{self.job}/executions/"
        if not execution.startswith(prefix) or not IDENTIFIER_RE.fullmatch(
            execution[len(prefix) :]
        ):
            raise ValueError("execution must belong to the configured job")
        try:
            description = json.loads(_read(_authorized(f"{RUN}/{execution}", self.access_token())))
            if description.get("name") != execution:
                return "unknown"
            containers = description.get("template", {}).get("containers", [])
            if len(containers) != 1:
                return "unknown"
            env = {entry["name"]: entry.get("value") for entry in containers[0].get("env", [])}
            if (
                env.get("DECISION_BATCH_MANIFEST_ID") != manifest_id
                or env.get("DECISION_BATCH_ATTEMPT_ID") != attempt_id
            ):
                return "unknown"
            conditions = [
                c for c in description.get("conditions", []) if c.get("type") == "Completed"
            ]
            if len(conditions) > 1:
                return "unknown"
            condition = conditions[0] if conditions else {}
            state = condition.get("state")
            succeeded = description.get("succeededCount", 0)
            running = description.get("runningCount", 0)
            cancelled = description.get("cancelledCount", 0)
            failed = description.get("failedCount", 0)
            if any(type(n) is not int or n < 0 for n in (succeeded, running, cancelled, failed)):
                return "unknown"
            if description.get("completionTime"):
                if running:
                    return "unknown"
                if (
                    state == "CONDITION_SUCCEEDED"
                    and succeeded == 1
                    and not cancelled
                    and not failed
                ):
                    return "succeeded"
                if state == "CONDITION_FAILED" and not succeeded:
                    reason = str(condition.get("reason", "")).lower()
                    return "cancelled" if cancelled or "cancel" in reason else "failed"
                return "unknown"
            # An execution cancelled while it still waits for a GPU never gets a
            # completionTime, and would otherwise hold its model's only slot for good.
            if (
                state == "CONDITION_FAILED"
                and cancelled == 1
                and not (succeeded or failed or running or description.get("startTime"))
            ):
                return "cancelled"
            if state in ("CONDITION_SUCCEEDED", "CONDITION_FAILED") or succeeded or cancelled:
                return "unknown"
            return "running" if running or description.get("startTime") else "pending"
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return "unknown"

    def karpo_execution_usage(
        self,
        execution: str,
        *,
        min_age_seconds: int = 120,
    ) -> dict[str, float] | None:
        """Query Cloud Monitoring for actual billed instance/CPU/RAM usage of a finished job."""
        prefix = f"{self.job}/executions/"
        if not execution.startswith(prefix) or not IDENTIFIER_RE.fullmatch(
            execution[len(prefix) :]
        ):
            raise ValueError("execution must belong to the configured job")
        parts = self.job.split("/")
        if len(parts) != 6:
            return None
        project, location, job_name = parts[1], parts[3], parts[5]
        try:
            description = json.loads(_read(_authorized(f"{RUN}/{execution}", self.access_token())))
            start_raw = description.get("startTime")
            end_raw = description.get("completionTime")
            if not start_raw or not end_raw:
                return None
            start_dt = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
            end_dt = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
            if (datetime.now(UTC) - end_dt).total_seconds() < min_age_seconds:
                return None
            interval_start = (start_dt - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
            interval_end = (end_dt + timedelta(seconds=180)).isoformat().replace("+00:00", "Z")
            metrics = {
                "billable_instance_seconds": "run.googleapis.com/container/billable_instance_time",
                "cpu_allocation_seconds": "run.googleapis.com/container/cpu/allocation_time",
                "memory_allocation_gib_seconds": (
                    "run.googleapis.com/container/memory/allocation_time"
                ),
            }
            usage: dict[str, float] = {}
            for key, metric_type in metrics.items():
                query = urlencode(
                    {
                        "filter": (
                            f'metric.type="{metric_type}" AND resource.type="cloud_run_job" '
                            f'AND resource.labels.job_name="{job_name}" '
                            f'AND resource.labels.location="{location}"'
                        ),
                        "interval.startTime": interval_start,
                        "interval.endTime": interval_end,
                    }
                )
                payload = json.loads(
                    _read(
                        _authorized(
                            f"{MONITORING}/projects/{project}/timeSeries?{query}",
                            self.access_token(),
                        )
                    )
                )
                total = 0.0
                for series in payload.get("timeSeries", []):
                    for point in series.get("points", []):
                        val = point.get("value", {})
                        if "doubleValue" in val:
                            total += float(val["doubleValue"])
                        elif "int64Value" in val:
                            total += float(int(val["int64Value"]))
                if total <= 0:
                    return None
                usage[key] = round(total, 6)
            return usage
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None

    def matching_karpo_executions(self, manifest_id: str, attempt_id: str) -> list[str]:
        """Find exact attempt overrides; an empty list never proves non-submission."""
        if not IDENTIFIER_RE.fullmatch(manifest_id) or not IDENTIFIER_RE.fullmatch(attempt_id):
            raise ValueError("invalid manifest or attempt identity")
        matches, token = [], None
        seen = set()
        while True:
            query = {"pageSize": 100}
            if token:
                query["pageToken"] = token
            body = json.loads(
                _read(
                    _authorized(
                        f"{RUN}/{self.job}/executions?{urlencode(query)}", self.access_token()
                    )
                )
            )
            executions = body.get("executions", [])
            if not isinstance(executions, list):
                raise ValueError("invalid Cloud Run execution list")
            for item in executions:
                name = item.get("name") if isinstance(item, dict) else None
                prefix = f"{self.job}/executions/"
                if (
                    not isinstance(name, str)
                    or not name.startswith(prefix)
                    or not IDENTIFIER_RE.fullmatch(name[len(prefix) :])
                ):
                    raise ValueError("invalid Cloud Run execution name")
                containers = item.get("template", {}).get("containers", [])
                if len(containers) != 1:
                    raise ValueError("unreadable Cloud Run execution binding")
                env = {entry["name"]: entry.get("value") for entry in containers[0].get("env", [])}
                if (
                    env.get("DECISION_BATCH_MANIFEST_ID") == manifest_id
                    and env.get("DECISION_BATCH_ATTEMPT_ID") == attempt_id
                ):
                    matches.append(name)
            token = body.get("nextPageToken")
            if not token:
                return matches
            if not isinstance(token, str) or token in seen:
                raise ValueError("invalid Cloud Run execution pagination")
            seen.add(token)
