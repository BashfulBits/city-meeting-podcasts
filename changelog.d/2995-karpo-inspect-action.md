### Added

- `decision-batch.yml` action `karpo-inspect` (#2995): calls the read-only
  `/v2/decision-batches:inspect` for both Karpo models with the environment's bridge token and
  prints the results, so a stuck queue can be diagnosed without handling the token locally.
