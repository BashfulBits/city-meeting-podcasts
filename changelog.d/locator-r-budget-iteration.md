# Locator R-budget iteration (review/65 section 13).

- Recorded the section 13 plan: deepseek-v4.1-flash, v2 dev / v3-dev test
  with one conditional v3-dev-tune / v3-test-confirm round, doubled largest
  rejection (709,545 -> 1,419,090 estimate) scaled by the 1M-window ratio
  (0.465), failed-job content audit first, arm R before S2/S3.
- Added offline-only `scripts/locator_r_budget.py` (budgets + failure
  summary, no live calls).
- Verified pooled route caps from the compiled catalog: v4.1 max 111,616
  estimate tokens (BeatAPI 128k legs only, no OrcaRouter leg -- the 1M
  assumption does not hold for v4.1); v4 max 980,000 via OrcaRouter
  (unvalidated for locator packets); MiniMax 650,738 confirmed.
- Added default-off R reduction in `citypods/chapter_locator_split.py`
  (structural / boilerplate / stride levels, fixed-max removal fraction)
  with unit tests; budget script sweeps keep levels 1.0/0.75/0.5 plus
  fixed-max targets per meeting to find the recall crossover.
