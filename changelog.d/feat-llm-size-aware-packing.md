### Changed

- **LLM producers size packets from the Worker's live limits.** The chapter tagger now reads
  `GET /v2/calibration?model=` and mixes batch sizes in proportion to each size tier's daily calls,
  instead of sizing from static catalog ratios (Nemotron's counted as 1.0 against a measured ~2.1).
  A chapter over the largest limit is split before it is submitted.
- **The chapter-locator split follows the Worker too.** Parts are capped at the overflow model's
  live limit, and a packet the Worker failed `unadmissible` is re-planned as smaller parts (only
  with `CITYPODS_LOCATOR_SPLIT` on, which it is not by default).
- **LLM Dispatch v2 prefers the smallest route class a job fits.** Within the same free and tier
  class, routes about 1.5x apart in input limit are ranked smallest first, then by remaining
  capacity, so large-context calls are kept for large jobs.
