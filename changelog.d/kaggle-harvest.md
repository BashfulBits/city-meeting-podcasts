- **Kaggle harvester (review/73 PR 3c).** `citypods compute kaggle-harvest` reads what the
  `kaggle-ingest` Worker staged in R2 (and, only when the run summary reports unsent items, the
  kernel's single `spool.tar`), treats it all as untrusted (identity, provenance, pinned versions,
  sizes, SHA-256, timed words), writes validated artifacts to their final content-addressed keys and
  adopts them through the existing worker path, so records land before leases settle. Kernel-reported
  failures map to the existing quarantine/timeout/invalid-words backoff; items that never reported
  are requeued without a failure count. Quota is settled from the kernel's wall time in the run's
  own weekly cycle. Untrusted results block the next dispatch until a human allows it
  (`KAGGLE_ALLOW_AFTER_REJECTION=1`). No recipe, artifact or pipeline-version change.
