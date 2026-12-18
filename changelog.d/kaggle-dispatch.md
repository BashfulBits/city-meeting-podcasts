- **Kaggle dispatcher (review/73 PR 3b).** `citypods compute kaggle-dispatch` selects the next
  long-first items with the pull worker's own ordering and admission, claims them under one
  `kaggle:<run_id>` owner, reserves the planned wall seconds in the weekly quota ledger (also capped
  by `kaggle quota`), writes the run manifest to R2 and pushes a private T4 x2 kernel. Any failure
  after a claim abandons the leases, releases the reservation and marks the run `error`.
  `citypods compute kaggle-quota` prints this week's GPU quota. A `kaggle` backend block is added to
  `site_config.yml`; nothing schedules it yet, and no recipe, artifact or pipeline version changes.
