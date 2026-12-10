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
- **A request too large to submit now files a warning issue.** The chapter locator (held over-cap),
  tagger (a chapter that cannot be split), judge (an item over its packet limit), remedy, and any
  lane whose recipe the Worker refused as `unadmissible` record the UID, estimated tokens and limit;
  `scripts/oversize_issue.py` files one issue each. Locator splitting stays off: it failed its
  2026-11-30 quality evaluation (more false chapter starts).
- **Nemotron 3.5 Super VL routes state `input_token_ratio: 2.1`** in `provider_limits.yml`, so the
  tagger's fallback when the Worker cannot be read no longer sizes them at 1.0.
- **The chapter tagger sends each transcript once.** A chapter's `transcript_text` repeated the text
  of its `transcript_segments` in the same prompt; it is now left out of the request when it adds
  nothing. Evidence checks still read the full chapter.
