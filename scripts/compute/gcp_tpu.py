"""Set up, provision and run the ``gcp-tpu`` Spot v5e worker (review/72 §14, review/76 §6.2).

    python scripts/compute/gcp_tpu.py spec              # print VM plan and worker env JSON
    python scripts/compute/gcp_tpu.py setup   [--yes]   # APIs and worker service account
    python scripts/compute/gcp_tpu.py secrets [--yes]   # copy credentials from this shell
    python scripts/compute/gcp_tpu.py create  [--yes]   # create Spot v5litepod-1 (zone fallback)
    python scripts/compute/gcp_tpu.py provision [--yes] # install code and dependencies on the VM
    python scripts/compute/gcp_tpu.py run     [--yes]   # worker task(s); --work-class picks one
    python scripts/compute/gcp_tpu.py delete  [--yes]   # delete the TPU VM

Without ``--yes`` every step only prints the commands it would run. Spend is capped by the
``gcp-tpu`` budget in ``config/site_config.yml`` (carved out of ``gcp-credit-2026-12`` alongside
``gcp-batch``); a GCP budget alert is only a notification.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT = os.environ.get("CITYPODS_GCP_PROJECT", "citypods-decisions")
SERVICE_ACCOUNT = "citypods-diarize-worker"
SECRET_PREFIX = "citypods-diarize-"
CAMPAIGN_LABEL = "diarize-backfill-2026-12"
ACCELERATOR_TYPE = "v5litepod-1"
# Standard TPU v5e runtime image; confirm availability with
# `gcloud compute tpus versions list --zone=<zone>` before creating live.
DEFAULT_RUNTIME_VERSION = "v2-alpha-tpuv5-lite"
# US-only v5litepod-1 Spot zones (non-US zones excluded to avoid cross-continent egress/latency
# to B2 us-west and R2). Ordered with untested zones near B2 us-west first (above median),
# then untested US East zones, with zones showing heavy preemption since 2026-12-29T13:28Z
# (us-east1-c, us-west1-c) demoted to the bottom.
DEFAULT_ZONES = (
    # Untested, closest to B2 us-west (api002/f002)
    "us-west4-a",
    "us-west4-b",
    "us-south1-a",
    "us-south1-b",
    "us-central1-a",
    # Untested, US East
    "us-east1-b",
    "us-east4-b",
    "us-east5-a",
    "us-east5-b",
    "us-east5-c",
    # Demoted: heavy Spot preemption observed 2026-12-29/30 (median ~24-25m)
    "us-east1-c",
    "us-west1-c",
)
DEFAULT_VM_NAME = "citypods-diarize-v5e"
DEFAULT_REPO_DIR = "$HOME/city-meeting-podcasts"
DEFAULT_JAX_CACHE_DIR = "$HOME/jaxcache"
# Default v2-alpha-tpuv5-lite image ships Python 3.10 as `python3`, below requires-python >=3.11.
DEFAULT_PYTHON = "$HOME/venv/bin/python"
MAX_TASKS = 100
REPO_ROOT = Path(__file__).resolve().parents[2]
SETUP_SCRIPT = Path(__file__).with_name("tpu_vm_setup.sh")
# What the worker needs from the checkout; no tests, docs or local files.
SOURCE_PATHS = ("citypods", "scripts", "config", "pyproject.toml", "README.md")
# Where ``tpu_vm_setup.sh`` puts the pinned ``whisper_jax`` package.
WHISPER_JAX_DIR = "$HOME/wj"
SECRETS = (
    "B2_KEY_ID",
    "B2_APP_KEY",
    "B2_BUCKET",
    "B2_ENDPOINT",
    "B2_PUBLIC_BASE_URL",
    "B2_PRIVATE_KEY_ID",
    "B2_PRIVATE_APP_KEY",
    "B2_PRIVATE_BUCKET",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "CLOUDFLARE_ACCOUNT_ID",
)
# Optional override; private_b2_from_env() falls back to B2_ENDPOINT when unset.
OPTIONAL_SECRETS = ("B2_PRIVATE_ENDPOINT",)
# Every work class writes to the public bucket: record commits (``state/``) live there, and
# transcription also uploads transcripts.  The read-only ``B2_KEY_ID`` above cannot, so the VM loads
# a separate write-capable key in its place (review/72 §14.1).
PUBLIC_WRITE_SECRETS = {
    "B2_KEY_ID": "B2_PUBLIC_WRITE_KEY_ID",
    "B2_APP_KEY": "B2_PUBLIC_WRITE_APP_KEY",
}
DEFAULT_WORK_CLASS = "transcript-diarize"
# Longer than one task: finished leases settle when the run ends.
_LEASE_ENV = {"CITYPODS_WORKER_LEASE_TTL_SECONDS": "43200"}
WORKER_ENVS = {
    "transcript-diarize": {
        "CITYPODS_WORKER_WORK_CLASS": "transcript-diarize",
        "CITYPODS_DIARIZE_ENGINE": "tpu-jax",
        **_LEASE_ENV,
    },
    "transcript-asr": {
        "CITYPODS_WORKER_WORK_CLASS": "transcript-asr",
        "CITYPODS_ASR_ENGINE": "tpu-jax",
        "CITYPODS_WORKER_ASR_DEVICE": "tpu",
        "CITYPODS_WORKER_GPU_TYPE": "tpu-v5e",
        # The VM has 47 GB. Transcribing takes about 22 GB after the first item, and each prefetched
        # recording takes several times its decoded size while it is decoded and scanned for speech.
        # The shared defaults (8 items, 12 GB decoded) ran out of memory on 4 h recordings.
        "CITYPODS_ASR_PREFETCH": "2",
        "CITYPODS_ASR_PREFETCH_GB": "3",
        **_LEASE_ENV,
    },
}


def service_account() -> str:
    return f"{SERVICE_ACCOUNT}@{PROJECT}.iam.gserviceaccount.com"


def vm_create_command(
    name: str,
    zone: str,
    *,
    runtime_version: str = DEFAULT_RUNTIME_VERSION,
) -> list[str]:
    """The ``gcloud`` command to create one Spot ``v5litepod-1`` TPU VM in *zone*."""
    return [
        "gcloud",
        "compute",
        "tpus",
        "tpu-vm",
        "create",
        name,
        f"--project={PROJECT}",
        f"--zone={zone}",
        f"--accelerator-type={ACCELERATOR_TYPE}",
        f"--version={runtime_version}",
        "--spot",
        f"--service-account={service_account()}",
        "--scopes=https://www.googleapis.com/auth/cloud-platform",
        f"--labels=campaign={CAMPAIGN_LABEL}",
    ]


def vm_spec(
    *,
    name: str = DEFAULT_VM_NAME,
    zones: tuple[str, ...] = DEFAULT_ZONES,
    runtime_version: str = DEFAULT_RUNTIME_VERSION,
    jax_cache_dir: str = DEFAULT_JAX_CACHE_DIR,
    work_class: str = DEFAULT_WORK_CLASS,
) -> dict:
    """Declarative summary of the Spot v5e worker VM and its runtime environment."""
    return {
        "project": PROJECT,
        "name": name,
        "accelerator_type": ACCELERATOR_TYPE,
        "provisioning_model": "SPOT",
        "runtime_version": runtime_version,
        "zones": list(zones),
        "service_account": service_account(),
        "labels": {"campaign": CAMPAIGN_LABEL},
        "environment": {
            **WORKER_ENVS[work_class],
            "JAX_COMPILATION_CACHE_DIR": jax_cache_dir,
        },
        "secrets": list(SECRETS),
        "optional_secrets": list(OPTIONAL_SECRETS),
        "public_write_secrets": list(PUBLIC_WRITE_SECRETS.values()),
    }


def _shell_path(path: str) -> str:
    """Quote *path* for bash while still allowing a leading ``$HOME/`` or ``~/`` to expand."""
    for prefix in ("$HOME/", "~/"):
        if path.startswith(prefix):
            return '"$HOME/"' + shlex.quote(path[len(prefix) :])
    return shlex.quote(path)


def remote_run_command(
    *,
    repo_dir: str,
    vm_name: str,
    task_index: int,
    jax_cache_dir: str = DEFAULT_JAX_CACHE_DIR,
    python_bin: str = DEFAULT_PYTHON,
    include_optional_endpoint: bool = False,
    work_class: str = DEFAULT_WORK_CLASS,
    max_claims: int | None = None,
) -> str:
    """Build the remote shell command that loads secrets into env and runs one worker task.

    Secrets are fetched inside the remote shell via Secret Manager and exported directly into the
    process environment without echoing values or writing them to disk.
    """
    secret_names = (*SECRETS, *OPTIONAL_SECRETS) if include_optional_endpoint else SECRETS
    # A non-login SSH command does not see snap's gcloud.
    lines = ["set -euo pipefail", "set +x", 'export PATH="$PATH:/snap/bin"']
    for name in secret_names:
        secret = shlex.quote(f"{SECRET_PREFIX}{PUBLIC_WRITE_SECRETS.get(name, name)}")
        project = shlex.quote(PROJECT)
        lines.append(
            f'export {name}="$(gcloud secrets versions access latest'
            f' --secret={secret} --project={project})"'
        )
    for key, val in WORKER_ENVS[work_class].items():
        lines.append(f"export {key}={shlex.quote(val)}")
    lines.append(f"export PYTHONPATH={_shell_path(WHISPER_JAX_DIR)}")
    if max_claims is not None:
        lines.append(f"export CITYPODS_WORKER_MAX_CLAIMS={int(max_claims)}")
    cache_expr = _shell_path(jax_cache_dir)
    lines.append(f"export JAX_COMPILATION_CACHE_DIR={cache_expr}")
    lines.append(f"mkdir -p {cache_expr}")
    run_id = shlex.quote(f"{vm_name}-{task_index}")
    lines.append(f"export CITYPODS_PROVIDER_RUN_ID={run_id}")
    lines.append(f"cd {_shell_path(repo_dir)}")
    lines.append(f"exec {_shell_path(python_bin)} -m scripts.compute.gcp_tpu_app")
    return "\n".join(lines)


def run(command: list[str], *, yes: bool, stdin: str | None = None) -> None:
    print("$ " + shlex.join(command), flush=True)
    if yes:
        subprocess.run(command, check=True, input=stdin, text=True)


def gcloud(*args: str) -> list[str]:
    return ["gcloud", *args, f"--project={PROJECT}"]


def setup(*, yes: bool) -> None:
    run(
        gcloud("services", "enable", "tpu.googleapis.com", "secretmanager.googleapis.com"),
        yes=yes,
    )
    run(gcloud("iam", "service-accounts", "create", SERVICE_ACCOUNT), yes=yes)
    run(
        [
            "gcloud",
            "projects",
            "add-iam-policy-binding",
            PROJECT,
            f"--member=serviceAccount:{service_account()}",
            "--role=roles/logging.logWriter",
            "--condition=None",
        ],
        yes=yes,
    )


def secrets(*, yes: bool, only: tuple[str, ...] = ()) -> None:
    """Create each secret from this shell's environment, readable only by the worker account.
    Values are sent on stdin and never printed. ``only`` creates just those names, for adding to
    a project that already has the others."""
    missing = [name for name in (only or SECRETS) if not os.environ.get(name)]
    if missing and yes:
        sys.exit(f"set these environment variables first: {', '.join(missing)}")
    names = list(SECRETS)
    for opt in (*OPTIONAL_SECRETS, *PUBLIC_WRITE_SECRETS.values()):
        if os.environ.get(opt):
            names.append(opt)
    for name in only or names:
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


def create(
    name: str,
    zones: tuple[str, ...],
    *,
    runtime_version: str,
    yes: bool,
) -> str | None:
    """Try creating a Spot ``v5litepod-1`` in each zone until one succeeds."""
    last_error: subprocess.CalledProcessError | None = None
    for zone in zones:
        command = vm_create_command(name, zone, runtime_version=runtime_version)
        print("$ " + shlex.join(command), flush=True)
        if not yes:
            continue
        try:
            subprocess.run(command, check=True, text=True)
            return zone
        except subprocess.CalledProcessError as exc:
            print(f"[gcp-tpu] zone {zone} failed ({exc.returncode}); trying next zone", flush=True)
            last_error = exc
    if yes and last_error is not None:
        raise last_error
    return None


def provision(name: str, zone: str, *, repo_dir: str, yes: bool) -> None:
    """Copy the committed code to the VM and run ``tpu_vm_setup.sh`` there."""
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "citypods-src.tar.gz"
        run(
            ["git", "-C", str(REPO_ROOT), "archive", "--format=tar.gz", "-o", str(source)]
            + ["HEAD", *SOURCE_PATHS],
            yes=yes,
        )
        run(
            gcloud(
                "compute",
                "tpus",
                "tpu-vm",
                "scp",
                str(source),
                str(SETUP_SCRIPT),
                f"{name}:~",
                f"--zone={zone}",
            ),
            yes=yes,
        )
    remote = f"bash ~/{SETUP_SCRIPT.name} ~/{source.name} {_shell_path(repo_dir)}"
    run(
        gcloud("compute", "tpus", "tpu-vm", "ssh", name, f"--zone={zone}", f"--command={remote}"),
        yes=yes,
    )


def run_tasks(
    name: str,
    zone: str,
    *,
    tasks: int,
    repo_dir: str,
    jax_cache_dir: str,
    python_bin: str,
    include_optional_endpoint: bool,
    work_class: str = DEFAULT_WORK_CLASS,
    max_claims: int | None = None,
    yes: bool,
) -> None:
    for index in range(tasks):
        remote = remote_run_command(
            repo_dir=repo_dir,
            vm_name=name,
            task_index=index,
            jax_cache_dir=jax_cache_dir,
            python_bin=python_bin,
            include_optional_endpoint=include_optional_endpoint,
            work_class=work_class,
            max_claims=max_claims,
        )
        command = gcloud(
            "compute",
            "tpus",
            "tpu-vm",
            "ssh",
            name,
            f"--zone={zone}",
            f"--command={remote}",
        )
        run(command, yes=yes)


def delete(name: str, zone: str, *, yes: bool) -> None:
    run(gcloud("compute", "tpus", "tpu-vm", "delete", name, f"--zone={zone}", "--quiet"), yes=yes)


def _parse_zones(raw: str) -> tuple[str, ...]:
    zones = tuple(z.strip() for z in raw.split(",") if z.strip())
    if not zones:
        raise argparse.ArgumentTypeError("at least one zone is required")
    return zones


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "step", choices=("spec", "setup", "secrets", "create", "provision", "run", "delete")
    )
    parser.add_argument("--name", default=DEFAULT_VM_NAME)
    parser.add_argument("--zone", default=DEFAULT_ZONES[0], help="zone for provision/run/delete")
    parser.add_argument(
        "--zones",
        type=_parse_zones,
        default=DEFAULT_ZONES,
        help="comma-separated Spot v5e fallback zones for create",
    )
    parser.add_argument("--runtime-version", default=DEFAULT_RUNTIME_VERSION)
    parser.add_argument("--jax-cache-dir", default=DEFAULT_JAX_CACHE_DIR)
    parser.add_argument("--python", dest="python_bin", default=DEFAULT_PYTHON)
    parser.add_argument(
        "--repo-dir",
        default=DEFAULT_REPO_DIR,
        help="repo checkout path on the TPU VM",
    )
    parser.add_argument("--work-class", choices=sorted(WORKER_ENVS), default=DEFAULT_WORK_CLASS)
    parser.add_argument("--tasks", type=int, default=1, help="worker runs, one after another")
    parser.add_argument(
        "--max-claims",
        type=int,
        help="run step: cap new items per run (default: the backend's max_claims_per_run)",
    )
    parser.add_argument(
        "--with-private-endpoint",
        action="store_true",
        help="also fetch optional B2_PRIVATE_ENDPOINT secret on the VM",
    )
    parser.add_argument(
        "--only",
        type=lambda raw: tuple(n.strip() for n in raw.split(",") if n.strip()),
        default=(),
        help="secrets step: comma-separated names to create, leaving the others alone",
    )
    parser.add_argument("--yes", action="store_true", help="actually run the gcloud commands")
    args = parser.parse_args(argv)
    if not 1 <= args.tasks <= MAX_TASKS:
        sys.exit(f"--tasks must be between 1 and {MAX_TASKS}")
    if args.max_claims is not None and args.max_claims < 1:
        sys.exit("--max-claims must be at least 1")
    if args.step == "spec":
        print(
            json.dumps(
                vm_spec(
                    name=args.name,
                    zones=args.zones,
                    runtime_version=args.runtime_version,
                    jax_cache_dir=args.jax_cache_dir,
                    work_class=args.work_class,
                ),
                indent=2,
            )
        )
    elif args.step == "setup":
        setup(yes=args.yes)
    elif args.step == "secrets":
        secrets(yes=args.yes, only=args.only)
    elif args.step == "create":
        create(args.name, args.zones, runtime_version=args.runtime_version, yes=args.yes)
    elif args.step == "provision":
        provision(args.name, args.zone, repo_dir=args.repo_dir, yes=args.yes)
    elif args.step == "run":
        run_tasks(
            args.name,
            args.zone,
            tasks=args.tasks,
            repo_dir=args.repo_dir,
            jax_cache_dir=args.jax_cache_dir,
            python_bin=args.python_bin,
            include_optional_endpoint=args.with_private_endpoint,
            work_class=args.work_class,
            max_claims=args.max_claims,
            yes=args.yes,
        )
    elif args.step == "delete":
        delete(args.name, args.zone, yes=args.yes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
