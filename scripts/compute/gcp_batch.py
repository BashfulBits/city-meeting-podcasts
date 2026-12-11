"""Set up, build and submit the ``gcp-batch`` transcription campaign (review/67).

    python scripts/compute/gcp_batch.py job                 # print the Batch job JSON
    python scripts/compute/gcp_batch.py setup  [--yes]      # APIs, repository, service account
    python scripts/compute/gcp_batch.py secrets [--yes]     # copy credentials from this shell
    python scripts/compute/gcp_batch.py build  [--yes]      # build the image with Cloud Build
    python scripts/compute/gcp_batch.py submit [--yes]      # submit the job (spends money)

Without ``--yes`` every step only prints the commands it would run. Spend is capped by the
``gcp-batch`` budget in ``config/site_config.yml``; a GCP budget alert is only a notification.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

PROJECT = os.environ.get("CITYPODS_GCP_PROJECT", "citypods-decisions")
REPOSITORY = "citypods"
SERVICE_ACCOUNT = "citypods-asr-worker"
SECRET_PREFIX = "citypods-asr-"
CAMPAIGN_LABEL = "asr-backfill-2026-12"
SECRETS = (
    "B2_KEY_ID",
    "B2_APP_KEY",
    "B2_BUCKET",
    "B2_ENDPOINT",
    "B2_PUBLIC_BASE_URL",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "CLOUDFLARE_ACCOUNT_ID",
)


def image(region: str, tag: str) -> str:
    return f"{region}-docker.pkg.dev/{PROJECT}/{REPOSITORY}/asr-worker:{tag}"


def service_account() -> str:
    return f"{SERVICE_ACCOUNT}@{PROJECT}.iam.gserviceaccount.com"


def job_spec(*, region: str, image_ref: str, tasks: int) -> dict:
    """One Spot L4 VM that runs ``tasks`` worker runs in sequence."""
    return {
        "taskGroups": [
            {
                "taskSpec": {
                    "runnables": [{"container": {"imageUri": image_ref}}],
                    "environment": {
                        "variables": {
                            "CITYPODS_WORKER_ASR_DEVICE": "cuda",
                            "CITYPODS_WORKER_GPU_TYPE": "L4",
                            "CITYPODS_WORKER_CPU_THREADS": "4",
                            # Longer than one task: finished leases settle when the run ends.
                            "CITYPODS_WORKER_LEASE_TTL_SECONDS": "43200",
                        },
                        "secretVariables": {
                            name: f"projects/{PROJECT}/secrets/{SECRET_PREFIX}{name}"
                            "/versions/latest"
                            for name in SECRETS
                        },
                    },
                    "computeResource": {"cpuMilli": 4000, "memoryMib": 15000},
                    "maxRunDuration": "43200s",
                    # 50001 is Batch's exit code for a Spot preemption.
                    "maxRetryCount": 5,
                    "lifecyclePolicies": [
                        {"action": "RETRY_TASK", "actionCondition": {"exitCodes": [50001]}}
                    ],
                },
                "taskCount": tasks,
                "parallelism": 1,
            }
        ],
        "allocationPolicy": {
            "instances": [
                {
                    "installGpuDrivers": True,
                    "policy": {
                        "machineType": "g2-standard-4",
                        "provisioningModel": "SPOT",
                        "bootDisk": {"sizeGb": "100"},
                    },
                }
            ],
            "location": {"allowedLocations": [f"regions/{region}"]},
            "serviceAccount": {"email": service_account()},
            "labels": {"campaign": CAMPAIGN_LABEL},
        },
        "labels": {"campaign": CAMPAIGN_LABEL},
        "logsPolicy": {"destination": "CLOUD_LOGGING"},
    }


def run(command: list[str], *, yes: bool, stdin: str | None = None) -> None:
    print("$ " + shlex.join(command), flush=True)
    if yes:
        subprocess.run(command, check=True, input=stdin, text=True)


def gcloud(*args: str) -> list[str]:
    return ["gcloud", *args, f"--project={PROJECT}"]


def setup(region: str, *, yes: bool) -> None:
    run(
        gcloud(
            "services",
            "enable",
            "batch.googleapis.com",
            "secretmanager.googleapis.com",
            "artifactregistry.googleapis.com",
            "cloudbuild.googleapis.com",
        ),
        yes=yes,
    )
    run(
        gcloud(
            "artifacts",
            "repositories",
            "create",
            REPOSITORY,
            "--repository-format=docker",
            f"--location={region}",
        ),
        yes=yes,
    )
    run(gcloud("iam", "service-accounts", "create", SERVICE_ACCOUNT), yes=yes)
    for role in (
        "roles/batch.agentReporter",
        "roles/logging.logWriter",
        "roles/artifactregistry.reader",
    ):
        run(
            [
                "gcloud",
                "projects",
                "add-iam-policy-binding",
                PROJECT,
                f"--member=serviceAccount:{service_account()}",
                f"--role={role}",
                "--condition=None",
            ],
            yes=yes,
        )


def secrets(*, yes: bool) -> None:
    """Create each secret from this shell's environment, readable only by the worker account.
    Values are sent on stdin and never printed."""
    missing = [name for name in SECRETS if not os.environ.get(name)]
    if missing and yes:
        sys.exit(f"set these environment variables first: {', '.join(missing)}")
    for name in SECRETS:
        secret = f"{SECRET_PREFIX}{name}"
        run(
            gcloud("secrets", "create", secret, "--data-file=-"),
            yes=yes,
            stdin=os.environ.get(name, ""),
        )
        run(
            gcloud(
                "secrets",
                "add-iam-policy-binding",
                secret,
                f"--member=serviceAccount:{service_account()}",
                "--role=roles/secretmanager.secretAccessor",
            ),
            yes=yes,
        )


def build(region: str, tag: str, *, yes: bool) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    config = {
        "steps": [
            {
                "name": "gcr.io/cloud-builders/docker",
                "args": [
                    "build",
                    "-f",
                    "scripts/compute/gcp_batch.Dockerfile",
                    "-t",
                    image(region, tag),
                    ".",
                ],
            }
        ],
        "images": [image(region, tag)],
        "options": {"machineType": "E2_HIGHCPU_8", "diskSizeGb": 100},
        "timeout": "3600s",
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(config, handle)
    run(gcloud("builds", "submit", str(repo_root), f"--config={handle.name}"), yes=yes)


def submit(region: str, tag: str, tasks: int, *, yes: bool) -> None:
    spec = job_spec(region=region, image_ref=image(region, tag), tasks=tasks)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(spec, handle, indent=2)
    name = f"citypods-asr-{datetime.now(UTC):%m%d-%H%M}"
    run(
        gcloud("batch", "jobs", "submit", name, f"--location={region}", f"--config={handle.name}"),
        yes=yes,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("job", "setup", "secrets", "build", "submit"))
    parser.add_argument("--region", default="us-east4")
    parser.add_argument("--tag", default="campaign")
    parser.add_argument("--tasks", type=int, default=1, help="worker runs, one after another")
    parser.add_argument("--yes", action="store_true", help="run the commands, not just print them")
    args = parser.parse_args(argv)
    if args.step == "job":
        spec = job_spec(
            region=args.region, image_ref=image(args.region, args.tag), tasks=args.tasks
        )
        print(json.dumps(spec, indent=2))
    elif args.step == "setup":
        setup(args.region, yes=args.yes)
    elif args.step == "secrets":
        secrets(yes=args.yes)
    elif args.step == "build":
        build(args.region, args.tag, yes=args.yes)
    else:
        submit(args.region, args.tag, args.tasks, yes=args.yes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
