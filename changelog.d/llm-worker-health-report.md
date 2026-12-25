- **LLM dispatch Worker health report.** `GET /v2/stats?health=1` now returns a read-only
  categorized health view: every catalog route is classified as healthy, backoff, exhausted,
  half-open, paused, stood down or misconfigured, alongside queued-lane ages, the last empty-claim
  diagnostics, decision-batch queues, expired bundles/leases and today's bounded failure counters.
  The view reuses the existing bounded stats snapshot, route inventory and failure cells (plus
  per-lane oldest pending age and required models from the same partial-index scan) instead of
  scanning retained job history. Each queued lane names the models its jobs can use, whether a
  healthy route serves each model, and counts of jobs with unknown or unroutable models. Each
  prioritized finding includes evidence and concrete actions, safety notes, preconditions and
  verification steps; duplicate actions shared between overlapping findings are collapsed into one
  place. The route-unblock action targets `POST /v2/routes:unblock`, which clears a stale cooldown
  while keeping the health-ladder entry for one probe. `scripts/llm_worker_health.py` renders the
  report, and the daily `llm-worker-health-report.yml` workflow keeps one rolling issue and an
  artifact for a remediation agent; neither changes Worker or provider state.
