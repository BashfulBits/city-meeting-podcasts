### Removed

- The GLiDE pilot and review/60 evaluation code whose cloud jobs and weights no longer exist: the
  GLiDE streaming and hashed-download loaders, the slice deriver, the kernel warm-up job, the
  probe and evaluation workers, images and CLIs, and the `rehearsal`, `prepare`, `launch`,
  `collect` and `settle-failed` actions of `decision-batch.yml` (#2995).

### Changed

- The manifest helpers the Karpo loader shares moved from `judging/glide_stream.py` to
  `judging/weight_manifest.py`; the decision-batch runbook now describes only the Karpo route.
