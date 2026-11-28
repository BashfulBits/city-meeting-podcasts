### Changed

- **Dispatch DO row writes, #1844 P5 + P6.** An idle cron tick no longer writes the scheduler row:
  recovery checks that find nothing to reap are held in memory and persisted with the next claim,
  reaped lease, reason change or every ten minutes (idle tick 1 -> 0.15 billed rows, ~1,200
  rows/day). `claim.*`, `reason_counts_today`, `empty_count_today` and `recovery` in `/v2/stats`
  are sampled and may lag (`claim.sampled`); nothing in admission reads them. A job that ends
  `failed` is now retired by consumption: after the deferred sweep records its failure marker it
  deletes the job's B2 payload and calls `/v2/jobs:retire-batch` with `{id, state: "failed",
  payload_key}`, which deletes the row only while it is still `failed` with that payload key
  (3.2 -> 1.05 billed rows per failed job; the 38-day `failed` backlog stops growing). Completed
  results and schema correction are unaffected. `bench/rows-written` gains `/failed`.
