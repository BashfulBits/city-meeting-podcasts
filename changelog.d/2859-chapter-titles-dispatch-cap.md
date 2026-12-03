- **Bound one chapter-titles run to a day of its reserved work.** `llm_lanes["chapter-titles"]` now
  sets `max_dispatches_per_run: 701`, its own reserved jobs for a day (2,804 reserved write units at
  4 per job). On 2026-12-02 a manual catalogue-wide run planned 6,280 title jobs (42 sources, 10,753
  candidate episodes) in 37 minutes; the queue admitted 1,415 and the other 4,865 were persisted as
  `purpose_queue_full` deferred records, which is the 4,865-record backlog the sweep then could not
  drain. A run now plans at most 701 dispatches and leaves the rest for the next two-hourly run, so
  a backfill proceeds at the lane's own arrival rate instead of a burst that outruns the queue.
  Lane-scoped exception to review/58 §12.1 (no client-side per-pass counter): no other lane sets the
  cap, and the Worker's admission budget remains the only enforcement for them.
