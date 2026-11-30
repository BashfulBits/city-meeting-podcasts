- **`/v2/stats` always reports per-lane pending from the queued rows.** The field used to be
  `null` unless the caller passed `?pending=1` or `?lanes=1`, which made consumers that cannot
  distinguish "not requested" from "nothing queued" fall back to their own hard-coded tables —
  the mechanism review/58 §12.11 recorded for retired lanes, and the same shape as a frozen
  20–30 "pending" floor in the operator widget while the real queue was unchanged. `stats()`
  now counts pending with one grouped read over the partial covering index
  `idx_jobs_queued_purpose` (skipped when the queue is empty, cached 15 s and invalidated by the
  queue counter), and reports `jobs.by_state.queued` from that same row sum so a consumer's
  total equals its lane sum even when the maintained counter has drifted since the last hourly
  recount. Cost is bounded by live queue depth, not retained history; `test/rows-read.test.js`
  pins both halves.
