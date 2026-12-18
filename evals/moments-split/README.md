# Moments split evaluation (review/68 section 8)

This directory holds the offline gold set and run records for the
`r6-moments` packet split. The split is default-off
(`CITYPODS_MOMENTS_SPLIT`). Nothing here enables it.

## What exists now

- `sets.json` — the three frozen episode sets (dev / validation / test)
  with content hashes. Built by `scripts/build_moments_golden.py` from
  production B2 state (read-only): 20 largest refused `r6-moments` episodes
  plus 12 stored-moments small episodes, split by whole episode (50/25/25);
  set hash `82ea711c6b26a1eed3223574`. Episode inputs under `golden/` are
  generated locally and gitignored; live runs under `runs/` are local
  records and are gitignored too.
- The offline harness: `python scripts/eval_moments_split.py --demo`
  runs the mechanical scorer (section 8.2 a/b/c/e) with no live calls.
  The demo episode proves the window plan, code merge, dedupe, and scorer
  plumbing. It does not measure model quality.

## What the offline numbers mean

The fake model in the harness answers each part from the stored unsplit
payload, so it cannot lose a quote at a seam. Seam loss, coverage, and
validity on the demo measure the code merge only. Real quality needs the
live arms (section 8.5): parts answered by a model call, the two merge
calls, and a fixed judge for ranking (d) and summary (f). Those need a
maintainer-approved live-call budget per round.

## Round log

One line per round (section 8.3): config (overlap, part budget `B`,
prompt versions, models), set hashes, mechanical scores, judge scores,
call counts and estimated tokens, keep/revert decision. Max 3 tuning
rounds. No log line, no round.

| Round | Config | Sets (hash) | Mechanical | Judge | Calls/tokens | Decision |
| --- | --- | --- | --- | --- | --- | --- |
| — | — | — | — | — | — | No live round run yet. |
