"""Keep the Karpo Cloud Run jobs on an image built from the current checkout (review/59).

``check`` reports whether either job was built from different image inputs; ``deploy`` points both
jobs at a freshly pushed image and rewrites their deployment pins to match.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "citypods-decisions"
REGION = "us-east4"
JOBS = ("citypods-karpo-9b-fp8-l4", "citypods-karpo-12b-fp8-l4")
LABEL = "citypods-inputs"
LOCK = "constraints/decision-gpu.txt"
RUNNER = "workers/decision-batch/run_batch.py"
# What the Dockerfile builds from, apart from the frequently edited citypods package: a change to
# any of these rebuilds the image.
INPUTS = (
    "constraints/decision-gpu.in",
    LOCK,
    "workers/decision-batch/karpo.Dockerfile",
    "workers/decision-batch/cloud_batch.py",
    "workers/decision-batch/run_batch.py",
    "workers/decision-batch/karpo_batch.py",
    "workers/decision-batch/karpo_cloud_batch.py",
    "citypods/judging/karpo_stream.py",
)


def inputs_hash(root: Path = ROOT) -> str:
    """A Cloud Run label value (at most 63 characters) identifying the image inputs."""
    digest = hashlib.sha256()
    for name in INPUTS:
        data = (root / name).read_bytes()
        digest.update(f"{name}\0{len(data)}\0".encode())
        digest.update(data)
    return digest.hexdigest()[:40]


def job_env(job: dict) -> dict[str, str]:
    containers = job["spec"]["template"]["spec"]["template"]["spec"]["containers"]
    return {row["name"]: row.get("value", "") for row in containers[0].get("env", [])}


def update_args(job: dict, image: str, root: Path = ROOT) -> list[str]:
    """The ``gcloud run jobs update`` flags that move one job onto ``image``."""
    match = re.fullmatch(r"[^@\s~]+@(sha256:[0-9a-f]{64})", image)
    if not match:
        raise ValueError("an immutable image reference is required")
    pin = json.loads(job_env(job)["CITYPODS_KARPO_DEPLOYMENT_PIN"])
    pin["image_digest"] = match.group(1)
    pin["lock_sha256"] = hashlib.sha256((root / LOCK).read_bytes()).hexdigest()
    encoded = json.dumps(pin, sort_keys=True, separators=(",", ":"))
    # "^~^" swaps gcloud's list delimiter: the pin is JSON and full of commas.
    ceiling = re.search(r"^MAX_ROWS = (\d+)$", (root / RUNNER).read_text(), re.MULTILINE)
    if not ceiling:
        raise ValueError("the worker's question ceiling is missing")
    env = "~".join(
        (
            f"^~^CITYPODS_IMAGE_DIGEST={match.group(1)}",
            f"CITYPODS_MAX_QUESTIONS={ceiling.group(1)}",
            f"CITYPODS_KARPO_DEPLOYMENT_PIN={encoded}",
        )
    )
    return [
        f"--image={image}",
        f"--update-env-vars={env}",
        f"--update-labels={LABEL}={inputs_hash(root)}",
    ]


def _gcloud(*args: str) -> str:
    command = ["gcloud", "run", "jobs", *args, f"--project={PROJECT}", f"--region={REGION}"]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def _describe(job: str) -> dict:
    return json.loads(_gcloud("describe", job, "--format=json"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check")
    commands.add_parser("deploy").add_argument("--image", required=True)
    args = parser.parse_args(argv)
    if args.command == "check":
        wanted = inputs_hash()
        stale = [j for j in JOBS if _describe(j)["metadata"].get("labels", {}).get(LABEL) != wanted]
        print(f"stale={'true' if stale else 'false'}")
        return 0
    for job in JOBS:
        _gcloud("update", job, *update_args(_describe(job), args.image))
        print(f"updated {job}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
