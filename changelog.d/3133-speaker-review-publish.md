- **R7 speaker calibration review publishes again (#3133).** The weekly review job now carries
  `CLOUDFLARE_ACCOUNT_ID`, so routing storage reads the authoritative R2 state manifest instead of
  a stale primary manifest. An exact-path state restore also checks durable storage directly when
  a requested path is absent from a present manifest (unless tombstoned), so a stale or degraded
  index cannot silently empty a scoped restore. `speaker-review package` now reports the true
  reason when private evaluation state is missing or has no candidates instead of blaming the pilot
  body. No pipeline-version bump, backfill, or stored-record invalidation: existing candidates and
  stored reviews are reused as-is.
