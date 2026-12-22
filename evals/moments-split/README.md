# Moments split evaluation (review/68 section 8)

This directory holds the gold sets, evaluation scripts, validation results, and run records for the
`r6-moments` packet split. `.github/workflows/moments.yml` sets `CITYPODS_MOMENTS_SPLIT=1` for the
moments lane on 2026-12-21; the split path runs only for packets that fit no usable primary route
(oversize packets). `CITYPODS_MOMENTS_FIT_SMALLEST` stays off.

## What exists now

- `sets.json` — the three frozen episode sets (dev / validation / test) with content hashes. Built
  by `evals/moments-split/build_moments_golden.py` from production B2 state (read-only): 20 largest
  refused `r6-moments` episodes plus 12 stored-moments small episodes, split by whole episode
  (50/25/25); set hash `82ea711c6b26a1eed3223574`. Episode inputs under `golden/` are generated
  locally and gitignored; live runs under `runs/` are local records and are gitignored too.
- CLI scripts (all in this directory):
  - `build_moments_golden.py` — rebuilds the gold set inputs from production B2 state.
  - `eval_moments_split.py` — offline split-vs-unsplit mechanical scorer (`--demo` or `--input`).
  - `validate_moments_split.py` — deterministic offline validation run; writes
    `results-validation.json`.
  - `run_moments_split_live.py` — live dev arms with a hard call cap; writes `scores.json` and
    `calls.jsonl` to a local run directory.
  - `serve_moments_scorer.py` — local ratings page for maintainer 1-5 quote scores.
- `results-demo.json` — output of `eval_moments_split.py --demo` (one synthetic episode).
- `results-validation.json` — output of `validate_moments_split.py` (six deterministic scenarios,
  set hash `d9693481284e941a215b27c9`).
- Library helpers stay in `citypods/moments_split_eval.py` and `citypods/moments_split_scorer.py`
  because tests and scripts import them.

## What the offline numbers mean

The fake model in the harness answers each part from the stored unsplit payload, so it cannot lose
a quote at a seam. Seam loss, coverage, and validity on the demo measure the code merge only. Real
quality needs the live arms (section 8.5): parts answered by a model call, the two merge calls, and
a fixed judge for ranking (d) and summary (f). Those need a maintainer-approved live-call budget per
round. The validation run adds a non-vacuous near-cut quote/decision case and negative controls for
missing chapters, near-cut losses, and invented quotes.

## Round log

One line per round (section 8.3): config (overlap, part budget `B`, prompt versions, models), set
hashes, mechanical scores, judge scores, call counts and estimated tokens, keep/revert decision. Max
3 tuning rounds. No log line, no round.

| Round | Config | Sets (hash) | Mechanical | Judge | Calls/tokens | Decision |
| --- | --- | --- | --- | --- | --- | --- |
| 1 (dev partial, GLM 5.3 Flash) | overlap/`B` and prompt versions not recorded in repo; merge cap 2,000 in the rerun (older than the 3,000 cap); follow-up set `reasoning: low` on merge calls only | dev slice of `sets.json`; whole-set hash `82ea711c6b26a1eed3223574` (dev subset hash not recorded) | Scores not stored in repo; `review/11` records pass bar not met | Not run (judge d/f) | 27 merge calls at default reasoning (15 ok) and 11 at `reasoning: low` (7 ok); large extraction parts used 30k-35k completion tokens | Not passed; enable for oversize only and monitor tracker #3223; roll back by removing the env var (review/68 §8.6) |

Round 1 source: `review/70` §6 and the 2026-12-17 GLM split-run follow-up. Final mechanical and
judge scores are not in this repo copy; `review/11` carries the pass-bar status.

## Offline validation run (2026-12-21)

Command: `python evals/moments-split/validate_moments_split.py`. Config: budget 3,000, overhead 300,
overlap 60 s, seam threshold 2%; set hash `d9693481284e941a215b27c9`; 0 live calls. Results: 6/6
checks as expected — 3 positive scenarios pass (`base-three-chapter-split`,
`near-cut-quote-and-decision`, `dedupe-cross-part-quote`) and 3 negative controls are caught
(`missing-chapter-control`, `near-cut-loss-control`, `invented-quote-control`). This checks the
planner, merge, dedupe, and mechanical gates with a fake per-chapter model; it does not measure live
model quality or judge checks (d/f).
