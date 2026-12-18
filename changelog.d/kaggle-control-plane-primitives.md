- **Kaggle control-plane primitives (review/73 PR 3a).** New `citypods.compute.kaggle`: the ingest
  token (same HMAC format and literal test vector as the Worker), run/manifest models, a CAS-backed
  run ledger (`state/kaggle_runs.json`), a `kaggle` CLI wrapper (quota, push, status, output) with
  quota arithmetic, and the kernel-directory writer. `state/kaggle_runs.json` and `kaggle-runs/`
  are routed to R2 and declared ephemeral. Nothing dispatches yet; no recipe, artifact or
  pipeline-version change.
