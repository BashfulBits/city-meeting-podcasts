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
- Redirect 2026-12-11: iterate on the three production lane models
  (v4 pooled max 980,000 via OrcaRouter, MiniMax 650,738 via NVIDIA,
  Kimi K3.1 Pro 967,842 via NVIDIA); v4.1 stays out (111,616 BeatAPI
  only, retired/reusable). Production fixed-max sweep on holdout-v1
  needs zero removal, so the 1.0/0.75/0.5 sweep carries the crossover.
- Smoke test 2026-12-11 (live, 1-token Ping): Orca v4 200 usable
  (healthy), BeatAPI v4 404 model-not-available-to-key (leg dead,
  Orca still serves the pool), MiniMax 200 with choices (healthy),
  Kimi K3.1 Pro ReadTimeout at 30 s and 120 s (recheck needed).
  R dev proceeds on v4 (Orca) + MiniMax; Kimi joins after a good ping.
- Follow-up: BeatAPI minimax leg also 404s (and keys as
  `minimax/...`, not the lane's `minimaxai/...`, so the lane never
  matches it). NVIDIA lists exactly one Kimi (`kimi-k3.1-pro`).
- Eval set 2026-12-11: v4 (Orca), MiniMax + Nemotron Ultra (1M class,
  pooled est 533,979 x3 legs, NVIDIA leg Pinged 200 usable) stay in;
  Nemotron 3.5 Super VL is OUT (262k window, pooled est ~115k, below
  the 191,294 cohort max). Kimi stays deprioritized. `run_model_arm.py`
  takes `--keep-fraction` for R arms; v4 R-1.0 pilot interrupted, no
  results yet.
- Pilot 2026-12-11 (1 meeting, R-1.0, baseline): v4 (Orca), MiniMax
  and Ultra (NVIDIA) all valid first-attempt with 14/14 anchors
  (204 s / 66 s / 126 s). UID has no gold targets, so this proves
  R-path health, not recall; the scored 1.0/0.75/0.5 sweep is next.
- Sweep 2026-12-11 (12 meetings, FULL/1.0/0.75/0.5, baseline): MiniMax
  `FULL` 80.5% timing / 84.8% item (11/12 valid) -> `R-0.5` 69.6% /
  75.5%; Ultra `FULL` 85.3% / 89.8% (12/12 valid) -> `R-1.0` 71.6% /
  73.1%, `R-0.75` 78.4% / 83.3%, `R-0.5` 67.6% / 67.0%; v4 `FULL`
  rejected 12/12 by OrcaRouter's ~80k free-tier cap (`max_ok=77,520`,
  `min_cap_fail=81,301`), `R-0.75` 70.9% / 77.5% (8/12 valid). Diagnosed
  `R-1.0` recall drop: `R_FILLER_MIN_CHARS=20` + `adjourn` regex in
  `is_low_signal_unit` stripped ~92% of units on short-unit meetings.
- Fix 2026-12-11: length rule removed (all 1,703 drops on 149e were
  length; 7 of 17 gold boundaries sat on dropped short transitions) and
  minutes-approval removed from the boilerplate regex (2 gold hits in
  116 groups). Re-test: MiniMax `R-1.0` 79.3% / 83.3% (12/12, -1.2 /
  -1.5 vs FULL), Ultra `R-1.0` 84.5% / 87.0% (12/12, -0.8 / -2.8 vs
  FULL); 149e recovered on both (MiniMax invalid->11 anchors, Ultra
  1->13 anchors). v4 retry of 27 rate-limited runs in progress.
- Fix 2026-12-12: narrowed the boilerplate regex to pledge + roll
  call only (recess/adjourn kept: bb56 gold sits on an adjourn unit),
  made `R-1.0` structural-only (`drop_low_signal` defaults to
  `keep_fraction < 1.0`), and made stride token-proportioned. Offline
  check on the 12-meeting cohort: `R-1.0` keeps 100% units/tokens on
  all 12; `0.75`/`0.5` hit 0.75/0.50 token share exactly. New MiniMax
  + Ultra `R`  sweep launched under the fixed code; v4 skipped (Orca
 free-tier cap + rate limits need a separate retry).
- Fixed-R sweep result 2026-12-12 (72 calls, MiniMax + Ultra):
  `R-1.0` ties/beats `FULL` (MiniMax 96/116 timing, 94/108 item,
  12/12 valid; Ultra 99/116, 97/108, ties `FULL` exactly);
  stride only costs (MiniMax -8.7 item pts at 0.75, -20.3 at 0.5;
  Ultra 0.75 collapses with 2 invalid, 0.5 at 64/116). Lenient
  agenda cover: MiniMax `R-1.0` 102/108, Ultra `R-1.0` 104/108.
  Reduction never helps recall; `R-1.0` is the compact format.
