- **Weekly compute-budget cycle (review/73 PR 1).** `compute_backends.<name>.budget` accepts
  `cycle: weekly` with `rollover_weekday` (default Saturday, 00:00 UTC) and `weekly_units`, backed
  by `citypods.compute.budget.weekly_cycle_key`. Groundwork for the Kaggle T4 x2 backend; no
  backend uses it yet. Monthly and `campaign` budgets are unchanged, so there is no pipeline-version
  bump and no backfill.
