### Added

- Moments packet split for oversize `r6-moments` episodes (GH#3223,
  review/68): a chapter-boundary window planner, per-part split recipes,
  a code merge of summary points and decisions, deduplication of pull
  quotes by transcript-match identity, and two merge model calls
  (episode summary write, global quote ranking). The split runs only
  behind the default-off `CITYPODS_MOMENTS_SPLIT` flag and only for
  episodes the unsplit path holds or the Worker refuses; unsplit recipes
  and `MOMENTS_PIPELINE_VERSION` are unchanged (no backfill). An offline
  evaluation harness (`scripts/eval_moments_split.py`, gold sets under
  `evals/moments-split/`) scores coverage, validity, seam loss, and
  dedupe against stored unsplit output. Rollout waits on the review/68
  section 8 eval pass bar over a production gold set, then a monitored
  ship to the refused population.
