"""On a dispatcher-created TPU VM: run the worker until there is no more to do (review/72 §16).

``tpu_vm_boot.sh`` starts this after the install. It loads the storage credentials from Secret
Manager into the environment, runs ``gcp_tpu_app`` in a fresh process each time (each run claims up
to the per-run cap), and reports the outcome to the run log. The boot script deletes the VM.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from citypods.compute import tpu_runs
from citypods.statesync import record_updates_enabled
from scripts.compute import gcp_tpu

DEFAULT_WORK_CLASS = "transcript-asr"
# Items per worker run. A new run sees recordings published since the last one, but the chip idles
# about 10 minutes while the state and the queue are read again. With record update files
# (review/80) records are committed during the run, so diarization makes one run of the VM's whole
# life (about 700 recordings an hour); without them only at its end, so runs are kept shorter.
CLAIMS_PER_RUN = {"transcript-asr": 512, "transcript-diarize": 20000}
WHOLE_FILE_CLAIMS_PER_RUN = {"transcript-asr": 128, "transcript-diarize": 1000}
# A run needs this long to restore the state and be worth starting. The worker itself stops
# claiming shortly before the deadline.
MIN_RUN_SECONDS = 1800
# Two runs in a row that claim work and finish none of it mean something is wrong with this VM.
BARREN_LIMIT = 2
# A refused first claim is not proof the budget is spent: the ledger write can also lose to another
# writer. Try again this many times before ending the VM.
BUDGET_RETRIES = 3
BUDGET_RETRY_SECONDS = 60
# How long to wait after each failed worker run in a row before trying again. A storage outage of a
# few minutes should not end the VM; one more failure after the last wait does.
FAILURE_RETRY_SECONDS = (300, 600, 1200)
# Stop the worker when the VM has less memory than this left. Without swap the VM would freeze
# instead, for hours, billed until its deadline: the kernel's own killer comes too late.
MIN_AVAILABLE_BYTES = 2 * 1024**3
MEMORY_CHECK_SECONDS = 0.5


def load_environment() -> None:
    """Export the worker's secrets and settings. Values are never printed."""
    for name in gcp_tpu.SECRETS:
        secret = gcp_tpu.SECRET_PREFIX + gcp_tpu.PUBLIC_WRITE_SECRETS.get(name, name)
        done = subprocess.run(
            gcp_tpu.gcloud("secrets", "versions", "access", "latest", f"--secret={secret}"),
            capture_output=True,
            text=True,
            check=True,
        )
        os.environ[name] = done.stdout
    work_class = os.environ.get("CITYPODS_WORKER_WORK_CLASS") or DEFAULT_WORK_CLASS
    os.environ.update(gcp_tpu.WORKER_ENVS[work_class])
    # A cap given to the dispatcher for a test run arrives in the environment and wins.
    claims = (CLAIMS_PER_RUN if record_updates_enabled() else WHOLE_FILE_CLAIMS_PER_RUN)[work_class]
    os.environ.setdefault("CITYPODS_WORKER_MAX_CLAIMS", str(claims))
    home = Path.home()
    os.environ["PYTHONPATH"] = str(home / "wj")
    os.environ["JAX_COMPILATION_CACHE_DIR"] = str(home / "jaxcache")
    (home / "jaxcache").mkdir(exist_ok=True)
    os.environ["CITYPODS_PROVIDER_RUN_ID"] = os.environ["CITYPODS_TPU_RUN_ID"]


def _state_dir() -> Path:
    from citypods.config import load_site_config
    from citypods.state import resolve_state_dir

    return resolve_state_dir(load_site_config("config/site_config.yml"), Path("docs"))


