- **Internal transcribe workers no longer retire their claim budget on lease refusals.**
  A refused probe — a terminal `done`/`failed` lease at the current recipe, or a still-held one —
  used to spend one of the 256 scan-budget units. With a scanned window dense in terminal leases
  (the shape `review/r2-class-b-usage-audit-2026-10-18.md` R2B-02 describes), that exhausted the
  budget before anything was claimed: on 2026-12-03 all three transcribe workers logged
  `scan budget exhausted: attempted=256 candidates=8813 claimed=0 skipped=256` and exited after
  about four minutes of a 290-minute admission window, run after run. `max_scan` now bounds
  *acquired* claims for internal workers, and refusals get a separate bounded allowance
  (`_INTERNAL_SKIP_ALLOWANCE_FACTOR` x the claim budget, default 1,024 probes) that scales with a
  configured `max_scan` and preserves `0` as the documented no-probe setting. External workers
  (Modal/Beam) are unchanged — every attempt still spends a probe — so R2B-01's read-bound
  guarantee holds; the internal per-run envelope rises from ~256 to ~1,280 probes per worker
  (~0.58M R2 Class-B reads/month at five runs/day, three workers), still bounded, versus the
  ~3.88M/month the audit measured before R2B-01. An exhausted refusal allowance is logged
  (`refusal allowance exhausted`) so a still-dense queue stays visible instead of silent.
- **`scanned` is now worker-specific, and the internal budget message says so.** Internal workers
  log `claim budget exhausted: claimed=<n> limit=<cap> candidates=<n> refused=<n>`; external
  workers keep `scan budget exhausted: attempted=<n>`. Nothing branches on `scanned` — its readers
  are the operator summary JSON, the in-loop budget checks, and tests — but `ARCHITECTURE.md` now
  states the difference instead of describing the field as attempts for every worker.
- **`compute requeue-failed-work-leases` accepts a repeatable `--source-key`.** A failed population
  as large as the 2026-12-03 one (7,647 reopenable leases across 12,219 pending items) should be
  reopened in observed stages rather than all at once, per R2B-02; the `reclaim-transcript.yml`
  dispatch now forwards its existing `source_key` input to the requeue operation for the same
  reason. Omitting the flag still means every source is considered, so existing operator runs are
  unchanged.
- **No pipeline-version bump, and no backfill.** This is claim bookkeeping only; no stored
  artifact recipe changed, so nothing is invalidated or re-processed. Existing terminal leases
  remain terminal — reopening them stays an explicit operator action
  (`compute requeue-failed-work-leases`), which the audit's R2B-02 explicitly requires not be
  automatic.
