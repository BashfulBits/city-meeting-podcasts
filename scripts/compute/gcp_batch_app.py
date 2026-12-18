"""In-container entry point for one Cloud Batch task of the ``gcp-batch`` pull worker (review/67).

Runtime storage credentials arrive as Secret Manager environment variables (see ``gcp_batch.py``).
One task is one worker run: pull state, claim until the per-run cap or the campaign budget is
reached, exit.
"""

from __future__ import annotations

import json
import os


def main() -> int:
    import ctranslate2

    # Fail before claiming anything if the GPU is not visible in the container: faster-whisper
    # would otherwise error on every claim and mark each episode failed.
    if ctranslate2.get_cuda_device_count() < 1:
        print("[gcp-batch] no CUDA device visible in the container", flush=True)
        return 1

    from citypods.compute.external_worker import run_worker

    job = os.environ.get("BATCH_JOB_UID", "local")
    task = os.environ.get("BATCH_TASK_INDEX", "0")
    os.environ.setdefault("CITYPODS_PROVIDER_RUN_ID", f"{job}-{task}")
    summary = run_worker(backend="gcp-batch")
    print(json.dumps(summary, sort_keys=True), flush=True)
    # A run that stopped on storage failures must fail its task, not report success.
    return 2 if summary.get("aborted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
