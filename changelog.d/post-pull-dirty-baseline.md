- **Jobs no longer push record files they did not change.** The remote sync manifest is only
  refreshed by whole-file pushes, so its digests for record files written by the merge push were
  stale (43 of 48 on 2026-12-09) and every later job read them as modified. A pull now records the
  digests of the bytes it downloaded as the baseline for "changed since this pull".
