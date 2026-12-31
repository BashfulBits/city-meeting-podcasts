"""Run log for the unattended Spot TPU dispatcher (review/72 §16).

One row per VM the dispatcher creates, kept in a single CAS object on the coordination backend. The
dispatcher adds the row; the VM marks it started and ended; the dispatcher ends the row of a VM that
disappeared without doing so (preemption, or a boot that failed before it could report).
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta

RUN_LOG_KEY = "state/tpu_dispatch.json"
RUN_LOG_SCHEMA = 1
# About two months at the worst case of one short VM per 30-minute tick is far more than a
# campaign needs; the cap only stops the object growing without bound.
MAX_ROWS = 500

# Why a VM ended. ``DRAINED``: a worker run found nothing to claim.
DRAINED = "drained"
BUDGET = "budget"
DEADLINE = "deadline"
ITERATIONS = "iteration-limit"
ERROR = "error"
PREEMPTED = "preempted"
LOST = "lost"
TIMEOUT = "timeout"
CREATE_FAILED = "create-failed"


@dataclass
class TpuRun:
    run_id: str
    vm_name: str
    zone: str
    sha: str
    created_at: str
    deadline: str | None = None  # the VM stops itself by then
    started_at: str | None = None  # set once the VM is installed and begins working
    ended_at: str | None = None
    end_reason: str | None = None
    detail: str = ""
    iterations: int = 0
    claimed: int = 0
    completed: int = 0
    failed: int = 0
    spend_dollars: float = 0.0  # what the workers charged the budget ledger
    running_dollars: float = 0.0  # charged so far by the worker run still going
    work_class: str = "transcript-asr"

    @property
    def open(self) -> bool:
        return self.ended_at is None

    @classmethod
    def from_dict(cls, raw: dict) -> TpuRun:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in known})

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def charged_dollars(self) -> float:
        return self.spend_dollars + self.running_dollars

    def hours(self, now: datetime) -> float:
        start = datetime.fromisoformat(self.created_at)
        end = datetime.fromisoformat(self.ended_at) if self.ended_at else now
        return max(timedelta(0), end - start).total_seconds() / 3600.0

    def end(self, now: datetime, reason: str, detail: str = "") -> None:
        """Record how the VM ended. The first report wins."""
        if self.open:
            self.ended_at = now.isoformat()
            self.end_reason = reason
            self.detail = detail[:500]

    @property
    def is_failure(self) -> bool:
        """The VM ended for a reason that a new VM would probably hit again."""
        if self.end_reason == ERROR:
            return True
        # Vanished before it ever started working: boot or install failed.
        return self.end_reason in (LOST, TIMEOUT) and self.started_at is None


@dataclass
class Dropped:
    """Totals of the rows removed to keep the log bounded."""

    hours: float = 0.0
    spend_dollars: float = 0.0


def overhead_dollars(
    runs: dict[str, TpuRun], dropped: Dropped, now: datetime, hourly_rate: float
) -> float:
    """What the VMs cost beyond what their workers charged the budget ledger: install, state
    restore, idle time and interrupted runs."""
    hours = dropped.hours + sum(run.hours(now) for run in runs.values())
    charged = dropped.spend_dollars + sum(run.charged_dollars for run in runs.values())
    return max(0.0, hours * hourly_rate - charged)


def _load(storage) -> tuple[dict[str, TpuRun], Dropped, str | None]:
    got = storage.get_bytes(RUN_LOG_KEY)
    if got is None:
        return {}, Dropped(), None
    data, etag = got
    # An unreadable log must stop the dispatcher rather than reset the hours it has spent.
    parsed = json.loads(data)
    runs = {run_id: TpuRun.from_dict(raw) for run_id, raw in parsed["runs"].items()}
    return runs, Dropped(**parsed.get("dropped", {})), etag


def load_runs(storage) -> tuple[dict[str, TpuRun], Dropped]:
    """The rows, and the totals of rows old enough to have been dropped."""
    runs, dropped, _etag = _load(storage)
    return runs, dropped


def mutate_runs(
    storage,
    mutate: Callable[[dict[str, TpuRun]], None],
    *,
    now: datetime,
    max_attempts: int = 8,
    base_sleep: float = 0.05,
    max_sleep: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> dict[str, TpuRun]:
    """Atomic read-modify-write of the run log (same CAS retry shape as ``mutate_budget``)."""
    from citypods.storage import CASConflict

    rng = rng or random
    last: CASConflict | None = None
    for attempt in range(max_attempts):
        runs, dropped, etag = _load(storage)
        mutate(runs)
        ordered = sorted(runs.values(), key=lambda r: (r.created_at, r.run_id))
        excess = ordered[: max(0, len(ordered) - MAX_ROWS)]
        dropped.hours += sum(run.hours(now) for run in excess)
        dropped.spend_dollars += sum(run.charged_dollars for run in excess)
        kept = {run.run_id: run for run in ordered[len(excess) :]}
        body = (
            json.dumps(
                {
                    "schema": RUN_LOG_SCHEMA,
                    "dropped": asdict(dropped),
                    "runs": {run_id: run.to_dict() for run_id, run in kept.items()},
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        ).encode()
        try:
            if etag is None:
                storage.put_cas(RUN_LOG_KEY, body, "application/json", if_none_match="*")
            else:
                storage.put_cas(RUN_LOG_KEY, body, "application/json", if_match=etag)
            return kept
        except CASConflict as exc:
            last = exc
            sleep(min(base_sleep * 2**attempt, max_sleep) * (0.5 + rng.random()))
    assert last is not None
    raise last
