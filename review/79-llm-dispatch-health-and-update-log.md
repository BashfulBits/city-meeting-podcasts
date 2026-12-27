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
| Budget monitor | Which budgets and request shapes waste calls **over a day**? | `/v2/stats?detail=1&utc_day=…`, `scripts/llm_budget_monitor.py`, issue #3280 | The gateway and Worker counts differ where the Worker aborts a call |
| AI Gateway logs | What happened on **one call**? | gateway `citypods-dispatch` | Job id and purpose only after #3531 deploys (`cf-aig-metadata`); omits calls the Worker aborts on some providers |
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

Maintainer rules (2026-12-26):

- A job must not fail or be re-planned while an eligible route with enough room has not tried it.
- Stay on free routes.
- When a route is down, add another eligible route or model; do not replace the failing one.
- Keep Nemotron 3 Ultra and MiniMax routes while the provider's model list still shows them as
  free. Their outages are low-priority over the holidays.

## 4. Backlog

First seen 2026-12-26. Numbers are from that day.

| # | Observation | State on 2026-12-26 |
|---|---|---|
| 1 | `chapter-locator`: 429 queued, oldest about 62 h, only on MiniMax M3.1 Flash and Nemotron 3 Ultra | #3529 deployed but did not help: Ultra's routes are blocked as not found, which it did not count as down. 549 queued, oldest 66 h. #3554 merged: 304 of 546 queued list a DeepSeek backup shortly after deploy, up from 206. Check the queue falls |
| 2 | `chapter-titles`: 154 queued only on MiniMax, which has one route (NVIDIA, hanging) | DeepSeek V4.1 Flash added as a fourth model (#3603). Transcript title jobs named only MiniMax (#3585) |
| 3 | `judge:sibling`: oldest queued about 174 h (66 jobs pinned to Qwen on Groq) | Groq's daily token quota, about 21 calls a day. The producer is submitting no new Qwen packets and the queue fell 66 to 59; leave it to drain. Check 2027-01-02 |
| 4 | Gemini Decision 400s (92 that day) | Content blocks on about 25 questions. #3528 and #3533 merged: #3533 sends a refused question to the next anchor |
| 5 | Coordination changes in §2.2 | 1 and 2: #3531 (deployed) plus #3552 (`utc_day`, verified live). 3: not built |
| 6 | review/78 Phase 1 (§8) | Merged (#3514, #3516, #3520). §8.4 check due 2027-01-02 |
| 7 | NVIDIA slots look about a third busy in gateway logs while work is queued | Partly explained: aborted hung calls hold slots and are not logged |
| 8 | `judge:sibling`: 57 of 364 replies failed validation | Repeated answer ids, #3530 merged. Re-measure |
| 9 | Gemini moment calls hit 250k input tokens a minute; refusals for 3.5 and 3.7 Flash name the 3.6 and 3.8 quotas | Not investigated: the four may share two quotas |
| 10 | Invalid replies: locator 16 of 219 (mostly OrcaRouter DeepSeek), moments 4 of 45 | Not investigated |
| 11 | Nemotron answered no quote-choice (`choose`) question in judge packets; chat replies covered about 55 to 70% of items | Cause found: NVIDIA guided decoding does not produce the fourth branch of the answer union. #3553 merged. Re-measure `choose` answers |
| 12 | About 99 `validate` items in the sample came back without an id | Not investigated; re-measure after row 11 |
| 13 | Queued judge jobs the producer no longer tracks (superseded) still wait for quota | Not investigated: whether the producer should cancel them |
| 14 | `judge:anchor`: thousands of items marked for the second anchor (Decider) each run | `LATER_ANCHOR_SHARE` gives it a quarter of a run's anchor slots, about 19 packets. 262 calls on 12-25, with OpenRouter's shared 1,000 a day about half used. Proposed: 36 packets a run, anchor waiting limit 160 |
| 15 | Qwen's queue rose from 56 to 93 on 12-26 | The judge evaluation cohort (`judge-eval-cohort.yml`, run twice a day by a Paseo schedule for #3246) sends Qwen questions outside the producer's 40-packet limit. After #3553 changed the request revision, its 21:30 UTC run sent about 43 unanswered questions as new jobs; the old ones are still queued. Row 3's "not growing" covered the producer only. Maintainer, 2026-12-26: cancel nothing, let every Qwen job drain |
| 16 | Since #3553 Nemotron answers `grade` and `choose` with `verdict`: right field 17 of 237 and 1 of 720. Rows 11 and 12's re-measure | review/78 §9.2 designed, not built |

## 5. Log

- **2026-12-25** — Document created. No fixes yet.
- **2026-12-25** — Packet outcome record built (review/78 §8.1, #3513). Rows start once the Worker
  deploys and producers run the new code.
- **2026-12-25** — Every eligible route gets its turn before a job fails (review/78 §8.2). Server
  errors use a turn after three; provider waits never do.
- **2026-12-25** — Lanes split a packet that ran out of routes (review/78 §8.3). Chapter titles and
  the audit remedy do not split yet. Stuck markers from the old rules are released by the
  `llm-release-split-markers` workflow, not yet run.
- **2026-12-26** — First daily session. Since the Phase 1 deploy at 06:03 UTC, outcome rows (1,269
  from 05:58 to 13:40 UTC) show no job failing with an untried route; the three `split_required`
  chapter titles had only MiniMax. Release run 51917656433 cleared 684 of 24,505 markers. Found:
  - 658 queued, 583 of them able to run only on NVIDIA's MiniMax M3.1 Flash (no reply headers in
    280 s) or Nemotron 3 Ultra (404 function not found, so OpenRouter and Kilo fail too). Gateway
    success for MiniMax fell to one or two a day from 12-13 and stopped after 12-18. #3529.
  - 309 of 1,443 Gemini anchor packets refused as prohibited content since 12-24; about 25
    questions explain nearly all, re-packed with new neighbours each time. #3528.
  - 10 of 87 sampled sibling replies repeated answer ids and were rejected whole. #3530.
  - Telemetry: #3531 (whole-day budget monitor, job names in gateway logs).
  - None of these is deployed yet; the next session re-measures queue, failures and invalid rate.
- **2026-12-26 (later)** — #3528 to #3531 merged and deployed (15:32 UTC). Re-measured:
  - Locator: newer jobs complete (336 to 374 in about two hours), the old backlog does not move
    (549 queued, about 460 still listing only MiniMax and Ultra). Row 1.
  - `utc_day` was dropped on the guarded stats path added by #3531. Found before the first
    01:11 UTC monitor run.
  - Quote-choice questions, on one captured 25-item packet sent to NVIDIA directly: current schema
    0 of 10 `choose` items answered; flat schema 10 of 10, and 15 of 15 `validate` items.
  - Title eval, dev split, 22 calls, mean score and full marks: DeepSeek V4.1 Flash 4.831 and
    0.885, GLM 4.750 and 0.811, Beam 4.716 and 0.791, MiniMax 4.655 and 0.764, Nemotron 4.622
    and 0.743 (review/62 §14.33). Gemma 4 31B and GLM 4.7 Flash failed on the route.
  - Route removal already requires a model to be gone from the provider's list; only the catalog
    issue's wording promised otherwise (`fix/catalog-listed-route-message`).
- **2026-12-26 (evening)** — #3533, #3552, #3553, #3554 merged and deployed. `utc_day` returns the
  asked day. Opened #3584 (catalog wording), #3585 (transcript title fallback), #3603 (DeepSeek
  title model).
- **2026-12-26 (22:10 UTC)** — Queues after the merges: locator 546 to 528, titles 298 to 223
  (MiniMax 157 to 62), sibling 91 to 155. The sibling rise is row 15. A change to a judge request's
  revision re-sends every unanswered packet: check for queued copies when making one.
- **2026-12-26** — Re-measured judge replies from gateway bodies (review/78 §9.1): rejected replies
  are rare now; the loss is answers with the wrong value field, a regression for `grade`. Phase 2
  designed (review/78 §9).
