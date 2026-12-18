# Kaggle ingest Worker

Receives transcripts from the Kaggle T4 x2 kernel (review/73) and stages them in R2. It is a
narrow write-once drop box, not a storage API.

- `PUT /v1/runs/{run_id}/{uid}/{words|vtt|receipt}` with
  `Authorization: Bearer v1.<expires>.<hmac>`, `X-Content-SHA256` and `Content-Length`.
- The token is HMAC-SHA256 over `v1\n<run_id>\n<expires>` with `INGEST_SECRET`; it is scoped to one
  run and expires with it. The Worker checks the uid against
  `kaggle-runs/<run_id>/manifest.json` (written by the dispatcher) and derives the staging key
  itself, so a caller can never name a key.
- R2 verifies the SHA-256 while storing. An existing object is never replaced: identical bytes
  return `200 {"duplicate": true}` (a safe retry), different bytes return `409`.
- Size caps: words 64 MiB, vtt 16 MiB, receipt 64 KiB. `uid` `_run` accepts only a summary receipt.
- `GET /v1/health` needs no auth.

The harvester (`citypods compute kaggle-harvest`) validates staged objects and promotes them to
their final content-addressed keys; staging objects expire by R2 lifecycle rule after 7 days.

## Setup (once)

```bash
cd workers/kaggle-ingest
npm test
npx wrangler@4 secret put INGEST_SECRET     # same value as the KAGGLE_INGEST_SECRET Actions secret
```

The deploy workflow substitutes `__R2_BUCKET__` in `wrangler.jsonc` from the `R2_BUCKET` Actions
secret, so the bucket name never lands in the repository. Add a lifecycle rule expiring the
`kaggle-runs/` prefix after 7 days.
