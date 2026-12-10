### Added

- `decision-batch.yml` action `karpo-inspect` (#2995): calls the read-only
  `/v2/decision-batches:inspect` for both Karpo models with the environment's bridge token and
  prints the results, so a stuck queue can be diagnosed without handling the token locally.

### Fixed

- `errored_submit:<model>:<reason>` now labels the dispatch client's own errors (for example an
  idempotency conflict), not only Worker rejections, with job ids removed (#2995).