def _available_memory(path: str = "/proc/meminfo") -> int | None:
    try:
        for line in Path(path).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _kill(process: subprocess.Popen) -> None:
    """Stop the worker and its helper processes: one left behind would keep the output open, and
    this agent waiting on it."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _guard_memory(process: subprocess.Popen, done: threading.Event) -> None:
    while not done.wait(MEMORY_CHECK_SECONDS):
        left = _available_memory()
        if left is not None and left < MIN_AVAILABLE_BYTES:
            _kill(process)
            print(
                f"[tpu-agent] {left / 1024**3:.1f} GiB of memory left: worker stopped", flush=True
            )
            return


def run_worker_once(timeout_seconds: float) -> tuple[int, dict]:
    """One worker run in its own process. Returns its exit status and summary."""
    # A state directory left by the previous run can keep a file that has changed since: the
    # manifest digests are not updated by merge pushes. Start clean each time.
    shutil.rmtree(_state_dir(), ignore_errors=True)
    process = subprocess.Popen(
        [sys.executable, "-m", "scripts.compute.gcp_tpu_app"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,  # its own process group, for ``_kill``
    )
    timer = threading.Timer(timeout_seconds, _kill, args=(process,))
    timer.start()
    done = threading.Event()
    guard = threading.Thread(target=_guard_memory, args=(process, done), daemon=True)
    guard.start()
    summary: dict = {}
    try:
        # Streamed, so the boot log already holds the progress if the run dies.
        for line in process.stdout:
            print(line, end="", flush=True)
            if line.startswith("{"):
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                if "claimed" in parsed:
                    summary = parsed
        status = process.wait()
    finally:
        timer.cancel()
        done.set()
        guard.join()
    return status, summary


def work(
    storage,
    *,
    run_id: str,
    deadline: datetime,
    max_iterations: int | None = None,
    run_once: Callable[[float], tuple[int, dict]] = run_worker_once,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Run the worker repeatedly, record each run, and return why it stopped."""

    def update(change: Callable[[tpu_runs.TpuRun], None]) -> None:
        def mutate(rows: dict[str, tpu_runs.TpuRun]) -> None:
            if run_id in rows:
                change(rows[run_id])

        tpu_runs.mutate_runs(storage, mutate, now=clock())

    update(lambda row: setattr(row, "started_at", clock().isoformat()))
    barren = 0
    refused = 0
    crashed = 0
    iterations = 0
    reason, detail = tpu_runs.ERROR, ""
    try:
        while True:
            started = clock()
            remaining = (deadline - started).total_seconds()
            if remaining <= MIN_RUN_SECONDS:
                reason = tpu_runs.DEADLINE
                break
            status, summary = run_once(remaining)
            iterations += 1

            def record(row: tpu_runs.TpuRun, summary: dict = summary) -> None:
                row.iterations += 1
                row.claimed += summary.get("claimed") or 0
                row.completed += summary.get("completed") or 0
                row.failed += summary.get("failed") or 0
                # A run that died reported nothing; what it had charged by then still counts.
                spent = summary.get("actual_spend_dollars") or 0.0
                row.spend_dollars += max(spent, row.running_dollars)
                row.running_dollars = 0.0

            update(record)
            if clock() >= deadline:
                reason = tpu_runs.DEADLINE
                break
            if status or not summary or summary.get("aborted"):
                if crashed >= len(FAILURE_RETRY_SECONDS) or (
                    max_iterations and iterations >= max_iterations
                ):
                    reason, detail = tpu_runs.ERROR, f"worker exit {status}"
                    break
                wait = FAILURE_RETRY_SECONDS[crashed]
                crashed += 1
                print(f"[tpu-agent] worker exit {status}; retrying in {wait}s", flush=True)
                left = (deadline - clock()).total_seconds()
                sleep(min(wait, max(left, 0)))
                continue
            crashed = 0
            if summary.get("claimed"):
                refused = 0
                barren = 0 if summary.get("completed") else barren + 1
                if barren >= BARREN_LIMIT:
                    reason, detail = tpu_runs.ERROR, f"{barren} runs completed nothing"
                    break
            elif not summary.get("budget_declined"):
                reason = tpu_runs.DRAINED
                break
            elif refused >= BUDGET_RETRIES:
                reason = tpu_runs.BUDGET
                break
            else:
                refused += 1
                left = (deadline - clock()).total_seconds()
                sleep(min(BUDGET_RETRY_SECONDS, max(left, 0)))
            if max_iterations and iterations >= max_iterations:
                reason = tpu_runs.ITERATIONS
                break
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        update(lambda row: row.end(clock(), reason, detail))
    return reason


def main() -> int:
    load_environment()
    from citypods.config import load_site_config
    from citypods.storage import make_storage

    site_config = load_site_config("config/site_config.yml")
    storage = make_storage(site_config, site_config.get("base_url", ""), Path("docs"))
    reason = work(
        storage,
        run_id=os.environ["CITYPODS_TPU_RUN_ID"],
        deadline=datetime.fromisoformat(os.environ["CITYPODS_TPU_DEADLINE"]),
        max_iterations=int(os.environ.get("CITYPODS_TPU_MAX_ITERATIONS") or 0) or None,
    )
    print(f"[tpu-agent] stopping: {reason}", flush=True)
    return 1 if reason == tpu_runs.ERROR else 0


if __name__ == "__main__":
    raise SystemExit(main())
