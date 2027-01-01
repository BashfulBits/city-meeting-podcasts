"""Entry point for one diarization worker run off the TPU (review/76 §6.4).

Claims ``transcript-diarize`` work under the same leases as the TPU worker, runs the portable
ONNX engine, uploads the artifact and sidecar to the private bucket, pushes the records and
exits.  ``ASR: diarize`` runs it on GitHub's public-repository runners.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime, timedelta

# A claim also has to finish and be committed: the deadline is when claiming stops, less the
# worker's own margin, and must sit well inside the job's time limit.
DEFAULT_RUN_HOURS = 4.0
# Decoded audio held ahead of the model. The shared default (12 GB) is sized for a TPU host and
# does not fit a 16 GB runner beside the queue and the models.
RUNNER_PREFETCH_GB = 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backend", default="github-actions")
    parser.add_argument("--max-claims", type=int, default=500)
    parser.add_argument("--run-hours", type=float, default=DEFAULT_RUN_HOURS)
    args = parser.parse_args(argv)

    from citypods.compute.external_worker import run_worker

    os.environ["CITYPODS_WORKER_WORK_CLASS"] = "transcript-diarize"
    os.environ.setdefault("CITYPODS_DIARIZE_ENGINE", "onnx")
    os.environ.setdefault("CITYPODS_DIARIZE_PREFETCH_GB", str(RUNNER_PREFETCH_GB))
    os.environ.setdefault("CITYPODS_WORKER_MAX_CLAIMS", str(args.max_claims))
    # Short, because a lease is renewed while its item runs: a killed job frees its item soon.
    os.environ.setdefault("CITYPODS_WORKER_LEASE_TTL_SECONDS", "3600")
    os.environ.setdefault(
        "CITYPODS_WORKER_DEADLINE",
        (datetime.now(UTC) + timedelta(hours=args.run_hours)).isoformat(),
    )
    summary = run_worker(backend=args.backend)
    print(json.dumps(summary, sort_keys=True), flush=True)
    # A run that stopped on storage failures, or achieved nothing but failures, must go red.
    broken = summary.get("aborted") or (summary.get("failed") and not summary.get("completed"))
    return 2 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())
