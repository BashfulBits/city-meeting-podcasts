### Added
- Chapter locator split: offline evaluation harness (`scripts/eval_locator_split.py`) with arms
  U/S2/S3/S2-600 request builders, per-part validation and merge, and the review/65 section 8
  scorer and pass bar (recall, seam recall, false anchors, paired bootstrap). Tested on synthetic
  data only; no provider call is made and the live MiniMax evaluation is not run (Refs #2651).
- Turnkey live runner for the split evaluation
  (`evals/chapter-locator/manual-review-v2/run_split_arms.py`): dry run by default, 72 base calls
  with a hard 84-call cap, route pause, resume from saved parts, stop on repeated provider errors,
  committed raw results and scored report. Not run by agents (Refs #2651).
