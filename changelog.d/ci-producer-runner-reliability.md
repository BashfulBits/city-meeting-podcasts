- **Bounded producer pacing so a quota wait no longer parks a runner.** `_run_policy_job_paced` now
  leaves the handle deferred for the sweep after `_PACING_WAIT_BUDGET_SECONDS` (600s) instead of
  sleeping until the lane's multi-hour window ends. The budget is cumulative per lane purpose for
  the whole run -- not per dispatch, which would let several paced calls add up to the same hang,
  and not per backend, which serves several lanes in a combined enrich run. It is scoped to the
  batch producer lanes (`PRODUCER_PURPOSES`); live/interactive lanes stay unbounded, and
  `validate_lane_classification` refuses a newly registered lane that is in neither set, so a new
  lane cannot silently revert to unbounded pacing. On 2026-11-24..28, 21 of 26 workflow failures
  were "The hosted runner lost communication with the server" in the five producer lanes, every one
  at 52-54 minutes against a 14-17 minute normal pass.
- **Per-run pacing summary for verification.** Each LLM-capable build ends with one log line,
  `[llm] pacing summary: <lane> waited=<n>s deferred=<n> ...`, from a run-wide registry keyed by
  lane purpose (a combined enrich run builds a separate backend per lane, so backend-local counters
  would miss the lanes that paced). A healthy run shows its waits and zero deferrals, or a deferral
  at the budget that finishes in minutes instead of the 52-54 minute silence.
- **Hardened dispatch-pause control.** A `ReadTimeout` while re-arming a pause is now reported as a
  contended result (`PauseOutcome.renew_failed`) instead of raising `DispatchPauseError` and failing
  the run; the pause still expires Worker-side, so a lapsed pause is a caveat, not an outage.
- **Beam worker deploy retries its remote build.** Two deploys failed on an Ubuntu mirror hiccup
  inside Beam's build container (`Unable to locate package curl`), not on our code; the deploy now
  retries three times with backoff.
- **Search index workflow pinned to `ubuntu-24.04`.** It was the last long-running job on
  `ubuntu-latest`, which is migrating to 26.04; successful builds take 21-140 minutes, the widest
  window in the repo for a mid-build runner reclaim.
