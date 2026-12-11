### Removed

- **Dead GLiDE and evaluation code removed.** The GLiDE pilot and review/60 evaluation code
  whose cloud jobs and weights no longer exist: the GLiDE streaming and hashed-download loaders,
  the slice deriver, the kernel warm-up job, the probe and evaluation workers, images and CLIs,
  and the `rehearsal`, `prepare`, `launch`, `collect` and `settle-failed` actions of
  `decision-batch.yml` (#2995).

### Changed

- **Shared manifest helpers renamed.** The manifest helpers the Karpo loader shares moved from
  `judging/glide_stream.py` to `judging/weight_manifest.py`; the decision-batch runbook now
  describes only the Karpo route.
- **Tests name only live models.** Repository tests refer only to the live Karpo 9B/12B FP8
  models: planner tests use a synthetic profile fixture, and tests for other checkpoints are
  gone. The evaluation plumbing (profiles, pins, loaders) is unchanged (#2995).
