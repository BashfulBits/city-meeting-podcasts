- **Terminal leases are kept out of the discovery candidate set, so a scan no longer pays for
  finished work.** `work_leases.claim` refuses a `done`/`failed` lease at the current recipe for the
  price of a Class-B GET, but the manifest-derived candidate list still contained those episodes:
  the 2026-12-03 worker report showed 7,647 failed plus 1,167 done leases among 12,214 pending ASR
  entries (`review/r2-class-b-usage-audit-2026-10-18.md` R2B-02). Every worker, every run, probed
  them again. A terminal settle (`release(..., suppress=True)`, the worker failure path, and the
  reaper's inferred completion) now records the item in a derived snapshot at
  `work-suppression/<pipeline-version>/bucket-<n>.json`, and discovery drops those candidates before
  the claim loop — one bounded read of `SUPPRESSION_BUCKET_COUNT` (64) buckets per scan instead of
  one refused probe per finished episode, and the run summary reports `suppressed`.
- **The snapshot is derived and fail-open, never claim authority.** An entry is written only *after*
  a terminal settle succeeds (never for a queued or leased item), it is keyed by pipeline version so
  a recipe bump starts an empty snapshot, an absent/unreadable/corrupt bucket yields the full
  candidate list, and the authoritative GET/CAS before a real claim is unchanged. Suppression can
  therefore only remove probes that would have been refused anyway — it cannot hide claimable work.
- **Reopens and drift stay visible.** `compute requeue-failed-work-leases` (operator recovery)
  deletes the entry when it reopens a lease, so the item is scanned again, and a clear that fails to
  write is reported as `clear_failed` in the summary instead of being swallowed — re-running the
  command is safe and finishes it (the already-`queued` lease's entry is cleared by that path);
  entries also stop suppressing after `SUPPRESSION_TTL_DAYS` (7), and lapsing costs only one refused
  probe because that refusal re-suppresses a still-terminal item.
- **The pre-existing terminal backlog is learned from refused claims, not backfilled by script.**
  A refused same-recipe terminal lease is authoritative evidence that the item is finished, so the
  claim path records it (`suppress_refusals`, on for both worker classes) — the first scan pays
  those probes, every later scan skips them. No census script, no bulk rewrite, and nothing is
  suppressed on a lease that is merely held.
- **No pipeline-version bump and no backfill.** No artifact recipe changed: stored transcripts,
  leases and records are untouched, and nothing is re-transcribed. Existing terminal leases stay
  terminal — reopening them remains the explicit `compute requeue-failed-work-leases` action the
  audit requires not be automatic. The saving builds up over the scans that discover each finished
  item, then holds at one 64-bucket read per scan.
- **Reading the snapshot is a pure read; pruning rides writes.** A scan performs exactly
  `SUPPRESSION_BUCKET_COUNT` bucket GETs — no lease reads, no writes, no repair work — so discovery
  never mutates coordination state. Aged entries are ignored at read time and compacted by the next
  write of their bucket, which keeps the snapshot bounded without a repair sweep.
