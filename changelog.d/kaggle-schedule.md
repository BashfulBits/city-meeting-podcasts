- **Kaggle scheduling and report (review/73 PR 5).** `kaggle-asr.yml` harvests every hour and
  dispatches a run every six hours (one concurrency group with the canary, harvest always before
  dispatch). Scheduled runs do nothing until the repository variable `KAGGLE_ENABLED` is `true`,
  which is set only after the manual canary passes. `scripts/compute/report_kaggle.py` prints the
  weekly quota ledger and recent runs into each run's summary. No recipe, artifact or
  pipeline-version change.
