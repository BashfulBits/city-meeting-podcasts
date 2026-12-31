"""Commit a batch of finished records in a process of its own (review/80).

Merging a batch parses each source's whole record file, seconds of work that holds Python's global
lock. In the worker process that would stop the thread feeding the chip, so the worker writes the
batch to a directory and runs this module on it:

    python -m citypods.compute.record_commit <job directory>

The directory holds ``job.json`` and, under ``state/``, only the records of the batch.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from citypods.records import save_records


def write_job(
    job_dir: Path,
    pending: dict[str, dict],
    *,
    lane: str,
    base_cache_dir: Path,
    site_config: dict | None = None,
) -> None:
    for source_key, records in pending.items():
        save_records(job_dir / "state", source_key, records)
    (job_dir / "job.json").write_text(
        json.dumps(
            {
                "lane": lane,
                "sources": sorted(pending),
                "cache": str(base_cache_dir),
                "site_config": site_config or {},
            }
        )
    )


def run_job(job_dir: Path, storage) -> bool:
    """Merge the batch into the stored records. True when every source is durable."""
    from citypods.records import load_records, protected_blocks_for_lane
    from citypods.statesync import push_records_merged

    job = json.loads((job_dir / "job.json").read_text())
    state_dir = job_dir / "state"
    ok = True
    for source_key in job["sources"]:
        # One source at a time: the largest takes several GB once parsed.
        owned = frozenset(load_records(state_dir, source_key))
        pushed = push_records_merged(
            storage,
            state_dir,
            [source_key],
            protected_blocks=protected_blocks_for_lane(job["lane"]),
            lane=job["lane"],
            owned_uids={source_key: owned},
            compact=False,
            base_cache_dir=Path(job["cache"]),
        )
        ok = ok and pushed == 1
        shutil.rmtree(state_dir / "sources" / source_key, ignore_errors=True)
    return ok


def start(
    pending: dict[str, dict], *, lane: str, base_cache_dir: Path, site_config: dict
) -> Commit:
    job_dir = Path(tempfile.mkdtemp(prefix="citypods-commit-"))
    write_job(job_dir, pending, lane=lane, base_cache_dir=base_cache_dir, site_config=site_config)
    process = subprocess.Popen(
        [sys.executable, "-m", "citypods.compute.record_commit", str(job_dir)]
    )
    return Commit(process, job_dir)


class Commit:
    """A running commit."""

    def __init__(self, process: subprocess.Popen, job_dir: Path):
        self.process, self.job_dir = process, job_dir

    def done(self) -> bool:
        return self.process.poll() is not None

    def result(self) -> bool:
        try:
            return self.process.wait() == 0
        finally:
            shutil.rmtree(self.job_dir, ignore_errors=True)


def main(argv: list[str]) -> int:
    from citypods.storage import make_storage

    job_dir = Path(argv[0])
    site_config = json.loads((job_dir / "job.json").read_text())["site_config"]
    storage = make_storage(site_config, site_config.get("base_url", ""), Path("docs"))
    return 0 if run_job(job_dir, storage) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
