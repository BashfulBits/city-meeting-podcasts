"""On-VM entry point for one Spot TPU v5e run of the ``gcp-tpu`` worker (review/72 §14).

Storage credentials arrive as environment variables loaded from Secret Manager by
``gcp_tpu.py``.  One invocation is one worker run of one work class (diarization by default, or
``transcript-asr``): pull state, claim up to the per-run cap or campaign budget, upload the
artifacts, push records, settle leases, exit.
"""

from __future__ import annotations

import json
import os


def _enabled_tasks(site_config_path: str = "config/site_config.yml") -> set[str]:
    from citypods.compute.policy import backend_settings
    from citypods.config import load_site_config

    tasks = backend_settings(load_site_config(site_config_path), "gcp-tpu").get("tasks") or {}
    return set(tasks)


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

    work_class = os.environ.setdefault("CITYPODS_WORKER_WORK_CLASS", "transcript-diarize")
    if work_class == "transcript-asr":
        # Listing the class is the switch (review/72 §14.1): it flips only at the §15 cutover,
        # so a stray run cannot claim the transcription queue before the recipe change lands.
        if work_class not in _enabled_tasks():
            print(f"[gcp-tpu] {work_class} is not listed under compute_backends.gcp-tpu.tasks")
            return 1
        os.environ.setdefault("CITYPODS_ASR_ENGINE", "tpu-jax")
    else:
        os.environ.setdefault("CITYPODS_DIARIZE_ENGINE", "tpu-jax")
    os.environ.setdefault("CITYPODS_PROVIDER_RUN_ID", "local")
    summary = run_worker(backend="gcp-tpu")
    print(json.dumps(summary, sort_keys=True), flush=True)
    # A run that stopped on storage failures must fail its task, not report success.
    return 2 if summary.get("aborted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
