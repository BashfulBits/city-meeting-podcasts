- **Kaggle kernel and manual canary (review/73 PR 4).** `workers/kaggle-asr/run.py` is the private
  T4 x2 script kernel: two GPU processes decode with the production batched recipe and send each
  result to the ingest Worker as it finishes, with a local spool and a single-file `spool.tar`
  fallback. `probe.py` plus the manual `kaggle-canary.yml` workflow (`preflight`, `probe`,
  `small-run`) learn Kaggle's image and quota metering before any scheduled run;
  `kaggle-dispatch --max-items N` caps canary runs. Nothing is scheduled; no recipe, artifact or
  pipeline-version change.
