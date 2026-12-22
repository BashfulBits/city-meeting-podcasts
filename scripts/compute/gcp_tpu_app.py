"""On-VM entry point for one Spot TPU v5e run of the ``gcp-tpu`` diarize worker (review/76 §6.2).

Storage credentials (including the private B2 bucket) arrive as environment variables loaded from
Secret Manager by ``gcp_tpu.py``.  One invocation is one worker run: pull state, claim up to the
per-run cap or campaign budget, upload engine artifacts + sidecars to the private store, push
``ep.diarization`` records, settle leases, exit.
"""

from __future__ import annotations

import json
import os


def main() -> int:
    import jax

    # Fail before claiming anything if JAX cannot see a TPU device: otherwise every claim would
    # error and mark its episode failed.
    try:
        tpu_devices = jax.devices("tpu")
    except RuntimeError:
        tpu_devices = []
    if not tpu_devices:
        print("[gcp-tpu] no TPU device visible to JAX", flush=True)
        return 1

    from citypods.compute.external_worker import run_worker

    os.environ.setdefault("CITYPODS_WORKER_WORK_CLASS", "transcript-diarize")
    os.environ.setdefault("CITYPODS_DIARIZE_ENGINE", "tpu-jax")
    os.environ.setdefault("CITYPODS_PROVIDER_RUN_ID", "local")
    summary = run_worker(backend="gcp-tpu")
    print(json.dumps(summary, sort_keys=True), flush=True)
    # A run that stopped on storage failures must fail its task, not report success.
    return 2 if summary.get("aborted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
