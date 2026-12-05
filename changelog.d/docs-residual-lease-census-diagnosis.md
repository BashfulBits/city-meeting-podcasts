- **Residual work-lease census diagnosed.** Review/11 records the detail-mode census of the two
  static `done`-lease buckets: the 107 `manifest=done, artifact=no` rows are duplicate feed views
  whose objects live under another source prefix, and the 58 `MISSING_FROM_MANIFEST` rows are
  intact history under a source the config no longer produces — neither is a record claiming a
  missing object. The section proposes canonical-source lease keying and a dry-run-first prune of
  terminal leases for unconfigured sources; no pipeline behavior changed.
