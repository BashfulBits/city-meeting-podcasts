- **Kaggle ingest Worker (review/73 PR 2).** New `workers/kaggle-ingest` Cloudflare Worker with its
  deploy workflow and CI test step. A Kaggle kernel will PUT each finished transcript to it; the
  Worker checks a run-scoped HMAC token and the run manifest, derives the R2 staging key itself,
  verifies SHA-256 while storing, and never overwrites an existing object. Nothing calls it yet and
  no artifact, recipe or pipeline version changes. Setup needs the `INGEST_SECRET` Worker secret
  and the `R2_BUCKET` Actions secret (see the Worker README).
