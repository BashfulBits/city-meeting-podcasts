- **H15 review ledger split-brain.** The transcript-quality rollup evidence lives in an R2 CAS
  ledger and a B2 mirror, but each read used one exclusively: a sample written by an evaluation run
  with B2 credentials but no R2 credentials was invisible to ingest, so every checked review box
  failed with "sample evidence not found" and the workflow only logged a warning. Reads now union
  both stores and mirror pushes merge instead of overwriting the runner's pulled view (which had
  shrunk the durable mirror to two samples). New `transcript-quality merge-ledger` recovers stranded
  evidence into the CAS ledger, `package-review` refuses to publish a batch from a non-CAS store
  (`--allow-local-ledger` for dev), the sampler skips sample ids from the ledger rather than the
  mirror, and the review resolver can target explicit `review_issues` (closed or previously failed)
  while commenting a hard ingest failure on the issue instead of hiding it in a warning.
