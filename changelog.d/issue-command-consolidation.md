- **Consolidated issue-command workflows.** `stale-commands.yml`, `r12-commands.yml`,
  `remedy-commands.yml`, `provider-catalog-commands.yml` and `review-issue-resolve.yml` are
  replaced by one `commands.yml` ("Issue commands"). GitHub starts one run per matching workflow
  for every event, so a single comment used to create five runs, four of them `skipped`; the seven
  days to 2026-12-08 measured 615 `issue_comment` runs with 610 skipped, and two of those
  workflows executed no job at all. One comment is now one run, and each slash-command job still
  runs only for its own prefix. The review jobs are separate from that dispatch: a comment on an
  `agent:weekly-review` issue starts `review-debounce` without matching any prefix, and
  `review-resolve` follows it. Every job keeps its own `if:` gate, job-level `permissions:`
  block and serialisation,
  so the merged file grants no authority the separate files did not have. Per-issue ordering moved
  from the workflow level to the jobs (`stale-command-<n>`, `remedy-command-<n>`); the provider
  catalog writer lock stays at the workflow level. The `/apply` discovery-retry receipt is now
  authenticated against the `catalog-apply` job of an `issue_comment` run, and the reader also
  scans `provider-catalog-commands.yml` so a receipt uploaded before the cutover keeps its
  promised retest (`citypods/provider_catalog/evidence.py`). Deleting the retired files does
  not delete their run
  history; `CONTRIBUTING.md` documents the `gh run delete` prune.
