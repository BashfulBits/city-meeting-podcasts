- **Workflow failures now surface as one deduplicated issue, and designed deferrals stop going
  red.** `workflow-health.yml` (daily) reads the Actions API and reports only runs that executed
  and failed, grouped by (workflow, outcome, failing step); `skipped`, `cancelled` and `neutral`
  runs are counted and named but never filed, and the issue closes itself when the window is
  clean -- but never when coverage was incomplete (a create-filtered search caps at 1,000 results,
  so the window is read one day at a time and a capped day keeps the issue open).
  `startup_failure` is called out separately because it has no jobs and no log. In
  `scripts/provider_catalog_commands.py` a designed deferral -- main moved, retry `/apply`, a
  provider pause, a gate that is not met yet -- now exits 78, and only an unexpected crash exits 1,
  so the three deferred `/apply` runs of 2026-12-05 no longer read as breakage. ASR and Audio treat
  an exit 143 as a runner reclaim -- only when the worker logged no stop marker and no traceback --
  instead of a failed shard: per-item completion is persisted, so the next run resumes, and a
  worker that failed on its own still goes red. `tests/test_workflows.py` now fails the build if any
  workflow uses `pull_request_target`, which GitHub blocks by default in public repositories since
  2026-12-02 -- every merged PR had produced a zero-job `startup_failure`.
