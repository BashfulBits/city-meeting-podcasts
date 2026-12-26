# review/79 — LLM dispatch health: telemetry and update log

**Living document.** Read it before working on LLM dispatch efficiency or stuck jobs, and update it
with every change to the flow. Design: [`review/78`](78-adaptive-llm-packing.md).

## 1. Goal

More valid answers per day, and no job stuck without a reason someone can act on. Fix root causes.
A re-run or a cleared marker without a fix is not a result.

## 2. Telemetry: four sources, one question each

| Source | Answers | Where | Limits |
|---|---|---|---|
| Worker health report | What is stuck **now**, and why can it not move? | `GET /v2/stats?health=1`, `scripts/llm_worker_health.py`, issue "LLM dispatch Worker health" (daily 06:17 UTC) | Snapshot only |
| Budget monitor | Which budgets and request shapes waste calls **over a day**? | `/v2/stats?detail=1`, `scripts/llm_budget_monitor.py`, issue #3280 | Reads today's counters; see §2.2 |
| AI Gateway logs | What happened on **one call**? | gateway `citypods-dispatch` | No lane or job id; omits calls the Worker aborts on some providers |
| Packet outcome record | Did **the work** get done, at what size and cost? | `llm_packing/<utc day>/` in the bucket | No report yet; no valid-item counts yet |

Read them in that order: stuck now, then the day's waste, then single calls. Do not add a fifth
report or another rolling issue; extend the source that owns the question.

### 2.1 Join keys

Worker job id (health, gateway, record), route id (all four), lane, named `purpose` in the Worker
(all four after §2.2), recipe hash (record, B2 markers), UTC day.

### 2.2 Coordination changes, not yet built

1. **Budget monitor covers a whole day.** Its cron is 23:11 UTC, but GitHub starts it between
   01:50 and 16:44 the next day, so it reports only the new day's first hours. The Worker already
   keeps 7 days (`ATTEMPT_RETENTION_DAYS`). Add a `utc_day` parameter to `/v2/stats` and have the
   monitor ask for the previous day.
2. **Gateway logs name the job.** Send `cf-aig-metadata` (job id, purpose, attempt; at most five
   entries) next to the other `cf-aig-*` headers in `gateway.js`. Calls that go straight to a
   provider have no gateway log.
3. **Health report lists parked work** once the record exists: items that failed on every route or
   reached the split depth limit.

## 3. Daily session

A Paseo schedule, `citypods-llm-dispatch`, runs at 07:00 America/Chicago, after the health report.

1. Read this log, then the open health and budget issues, live `/v2/stats`, and open PRs.
2. Rank causes by answers lost per day. Separate code, config, provider and owner-action causes.
3. Fix the largest ones at the root, with tests, one PR per cause.
4. Check that earlier fixes worked, with numbers. Reopen any that did not.
5. Add a log entry below, including "nothing to do" days.

Ask the maintainer before changing policy: paid spend, lanes, models, route removal, pauses,
retry limits, or anything that drops or parks work.

## 4. Backlog

Observed 2026-12-26 about 02:43 UTC. Causes not investigated.

| # | Observation |
|---|---|
| 1 | `chapter-locator`: 244 queued, oldest about 51 h; no healthy route for MiniMax or Nemotron 3 Ultra (all three Ultra routes cooling on `route_not_found`) |
| 2 | `chapter-titles`: 148 of 152 queued only on MiniMax, which had no healthy route |
| 3 | `judge:sibling`: oldest queued about 164 h |
| 4 | Gemini Decision: 13 `request_defect` 400s that day |
| 5 | Coordination changes in §2.2 |
| 6 | review/78 Phase 1 (§8), in its stated order |
| 7 | NVIDIA slots look about a third busy in gateway logs while work is queued |

## 5. Log

- **2026-12-25** — Document created. No fixes yet.
- **2026-12-25** — Packet outcome record built (review/78 §8.1, #3513). Rows start once the Worker
  deploys and producers run the new code.
- **2026-12-25** — Every eligible route gets its turn before a job fails (review/78 §8.2). Server
  errors use a turn after three; provider waits never do.
- **2026-12-25** — Lanes split a packet that ran out of routes (review/78 §8.3). Chapter titles and
  the audit remedy do not split yet. Stuck markers from the old rules are released by the
  `llm-release-split-markers` workflow, not yet run.
