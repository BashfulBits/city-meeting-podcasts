- **Skip historical `run_events` restores on scoped enrich runs.** Added `exclude_prefixes` to
  `pull_state` (mirroring `push_state`) and passed `exclude_prefixes=("run_events/",)` from scoped
  `enrich` runs. Enrich lanes only append a new unique event file via `only_paths` and never read
  past events, which make up ~98% of the state snapshot's file count (~10,000 objects, ~4.5 minutes
  of restore per model-lane run). No pipeline-version bump or backfill.
