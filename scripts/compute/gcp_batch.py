"""Set up, build and submit the ``gcp-batch`` transcription campaign (review/67).

SUPERSEDED 2026-12-22 by the Google TPU worker (review/72, GH#3334). Do not submit it; this module
is removed at the cutover. A job submitted before that date ran until 2026-12-28 (review/67).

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
MAX_TASKS = 100
# Batch installs the driver on the VM; the container only sees it through these mounts and devices.
GPU_OPTIONS = (
    "--volume /var/lib/nvidia/lib64:/usr/local/nvidia/lib64 "
    "--volume /var/lib/nvidia/bin:/usr/local/nvidia/bin "
    "--device /dev/nvidia0:/dev/nvidia0 "
    "--device /dev/nvidiactl:/dev/nvidiactl "
    "--device /dev/nvidia-uvm:/dev/nvidia-uvm"
)
# The image's pip-installed cuBLAS/cuDNN, then the host driver's libcuda.
LD_LIBRARY_PATH = (
    "/usr/local/lib/python3.12/site-packages/nvidia/cublas/lib:"
    "/usr/local/lib/python3.12/site-packages/nvidia/cudnn/lib:/usr/local/nvidia/lib64"
)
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
                    "runnables": [{"container": {"imageUri": image_ref, "options": GPU_OPTIONS}}],
                    "environment": {
                        "variables": {
                            "CITYPODS_WORKER_ASR_DEVICE": "cuda",
                            "LD_LIBRARY_PATH": LD_LIBRARY_PATH,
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


def pinned(image_ref: str, *, yes: bool) -> str:
    """The digest form of *image_ref*, so a job runs the image that was tested."""
    if not yes or "@" in image_ref:
        return image_ref
    command = gcloud("artifacts", "docker", "images", "describe", image_ref)
    command.append("--format=value(image_summary.digest)")
    digest = subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()
    if not digest.startswith("sha256:"):
        sys.exit(f"could not resolve the digest of {image_ref}")
    return f"{image_ref.rsplit(':', 1)[0]}@{digest}"


def submit(region: str, image_ref: str, tasks: int, *, yes: bool) -> None:
    spec = job_spec(region=region, image_ref=pinned(image_ref, yes=yes), tasks=tasks)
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
    parser.add_argument(
        "--image-region",
        default="us-east4",
        help="region of the image repository; a job in another region reuses it",
    )
    parser.add_argument("--yes", action="store_true", help="run the commands, not just print them")
    args = parser.parse_args(argv)
    # Idle runs after the budget is spent are not charged to the ledger; the reserve covers a
    # bounded number of them.
    if not 1 <= args.tasks <= MAX_TASKS:
        parser.error(f"--tasks must be between 1 and {MAX_TASKS}")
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
        image_ref = image(args.image_region, args.tag)
        submit(args.region, image_ref, args.tasks, yes=args.yes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
