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
| AI Gateway logs | What happened on **one call**? | gateway `citypods-dispatch`; REST `…/ai-gateway/gateways/citypods-dispatch/logs` (and `/{id}/request`, `/response`) with `CLOUDFLARE_API_TOKEN` from `citypods-env` (works since at least 2026-12-31) | Omits calls the Worker aborts on some providers. A 200 row names the model the reply claims, an error row the model asked for |
| Packet outcome record | Did **the work** get done, at what size and cost? | `llm_packing/<utc day>/` in the bucket | `scripts/llm_packing_report.py`; tags are not checked per chapter |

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
Its workspace title is `MM-DD LLM dispatch`. The log entry goes in a `docs/` pull request that the
session merges itself once CI is green.

1. Read this log, then the open health and budget issues, live `/v2/stats`, and open PRs.
2. Run `/usr/local/bin/citypods-env python3 scripts/llm_packing_report.py` (review/78 §10.4). Work
   its two lists separately: route health (operational; ask before quota, pause or route changes)
   and our own prompt, processing and flow. Read gateway logs before acting on "cannot tell".
   Then rank causes by answers lost per day, separating code, config, provider and owner-action.
3. Fix the largest ones at the root, with tests, one PR per cause.
4. Check that earlier fixes worked, with numbers. Reopen any that did not.
   For judge lanes, take the answered share from the outcome record (`answered_items` over `items`,
   by lane and route; review/78 §9.4). A fall of more than 10 points is a finding.
5. Run the NVIDIA check in §3.1 while row 40 is open.
6. Add a log entry below, including "nothing to do" days.

Ask the maintainer before changing policy: paid spend, lanes, models, route removal, pauses,
retry limits, or anything that drops or parks work.

Maintainer rules (2026-12-26):

- A job must not fail or be re-planned while an eligible route with enough room has not tried it.
- Stay on free routes.
- When a route is down, add another eligible route or model; do not replace the failing one.
- Keep Nemotron 3 Ultra and MiniMax routes while the provider's model list still shows them as
  free. Their outages are low-priority over the holidays.

### 3.1 NVIDIA GLM and MiniMax check (row 40)

Daily, until each model returns 200 to a small request (maintainer, 2026-12-31). Do not remove or
pause the routes. Send a small request through AI Gateway, with Nemotron as the control:

```sh
/usr/local/bin/citypods-env bash -c '
for MODEL in nvidia/nemotron-3.5-super-vl-120b-a12b z-ai/glm-5.3-flash minimaxai/minimax-m3.1-flash; do
curl -sS -m 320 -o /dev/null -w "$MODEL %{http_code} %{time_total}s\n" \
  "https://gateway.ai.cloudflare.com/v1/$CLOUDFLARE_ACCOUNT_ID/citypods-dispatch/custom-nvidia/chat/completions" \
  -H "authorization: Bearer $NVIDIA_API_KEY" -H "cf-aig-authorization: Bearer $AI_GATEWAY_AUTH_TOKEN" \
  -H "cf-aig-max-attempts: 1" -H "content-type: application/json" \
  -H "cf-aig-metadata: {\"purpose\":\"schema-test\"}" \
  -d "{\"model\":\"$MODEL\",\"max_tokens\":64,\"messages\":[{\"role\":\"user\",\"content\":\"Reply with OK\"}]}"
done'
```

While a model does not return 200, diagnose it and record what was tried, not only the status code:

- Is it still listed (`GET https://integrate.api.nvidia.com/v1/models`)? Both were on 2026-12-31.
- Does a direct call to `integrate.api.nvidia.com`, without the gateway, behave the same?
- Do the status, body or headers change with `stream: true`, `reasoning_effort: "low"`, no
  `response_format`, or a smaller `max_tokens`? Change one at a time.
- Does NVIDIA's model page or status page say the endpoint is down, moved or renamed?
- What did the Worker's own calls get (gateway logs, route health)?

Once a model returns 200 to a small request, test whether larger requests need streaming:

1. Send long requests without streaming and find whether they end at a fixed time (about 302 s on
   2026-12-31) while the model is otherwise answering.
2. If they do, run the review/75 §3 proof: a streamed `json_schema` reply through AI Gateway that runs
   past that time, read by both stream parsers. Only then set `stream_response` on the route, in its
   own pull request.
3. Record the result and close row 40 for that model.

## 4. Backlog

First seen 2026-12-26 unless a row says otherwise. Numbers are from that day; dated notes are later
measurements.

| # | Observation | State on 2026-12-26 |
|---|---|---|
| 1 | `chapter-locator`: 429 queued, oldest about 62 h, only on MiniMax M3.1 Flash and Nemotron 3 Ultra | #3529 deployed but did not help: Ultra's routes are blocked as not found, which it did not count as down. 549 queued, oldest 66 h. #3554 merged: 304 of 546 queued list a DeepSeek backup shortly after deploy, up from 206. Check the queue falls **2026-12-27:** 554 queued, not falling. 434 of 639 pending records left DeepSeek out above 76,000 tokens (#3685). About 340 are above 92,000 tokens, where only Beam (200 requests a day) can serve them: see row 17. **12-29:** 421 queued, down from 551; all wait on DeepSeek routes (Nemotron Ultra still 404). Throughput work: rows 27 and 28. |
| 2 | `chapter-titles`: 154 queued only on MiniMax, which has one route (NVIDIA, hanging) | DeepSeek V4.1 Flash added as a fourth model (#3603). Transcript title jobs named only MiniMax (#3585) **2026-12-27:** fixed. 298 to 38 queued. |
| 3 | `judge:sibling`: oldest queued about 174 h (66 jobs pinned to Qwen on Groq) | Groq's daily token quota, about 21 calls a day. The producer is submitting no new Qwen packets and the queue fell 66 to 59; leave it to drain. Check 2027-01-02 **2026-12-27:** 66 to 64 Qwen jobs queued. **12-29:** 80 `judge:sibling` queued, all Qwen, oldest 109 h; refused only on Groq's daily tokens. **12-31:** 42 Qwen queued (80 on 12-29), oldest 128 h; refused only on daily tokens. **2027-01-01:** jumped to 300 Qwen queued (oldest 2026-12-29T07:02Z) after `judge-eval-cohort.yml` ran three times on 12-31 (row 15). **2027-01-02 (13:00Z):** 269 Qwen queued (down from 300 on 01-01, 290 in 01-01 health report; oldest 42.8 h), draining steadily. |
| 4 | Gemini Decision 400s (92 that day) | Content blocks on about 25 questions. #3528 and #3533 merged: #3533 sends a refused question to the next anchor **2026-12-27:** fixed. Request defects 128 on 12-26, none by 13:00 on 12-27. 57 content blocks, each down to single questions. |
| 5 | Coordination changes in §2.2 | 1 and 2: #3531 (deployed) plus #3552 (`utc_day`, verified live). 3: not built |
| 6 | review/78 Phase 1 (§8) | Merged (#3514, #3516, #3520). **2027-01-02 §8.4 check passed:** Worker tests cover §4.1; no terminal job failed with an untried eligible route (`chapter-titles` and audit remedy remain listed as not yet splitting in review/78 §8.3). Phase 4 (`judging.sibling_size_arms`) enabled in **PR #3936** (awaiting merge). |
| 7 | NVIDIA slots look about a third busy in gateway logs while work is queued | Partly explained: aborted hung calls hold slots and are not logged |
| 8 | `judge:sibling`: 57 of 364 replies failed validation | Repeated answer ids, #3530 merged. Re-measure **2026-12-27:** rows not completed 62 of 833 before #3663, 12 of 350 after. |
| 9 | Gemini moment calls hit 250k input tokens a minute; refusals for 3.5 and 3.7 Flash name the 3.6 and 3.8 quotas | Not investigated: the four may share two quotas **2026-12-27:** two causes. The rolling window summed calls up to `burst_tokens`, past the 250,000 limit (#3684). `gemini-3.5-flash` is served as `3.6-flash` and `3.7-flash` as `3.8-flash`, so each pair has one quota of 20 requests a day (row 18). |
| 10 | Invalid replies: locator 16 of 219 (mostly OrcaRouter DeepSeek), moments 4 of 45 | Not investigated **2026-12-27:** 60 moments and 44 locator failure markers read. Mostly three form slips (#3686). OrcaRouter DeepSeek moments replies with missing or extra fields (about 10 markers) are not fixed. |
| 11 | Nemotron answered no quote-choice (`choose`) question in judge packets; chat replies covered about 55 to 70% of items | Cause found: NVIDIA guided decoding does not produce the fourth branch of the answer union. #3553 merged. Re-measure `choose` answers **2026-12-27:** fixed by #3663. `answer_missing` per judge run: 1,222 to 5,434 before (12-26), 1 to 597 after. |
| 12 | About 99 `validate` items in the sample came back without an id | Not investigated; re-measure after row 11 **Closed 12-29:** items are numbered since #3732; no reply id was anything but a `q` number (review/78 §9.2). |
| 13 | Queued judge jobs the producer no longer tracks (superseded) still wait for quota | Not investigated: whether the producer should cancel them |
| 14 | `judge:anchor`: thousands of items marked for the second anchor (Decider) each run | `LATER_ANCHOR_SHARE` gives it a quarter of a run's anchor slots, about 19 packets. 262 calls on 12-25, with OpenRouter's shared 1,000 a day about half used. Proposed: 36 packets a run, anchor waiting limit 160 **12-29:** done since 12-26 (36 packets, 160 waiting). Decider handled 168 jobs by 14:00 UTC, OpenRouter 259 of 1,000 a day used by 13:00. Closed; no further raise. |
| 15 | Qwen's queue rose from 56 to 93 on 12-26 | The judge evaluation cohort (`judge-eval-cohort.yml`, run twice a day by a Paseo schedule for #3246) sends Qwen questions outside the producer's 40-packet limit. After #3553 changed the request revision, its 21:30 UTC run sent about 43 unanswered questions as new jobs; the old ones are still queued. Row 3's "not growing" covered the producer only. Maintainer, 2026-12-26: cancel nothing, let every Qwen job drain **2027-01-01:** three `judge-eval-cohort.yml` runs on 12-31 (`15:40`, `17:55`, `23:00Z`) pushed Qwen queued to 300 and left 879 completed judge jobs with no `valid` row in the 12-31 packing report (`judge:adjudicator` 327/608, `judge:anchor` 350/1,323, `judge:sibling` 349/1,332). Maintainer (2027-01-01): leave `judge-eval-cohort.yml` unchanged. |
| 16 | Since #3553 Nemotron answers `grade` and `choose` with `verdict`: right field 17 of 237 and 1 of 720. Rows 11 and 12's re-measure | Built, #3663. **Measured 2026-12-28:** wrong field fixed; 95% target missed. Nemotron validate 94.9%, gate 96.7%, grade 94.0%, choose 92.1%, mostly shortened ids. GLM on NVIDIA puts `grade` answers in `choices` (53.9% right). **Fix built 2026-12-28** (review/78 §9.2: numbered items, lists renamed, shortened ids accepted); re-measure all kinds, `gate` first, 24 hours after it merges. The outcome record's `answered_items` counted reply ids that were never asked (10 of 116 rows exceeded `items`). Fixed 2026-12-28: only asked ids count, and requests sent before items were numbered have no count, so compare shares only from rows written after the fix. **Measured 2026-12-29** (review/78 §9.2): `validate` 99.3% and `choose` 98.3% meet 95%; `gate` 88.3% and `grade` 93.8% do not, because replies leave items out. `gate` is worse than before #3732. Next step proposed, waiting on a maintainer choice **12-29:** `gate` omission still waits on the maintainer (review/78 §9.2). **Closed 12-31:** 150 Nemotron sibling replies of 12-31: `validate` 2,847/2,875 (99.0%), `gate` 300/301, `grade` 233/233, `choose` 58/58. A second 12-31 count over every `judge:sibling` reply: validate 98.7%, gate 96.1%, grade 94.1%, choose 98.3%. `grade` still misses 95%: Nemotron pads lists to reach `minItems` and writes a `grade` question in two lists, which drops it. Parser change built 2026-12-31; GLM writes the mirrored `choose` letter, not fixed (review/78 §9.2) |
| 17 | 2026-12-27: large locator packets have one working route | MiniMax and Kimi time out on every call, Ultra is 404, DeepSeek's routes stop near 128,000 tokens. Beam: 200 requests a day, and 24 of 202 calls ran out of output. Waiting on a maintainer choice **Later 2026-12-27:** Kimi K3.2 Flash qualified for the lane in a separate session (90.8% over 36 meetings; `evals/chapter-locator/results/2026-12-27-kimi-k32-flash.json`, on its own branch). `hy4-flash-free` is gone from BeatAPI's list; its successor `hy4.1-flash-free` was tested and is not added: 11 of 12 valid, 66.7% item-and-time within 60 s over all 12 meetings and 81.8% on the valid ones (Beam 87.0% and 89.5%). **12-29:** closed for routes: Kimi K3.2 Flash is in the lane on both BeatAPI accounts and answering (row 30 covers its invalid replies). **12-29:** `nvidia_minimaxai_minimax_m3_1_flash` still answers nothing: 29 locator timeouts and no completion on 12-28 and 29, and three direct requests (one line, about 30k and 120k tokens) got no reply in 300 s. Beam: see row 31. **12-29 (maintainer):** keep the MiniMax route and let it back off (at most about one probe an hour); decide for good when NVIDIA removes the model. NVIDIA lists no newer MiniMax. |
| 18 | 2026-12-27: eight Gemini Flash routes are four quotas | The Worker allows 40 requests a day per pair where Google allows 20. Needs a shared quota group. Waiting on a maintainer choice **2026-12-27:** maintainer chose a shared quota group, per key and per underlying model. Built (`fix/llm-gemini-alias-quota`), not merged. **12-29:** merged (#3705). |
| 19 | 2026-12-27: single-request ceilings above the per-minute limit | Gemini Flash routes declare 317,000 to 338,000 tokens (from the 12-22 catalog calibration). One 300,000-token request to Flash Lite was refused. One sample, so not changed |
| 20 | 2026-12-27: a locator job (206,972 tokens) failed `unadmissible` with MiniMax and Kimi timed out once each | A timeout is a route's turn only after two, so this looks like a breach of the every-route rule. Job `53b0e0eb`. Cause not found **2026-12-27:** cause found. The oversize check counted a route whose configured ceiling is below the packet as untried, which hid the routes that fit. #3696. Two more jobs failed the same way (301,674 and 323,825 tokens). Check whether the three are resubmitted after the merge. |
| 21 | 2026-12-27: `judge:anchor` Decision routes refused 81 of 534 calls `own_tpm` | 45,000 tokens a minute, not touched by #3684. Not investigated **2026-12-27:** Google's limit is 50,000 a minute, matching the catalog (direct probe). 207 refusals by 16:00 UTC. They are retried and 75 jobs were queued, so they cost pacing time, not answers. Possible cause, not proven: content-blocked requests are released from the Worker's window but still counted by Google. The Worker's `own_tpm_observed` log event would show it. **Cause found 2026-12-27 (22:25 to 22:55 UTC):** Google admits a Decision request on characters / 4, not on its real tokens; the Worker sizes it at about 0.9 of that. Fix not built. **Later:** fix built on `fix/llm-decision-chars-admission` (routes marked `admits_on_estimate`, one request up to 49,000, the packer sizes Decision in characters / 4). #3721 open. **12-28 check:** #3721 deployed 02:22 UTC. The primary Decision route had 33 `own_tpm` that day, the last at 02:18; none in the three hours after. One oversized request was refused up front (`input_over_route_ceiling`). **Closed 12-29:** no Decision `own_tpm` in the first 13 hours of the day. |
| 22 | 2026-12-27: `remedy:p3` queue at its 200 limit, 294% of daily quota | Still completing (279 on 12-27). Watch |
| 24 | 2026-12-27: one moments job attempted 740 times | 236,184 counted tokens against Flash Lite's 250,000 a minute, refused every time. `own_tpm` uses no retry, the size rule fires only above the full quota, and the per-job quota exclusion covered only Gemma and the tagger. Flash Lite itself recovered after #3684 (22 `own_tpm` in 362 calls by 18:30 UTC); this job is a smaller steady drain (759 attempts by then). #3704, not merged. After the merge check `gemini_3_5_flash_lite` `own_tpm` and the job `5ebaf5b7`. **After merge (00:19 UTC 12-28):** job `5ebaf5b7` ended `split_required` at 834 attempts, so its producer re-plans it smaller. It had gained only 2 attempts before the Worker stopped. |
| 25 | 2026-12-27: the Durable Object ran out of free-tier row reads | 5,000,000 a day. Reached about 22:00 UTC; from 22:11 claims, polls and stats failed until the 00:00 reset. Daily reads 2.0M (12-25), 3.8M (12-26), 5.1M (12-27). About 215,000 an hour all day, before any merge that day. Cause by query not traced. The Worker has a write budget but no read budget. **Later:** traced from per-minute analytics. A minute without the five-minute sweep cost about 800 to 960 rows until the afternoon of 12-26 and about 2,300 after the 15:30 UTC deploys (#3528, #3529, #3531). The cost of every fifth minute rose from about 4,100 to 7,000 rows after the 15:39 deploys on 12-27, so the earlier "before any merge that day" is wrong: that day's merges added roughly 0.6M to 0.8M rows a day (probably #3685; mechanism not proven). Two causes reproduced locally: the claim reads queued jobs of models whose routes are all busy, and the down-primary sweep reads 50 jobs per down model every five minutes. #3718 open. Calls worked again by 00:15 UTC, not at 00:00. About 206,000 rows were read by 01:06 UTC on 12-28, a pace that runs out again late that day. **12-28 check:** #3718 did not lower reads in production: about 2,500 rows a minute and 6,000 every fifth, as before. Two larger causes: the compact queue reader read a full page from every model set naming a model, and the default `/v2/stats` (polled by a desktop widget) grouped every queued job on each call, about 4,000 rows. #3733 open. **Cause under both (15:00 UTC 12-28):** the Durable Object hibernates between cron ticks, so every in-memory timer, cursor and cache was empty each claim. The hourly and five-minute passes ran every minute, and #3718's skip and #3733's stats cache never took effect. #3733 did cut the claim from about 2,500 to 940 rows. PR 3748 stores that state on the scheduler row. **Closed 12-29:** Durable Object analytics show 4.58M rows read on 12-28 and about 60,000 an hour on 12-29 (about 1.4M a day). **Full day measured 12-30:** 1.48M rows read on 12-29, 30% of the limit; hours between 43,000 and 96,000; no failed Worker or Durable Object invocation. Rows written are now the nearer free-tier limit: 72,330 of 100,000 on 12-29 (48,000 to 84,000 on 12-25 to 28; the Worker stops itself at 90,000). |
| 26 | 2026-12-28: a Gemini daily-limit refusal shut routes for a whole extra day | Compiled Worker routes had `reset_timezone: null`, read as UTC. A 429 between 00:00 and 08:00 UTC wrote the full count under the next Pacific day. `gemini_3_1_flash_lite_*` showed 500 of 500 used after 106 calls while 403 agenda jobs waited. #3743: the compiler sets each route's timezone, and `/v2/routes:unblock` takes `clear_daily_count`. After deploy, clear the two routes and check the next day's `own_rpd` blocks end at 08:00 UTC **12-29:** #3743 merged. Gemini 3.1 Flash Lite daily refusals: 25 on 12-28, none seen in the first 13 hours of 12-29. |
| 27 | 2026-12-29: finished calls held their slots through the next claim | Early release waited 60 s, the claim cron's period, so its one partial landed just after the claim; concurrency-1 accounts ran every other minute. A replay of 12-28's bundles: BeatAPI 3,234 blocked account-minutes, 2,417 at 55 s with two partials (OrcaRouter 2,440 and 1,826; NVIDIA 3,435 and 3,038). Fix: #3785. Check after merge: `released_by`, `partial_refused`, BeatAPI calls a day, and rows written (about 900 more) **#3785 merged and deployed 12-29.** Effect not measured yet. |
| 28 | 2026-12-29: a provider's `rpm` was not held across its routes | The compiler emitted it and the Worker ignored it, so a BeatAPI account was asked for a second model inside its minute: 170 of 1,215 calls refused 429 in 25 hours. Fix: #3786. Check: BeatAPI 429s a day near zero; if not, count the minute from the call's end **#3786 merged and deployed 12-29.** Probed with the Worker paused: the limit is per key. The second account is 1 a minute counted from the END of the last success (73 s call: refused 45 s after it ended, accepted at 62 s), now `rpm_counted_from: completion`. The primary account is 10 a minute across models with at least 4 at once, now `rpm: 10`, `concurrency: 4` (maintainer approved). **12-29:** BeatAPI's free-models page: 1 successful request a minute before the first top-up, up to 10 after. So the primary account is topped up and the second is not; the second still measured 1 a minute after its key was rotated. **12-29 22:17:** the second account was topped up ($10, confirmed by the maintainer) but still answers as 1 a minute. A heartbeat checks every 2 hours; raise its limits once it takes effect. **Measured 12-29, 19:35 to 23:45 UTC against the same hours on 12-28:** 9 of 421 BeatAPI calls refused 429 (about 5 of them manual probes), against 25 of 103; completed jobs 228 against 86 (primary account 158 against 41). **12-31:** local Keychain had kept the old `henrysson80` (`cp2`, balance 0) under `svce=citypods/BEATAPI_API_KEY_SECONDARY` while the topped-up `abecoder` (`cp_abe`, balance 12) had a blank `svce`. Fixed the Keychain service fields and pushed the `abecoder` key to GitHub secrets. Probed with both BeatAPI providers paused: 9 of 9 valid calls across three models succeeded and the 10th refused "at most 10 successful requests per minute per account" (1 trailing call still inside the 60 s window); four overlapping calls all succeeded. Raised `beatapi_secondary` and its five routes to `rpm: 10`, `concurrency: 4`, and removed `rpm_counted_from: completion`. |
| 29 | 2026-12-29: AI Gateway made up to three attempts per dispatch | Gateway setting: 3 attempts, 5 s exponential. Only BeatAPI, Airforce and Gemma sent 1. Median refused call: Gemini 18 s, OrcaRouter 120 s. The ledger counts one request where the provider saw up to three. Gemini 3.x Flash (20 a day a key): 37 refused per-minute or per-day against 37 answered in 24 hours. That the retries cause the per-minute refusals is likely, not proven. Fix: #3789, waiting on the maintainer (a retry limit). Check after merge: Gemini Flash per-minute refusals and answered calls **#3789 merged and deployed 12-29** (maintainer approved). The gateway logs do not show retries (`step` is always 0), so how often a second attempt succeeded is unknown. **Measured 12-29 evening:** NVIDIA returned 520 on 14 of 253 calls and OpenRouter's free Decider 429 on 56 of 135 (none and 5 of 42 the day before), which the gateway retries had probably absorbed. OrcaRouter's refusals still take about 120 s with one attempt, so retries were not the cause of that. |
| 30 | 2026-12-29: replies rejected whole for form slips | Outcome records, 12-28 and 29: 48 moments and 42 locator invalid. Junk keys inside items and a leading `{}` anchor: #3787. Over-long quotes (about 19 moments replies): not changed, dropping them loses content (maintainer choice) **#3787 merged 12-29.** Over-long moments quotes: the maintainer chose to drop the quote and keep the reply, #3809. Five recipes are blocked for good; the release tool removed in 4f3b4a0e9 is restored in #3810, which also gives each release a new Worker key (deleting the marker alone replayed the old failed job). #3809 and #3810 merged. The release tool's dry run found 53 releasable markers, all from 12-2026: 29 moments, 13 judge, 11 locator. Not yet released. **12-29:** all 53 released, none failed. |
| 31 | 2026-12-29: smaller losses, not acted on | NVIDIA response timeouts: 22 of 444 Nemotron sibling calls and 17 GLM on 12-28, each holding a slot 720 s. Beam: 16 of 200 locator calls out of output. OrcaRouter refusals are upstream free-tier congestion (`free_rate_limited`), 65 a day, and are charged to the 800-a-day pool; whether OrcaRouter counts them is not known. Chapter titles and the audit remedy still do not split (review/78 §8.3); one invalid title reply in two days **12-29 investigation.** NVIDIA timeouts cost slot time, not answers: every timed-out sibling and title job completed elsewhere. Sibling median call 201 s with about 12k output tokens, mostly reasoning; GLM titles 167 s for about 100 output tokens. MiniMax: row 17. Beam's output-limit failures all stop at the 20,000 cap. In five paired short requests, `reasoning: {effort: low}` cut its reasoning from about 2,600 to 1,030 tokens (`reasoning.max_tokens` was ignored). Locator quality at low effort is not tested. **12-29 Beam, 12 long meetings, default vs `reasoning.effort: low`:** the same 94 of 108 items found (87.0%), all 12 valid both ways, median reasoning 6,855 vs 1,095 tokens, median call 57 vs 15 s, one default call reasoned to the 20,000 cap. Not enabled yet. **#3816 merged 12-29:** the locator lane asks Beam for low effort. Check `output_budget_exhausted` on `kilo_reflection_beam_contributor` after a day (16 on 12-28). |
| 32 | 2026-12-30: deferred judge packets resubmitted as chat prompts | A deferred record kept only `messages`, so a `judge:anchor` packet lost `systemone`; the decision route threw before sending and the job failed at once, with 0 provider calls and no retry (row 36). 160 of 294 packets in the 11:19 UTC judge run were refused by the ingress reservation and resubmitted this way; 34 jobs had failed by 13:11 as `provider_server_error` (30 of them anchor). `schema_min_items` was lost the same way. Fix: #3839, merged 12-30. Check after merge: no `provider_server_error` anchor jobs with 0 attempts, and `dispatch_prepare_failed` absent **Verified 12-31:** 101 anchor jobs failed this way on 12-30 before the deploy, none since. They left no exhausted markers. |
| 33 | 2026-12-30: Kilo rejects our API key (401 `INVALID_TOKEN`) since about 02:00 UTC | All four Kilo routes down, including Beam (200 locator calls a day). Owner action: a new key (user todo filed). The health report showed it only as a cooldown: #3840 makes it an error. **12-30 17:30:** the old key had a short expiry and was deleted. New key tested on Beam, pushed to GitHub and the Worker, the four routes unblocked; no Worker call to Kilo seen yet **12-31:** Kilo answers (194 Nemotron successes since 12-30). No Beam call in the gateway since 12-30: the locator queue is small and Nemotron Ultra answers again. |
| 34 | 2026-12-30: DeepSeek V4.1 Flash returns a near-empty object after long reasoning | 11 of 335 `judge:adjudicator` jobs today, about 20 items each, on BeatAPI and OrcaRouter: 12k to 20k output tokens, then 48 to 341 characters such as `{"checks": [{": ": null}]}`. Also 5 locator, 2 `remedy:p3`, 1 moments, 1 title reply invalid on DeepSeek. Not fixed; test reasoning effort and `json_object` against these packets **12-31:** not acted on. 77 of 84 jobs whose reply a producer rejected (12-29 to 12-31) later completed, so it costs a call, not the answer. **2027-01-02:** 3 more `judge:adjudicator` invalid replies (53 items: `6bb328ba` OrcaRouter 13,307 reasoning tokens → broken JSON `": null"`; `77a19e0d` and `7b5ac191` BeatAPI 10,098 and 14,359 reasoning tokens → empty content). 37/48 BeatAPI and 9/13 OrcaRouter calls used ≥10k output tokens; neither declares `reasoning_controls`. |
| 35 | 2026-12-30: NVIDIA Nemotron 3.5 Super answers 520 | 45 `server_error` by 13:00 (9 on 12-29 by 02:00), since one gateway attempt per dispatch (row 29). No `judge:sibling` job failed from it. Watch **12-31 cause found:** NVIDIA ends a non-streaming Nemotron call at 340 s with a 520 (78 of 472 calls, every one at 340 s); the gateway's three attempts hid it until 12-29. Proven through AI Gateway: a streamed reply ran 437.9 s to all 65,536 tokens, first byte 0.5 s. #3866 streams that route. Check after merge: successes longer than 340 s and no 520 at that time. GLM 5.3 Flash and MiniMax on NVIDIA are a different fault: their 504 at 302 s happens on five-item streamed requests too, so they are not answering (GLM: 0 of 7 production calls from 06:00 to 19:41 UTC). This corrects the earlier reading of the same day. **2027-01-01 check:** 476 of 476 NVIDIA Nemotron calls returned 200 since 2026-12-31T21:29Z (0 x 520; median 98.7 s, p90 189.2 s, max 324.5 s; none >= 340 s yet). **Closed 2027-01-02:** 605 of 606 calls returned 200 since 2026-12-31T21:29Z (0 × 520, 1 × 502 at 0.1 s), with 3 succeeding past 340 s (`349.6 s`, `372.2 s`, `429.1 s`, up to 52,889 output tokens). |
| 36 | 2026-12-30: a failure before the call is sent ends the job at once | A payload that cannot be read from B2, a missing payload, or a request that cannot be built gives a result with no status and no `actual_start_at`. It uses no route turn and matches none of the retry classes, so the job fails on the first one, whatever routes are left (breaks the every-route rule; the code comment says these keep a bounded budget). **12-30:** maintainer chose handling by cause (review/78 §4.1); built. Check after merge: `request_unbuildable` and `payload_unreadable` in `route_failures` **Verified 12-31:** no job has failed with 0 attempts since the deploy. |
| 37 | 2026-12-31: the daily budget report was cancelled at its 10-minute limit on 12-30, so #3280 stopped updating | Its packet section read about 4,400 record objects a day one at a time. Fix in #3865: ten at a time (7 days in 3.5 minutes from a laptop), limit 20 minutes. Check: the next run of "LLM: daily reports" updates #3280. Still grows with the work; merging a day's objects into one would end that. **Verified 12-31** from the branch: the `budget` job took 4 minutes and updated #3280 |
| 38 | 2026-12-31: BeatAPI GLM 524 at 125 s, streamed | 29 of 579 calls since 12-30: BeatAPI sends no first byte in time. 21 of 26 jobs then completed on OrcaRouter. The run of them put both BeatAPI GLM routes on the timeout ladder. Not acted on; watch **2027-01-02:** 135/135 BeatAPI GLM calls returned HTTP 200 in the ~20.5 h gateway window (0 × 524). |
| 39 | 2026-12-31: judge items answered but never recorded as accepted | Outcome records of 12-30, completed jobs: no valid record for 922 of 13,275 adjudicator items (6.9%), 1,444 of 19,221 sibling (7.5%) and 3,242 of 33,202 anchor (9.8%), though `answered_items` is near 99%. Mostly parts of packets. Possibly the largest loss left; cause not known (not `quote_check_deferred`, 0 in the run read). Next: follow one packet's missing questions in the judgment ledger, to tell a counting gap from discarded answers **2027-01-01 cause found:** on 12-30, `missing_part_keys` explains 100% of anchor's gap (1,698/1,698, 0 zero-valued) and 83% of sibling's (780/936) and adjudicator's (804/964), with 0 new keys arriving on 12-31. Two sample recipes traced to B2 `state/llm_deferred/` and `state/sources/*/episodes.json`: `judge-anchor-aa0b7d15...` (53/53 answers stored, 5 judgments + 48 pending) and `judge-adjudicator-0ca80655...` (20 completed, 11 unique judgments + 9 pending). Three of the four episodes (`30955a26`, `f486e1ae`, `7a021ba2`) had 100% orphaned `pending` markers (17/17, 5/5, 4/4) because `r6-moments` regenerated candidates with `zai/glm-5.3-flash`, changing `subject_id`; `_collect` skips markers not in current `spec.subjects(ep)` and `_count_superseded_outstanding` never drops settled ones. The fourth (`762ea1bc`, 31/31 current `tag` markers still pending) warrants a follow-up check. Also, `runner.py:1808` records synchronous `JobResult` returns without calling `valid.add`. **Merged in PR #3920 (2027-01-01):** drops settled orphaned `pending` markers in `_count_superseded_outstanding` while keeping queued, unreadable, retired-role, and empty-recipe markers. **2027-01-02:** checked `762ea1bc` — all 25 pending `tag` subjects (31 markers, `rule:2`) have `candidate_state: "historical"`, which `tag_task.py:52` excludes from `_subjects(ep)`, so all four traced episodes are superseded. **PR #3927** merged (`05:24Z`) to record `ValidItems` for synchronous `JobResult` returns at `runner.py:1832`. On 2027-01-01 packing report, 791 uncounted completed jobs remain, dominated by `cloud_run_karpo_12b_fp8` (218), `cloud_run_karpo_9b_fp8` (218), `openrouter_pplx_decider_v1_3_free` small packets (320), and Groq Qwen (55). |
| 40 | 2026-12-31: NVIDIA GLM 5.3 Flash and MiniMax M3.1 Flash return no 200, streamed or not | 504 at 302 s even for five items; GLM 0 of 7 production calls from 06:00 to 19:41 UTC. Both still listed, and Nemotron answers in about 1 s on the same key. Daily check and next steps: §3.1 **2027-01-01:** GLM returned **200 in 210.0 s** (control Nemotron 200 in 0.8 s) and answered **22 of 23** live Worker calls since 2026-12-31T21:29Z (1.4–241.4 s, up to 50.5k input / 3.1k output tokens; one 504 at 302.4 s). **Later 2027-01-01 (GLM closed, PR #3922):** gateway logs since 2026-12-28 (123 calls) show 96/96 HTTP 200s < 300 s (max 299.5 s) and 25/25 HTTP 504s at 302.1–302.9 s (median 302.4 s). Non-streaming 16k probe returned 504 at 302.35 s; streamed through AI Gateway it ran 364.48 s (16k, 1.92 MB) and 456.53 s (32k, 2.80 MB), plus a 5-item `json_schema` `stop` reply (20.15 s, `schema_ok: True`), all parsed identically by `parseChatStreamTail` and `assemble_chat_stream` (direct stream also verified: 17.50 s, `stop`, valid schema + usage). Opened **PR #3922** (`stream_response: true` on `nvidia_z_ai_glm_5_3_flash`, merged and deployed 2027-01-02T04:42Z). **2027-01-02 GLM check:** 15/16 HTTP 200 since `04:42Z`, including 2 past 302 s (`303.5 s`, `322.3 s`); 1 × 504 at `302.3 s` (prefill timeout before first byte). Opened **PR #3935** raising `output_context_limit` from stale `4096` to proven `32768` after a live `judge:adjudicator` `output_budget_exhausted` (`4095` reasoning tokens). **MiniMax stays open (2027-01-02):** **504 at 302.19 s** through the gateway (control Nemotron 200 in `1.02 s`), still the only MiniMax model in `/v1/models`, and 35 s 0-byte timeout direct (`max_tokens: 16`, both non-streaming and `stream: true` + `reasoning_effort: "low"`). |
| 41 | 2027-01-01: `authorizeRetry` drops route quota and backoff feedback after `MAX_429_RETRIES` | Jobs with `attempts >= 2` (after earlier 503 retries) exited `authorizeRetry` early for every class except `own_tpm`, skipping `own_rpd`, `own_tpd`, and `own_rpm` (`Retry-After` `maxBlockedUntil`, `buffer_seconds`, `throttle_streak`). `gemini_3_8_flash_primary` took 17 `own_rpd` 429s before 08:00 UTC on 01-01 (13 on 12-31) on jobs `0debf667` and `f278a3ac`; `orcarouter_zai_glm_5_3_flash_free` took 60 `own_rpm` 429s in hour `2027-01-01T00` (including attempts 3 and 4). **Merged in PR #3913 (2027-01-01, deployed 17:50:29Z).** **2027-01-02 (13:00Z check):** Gemini 3.x had 43 calls (42 × 200, 1 × 503 on Flash Lite; 0 × 429); OrcaRouter GLM had 71 calls (68 × 200, 1 × 503, 2 × 429 both `attempt: 1`). Neither `own_rpd` nor `attempts >= 2` `own_rpm` has fired live yet. |
| 42 | 2027-01-02: `orcarouter_zai_glm_5_3_flash_free` ignores all reasoning-control flags | Replay of `chapter-titles` call `01a2d33b`: `reasoning_effort: low`/`minimal`, `reasoning.enabled: false`, `reasoning.max_tokens: 256`, `thinking.budget_tokens: 256`, and `enable_thinking: false` all returned `finish=length`, `2,047` reasoning tokens (`none` and `thinking.disabled` returned 400). Live 01-01 + 01-02: `judge:adjudicator` median 23,438 out / 326.4 s (max 737.6 s); `chapter-titles` median 7,439 out / 91.0 s (max 16,391). In the 2027-01-01 packing report, OrcaRouter caused 14 of 21 `judge:adjudicator` timeouts (`448 s` p50, `8.6` valid/attempt, `1,635` out tok/item) vs BeatAPI GLM (`40 s` p50, `18.8` valid/attempt, `122` out tok/item; 135/135 HTTP 200, both accounts 10 rpm / concurrency 4). Awaiting maintainer decision on promoting BeatAPI GLM above OrcaRouter GLM (and whether to A/B `low` on `r6-moments`, currently 27k median out on both providers). |
| 43 | 2027-01-02: `payload_unreadable` retries every ~1 min with no backoff | 23 `payload_unreadable` events during `00:25–00:42Z` (across `nvidia_nemotron` ×14, `gemini_decision_1` ×6, `openrouter_nemotron` ×3) caused `df88df66` (`judge:sibling`, `attempts: 0`) to fail `provider_payload_unreadable` because `MAX_PAYLOAD_READ_RETRIES = 10` runs back-to-back across claims. Awaiting maintainer decision on adding exponential backoff between retries while keeping the 10-retry cap. |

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
- **2026-12-27** — 936 queued (657 a day earlier), 554 of them locator. Opened:
  - #3684: rolling token windows held to `tpm`. By 13:00 UTC, 190 of 274 Flash Lite calls had been
    refused `own_tpm` (326 of 1,159 on 12-26).
  - #3685: DeepSeek stays a locator backup above its primary band, and queued jobs gain it.
  - #3686: moments and locator replies that differ only in form are kept.
  - None is merged or deployed. Next session: `own_tpm` on Gemini routes, the locator queue and how
    many pending jobs name DeepSeek, invalid markers by shape.
  - Phase 1 check (due 01-02): one breach candidate, row 20. Chapter titles and the audit remedy
    still do not split (§8.3 of review/78).
  - AI Gateway logs were not read: the session had no API token for them. The other three telemetry
    sources and the bucket's failure markers were used, plus about 15 direct Gemini probes.
- **2026-12-27 (second session)** — #3684, #3685 and #3686 merged and deployed (15:39 UTC).
  - In the first half hour after the deploy the few Flash Lite calls were all refused. Cause: row
    24, one job retrying without limit, in a quiet period.
  - Opened #3696 (row 20). Built but not merged: shared Gemini quota (row 18), `answered_items` in
    the outcome record (review/78 §9.4), and the large-packet exclusion (row 24).
  - A job's `attempts` count is in `/v2/jobs:poll-batch`. Look for large counts when a route's
    `own_tpm` stays high: retries that use no limit do not show as failures.
- **2026-12-27 (Hy4.1 Flash test)** — 12 long meetings, BeatAPI primary key, direct calls, no
  catalog route. It needs the schema in the prompt with `json_object` and 32,768 output tokens:
  with `json_schema` every reply was a bare list without `confidence` or `rationale`. With that shape:
  11 of 12 valid (one gateway 524), median 78 s, joint recall 72 of 108 (88 targets in valid
  meetings). One pass, not rerun. Raw replies stay on the maintainer's machine.
- **2026-12-27 (18:30 UTC, after-deploy check)** — Flash Lite 362 calls with 22 `own_tpm` (#3684
  works). Queue 1,800 to 1,649 in 2.2 hours; 189 jobs completed, none newly failed; no new
  `unadmissible`; 2 failure markers since the deploy. Decision `own_tpm` 28 in 54 calls (row 21,
  still open). Opened #3704 (row 24) and #3705 (row 18).
- **2026-12-27 (22:00 to 23:00 UTC)** — #3704, #3696, #3705 and #3710 merged; Worker deployed
  22:05. Effects not yet measured, because of row 25.
  - `wrangler tail` showed the read-limit errors and one `own_tpm_observed`: reservation 44,056,
    estimate 51,406, nothing else in the window.
  - Direct probes of `gemini-decision-1` while the Worker was stopped, one fresh minute each:
    35,719 real tokens accepted and 35,950 refused (just under and over 200,000 characters);
    220,000 characters of long words (about 23,000 tokens) refused; 110,000 characters of
    punctuation (73,559 tokens) accepted. So admission is characters / 4 against 50,000, and two
    18,000-token requests in one minute pass while one 36,000-token request does not.
  - Row 21 fix, proposed: size `decisions` routes at no less than characters / 4; let one request
    use up to 49,000; have the judge packer size Gemini Decision in characters / 4. 13 of 38 pending
    Decision jobs were over 45,000 and 1 over 50,000, which Google can never accept.
  - Stored Worker logs could not be read: both the environment token and wrangler's sign-in are
    refused by the observability API. Only live tail works.
- **2026-12-27 (into 00:00 UTC on 12-28)** — Traced row 25 and opened #3718. In a local workerd
  harness with the production queue snapshot, six busy claims on identical state read about 900
  rows instead of 3,800 with the same placements, and ordinary claims about 190 instead of 290.
  Built the row 21 fix. Three Worker quota tests failed whenever they ran across 00:00 UTC, with
  or without these changes. A shifted clock later showed a fourth; all four now pin the clock.
- **2026-12-28 (02:23 UTC)** — #3718 and #3721 merged and deployed. Reads before the deploy: about
  513,000 by 02:12 UTC. A check of the new rate is scheduled for 05:25 UTC.
- **2026-12-28 (judge reply format check)** — #3663 measured from 846 new-format gateway calls
  (review/78 §9.2): `grade` and `choose` went from 7.2% and 0.1% to 94.0% and 92.1% on Nemotron,
  still short of 95%. 104 old-format requests still ran. Judge jobs ending invalid in the outcome
  record: sibling 13 of 751, adjudicator 3 of 167; 14 of the 16 match a rejected or empty reply in
  the gateway, 2 have no gateway log.
- **2026-12-28 (judge item ids and list names)** — Built the fix in review/78 §9.2. GLM's `grade`
  answers were in `choices` because that list was sent first. Queued before the change: 88
  `judge:sibling` and 65 `judge:adjudicator` jobs; their replies stay readable, and the evaluation
  cohort sends its unanswered questions again under revision 6 (row 15).
- **2026-12-28 (05:25 to 06:40 UTC)** — Scheduled check of rows 21 and 25. About 1.35M rows read by
  05:23 UTC. The local harness for #3718 held 717 jobs and about 10 model sets, too small to show
  the per-set over-read; check production rows after a deploy, not only the harness. #3733 adds
  `rows_read` to the Worker's budget log line so a live tail shows it per call. `wrangler tail`
  needs the maintainer's wrangler sign-in: the environment token is refused.
- **2026-12-28 (13:00 UTC daily session)** — 1,531 queued: 556 `chapter-locator`, 403
  `chapter-agenda`, 236 titles, 200 `remedy:p3`.
  - **Daily quotas were booked on the UTC day** (row 26, #3743). The largest cause found.
  - Locator replies: since #3686 deployed, 30 of 776 were invalid, 18 of them only for an
    `evidence_type` over 40 characters (#3744). Beam's `unit_id` slip is mostly gone: one masked
    value since 09:00 on 12-27, five bare digits, which stays refused.
  - #3732 checked: `judge:sibling` answered 4,272 of 4,290 asked items (99.6%) in outcome rows from
    07:00 UTC. Per-kind shares (row 16, `gate` first) still need gateway logs.
  - Row 25: 3.25M rows read by 13:00 UTC at about 250,000 an hour, so the 5,000,000 limit arrives
    about 20:00 UTC unless #3733 is merged.
  - `tencent/hy3-free` is gone from OrcaRouter's model list and answers 404 (14 calls so far today).
    The catalog's daily run removes it. With Nemotron Ultra also down, `chapter-agenda` then has
    only Gemini 3.1 Flash Lite (1,000 a day, against 277 reserved jobs).
  - NVIDIA MiniMax: 187 consecutive timeouts; its half-open probes used 11 calls of 720 s. Not
    changed (maintainer rule: outages of listed models are low priority).
  - review/78 §9.3 (stop asking unanswerable questions) is not started: with 99.6% answered it
    would save little. Phase 1 (§8.4) check still due 2027-01-02.
- **2026-12-28 (14:50 to 15:20 UTC)** — #3733 merged and deployed (14:52). `rows_read` in a live
  tail: claim about 940 (2,500 before), `stats` about 3,850 a call, detailed stats about 23,000.
  About 3.8M rows had been read by 15:02. Almost every call minutes apart built a fresh object,
  which explains why cached or timed work never held. PR 3748 opened. Test periodic state on a
  fresh object; a harness that reuses one object cannot show this.
- **2026-12-28 (15:41 to 15:51 UTC)** — PR 3748 merged and deployed (15:43). Live tail: claims
  about 200 to 700 rows after the first (1,354), one cold `stats` call 4,063 and two cached ones
  under 1,000. Analytics over the next six minutes: about 1,400 rows a minute, against about 4,000
  before #3733. 3.95M rows read by 15:50, so the day projects to about 4.6M. The sample is short
  and holds no detailed-stats call (about 23,000 rows); check a full day before closing row 25.
- **2026-12-28 (18:59 UTC)** — PR #3761 merged: replaces withdrawn `tencent/hy3-free` with
  BeatAPI's `hy4.1-flash-free` (`stream_response: true`, `output_context_limit: 65536`) as
  backup-tier routes for `chapter-agenda`; Hy3's stored results stay reusable. Streaming removed
  BeatAPI's ~125 s 524 edge cutoff (0 retries/unanswered across 53 eval episodes). BeatAPI
  ignores reasoning-off parameters, and `thinking_tokens` alone reached 16,561–24,033 on the 5
  long-agenda failures at 16,384; all 5 passed on the first attempt at 32,768 (highest:
  30,354), so the limit was set to 65,536 for headroom. Next check: confirm #3761 deployed and
  is draining `chapter-agenda` backup jobs.
- **2026-12-29 (judge reply re-measure)** — #3732 measured from 809 new-format replies (review/78
  §9.2). Nemotron: validate 99.4%, gate 88.5%, grade 93.6%, choose 98.2%, 583 reply tokens per
  answered question (682 before). Id and wrong-list losses are gone; 17 of 293 replies with `gate`
  items listed none. Invalid jobs: 2 of 906, both old-format requests. No code changed.
- **2026-12-29 (13:00 UTC daily session)** — 815 queued, down from 1,803 at 16:38 UTC on 12-28:
  421 `chapter-locator`, 80 sibling, 74 `remedy:p3`, 54 titles, 25 adjudicator. No `chapter-agenda`
  queue (209 on 12-28, after #3761).
  - Opened #3785 (row 27), #3786 (row 28), #3787 (row 30). Opened #3789 (row 29) for the maintainer's
    decision. None is deployed, so no effect is measured yet.
  - Phase 1 check (§8.4, due 01-02), outcome records for 12-28 and 29 (7,775 jobs): 48 failed, 46
    of them Decision content blocks. The other two are jobs stuck before #3704 and #3721. No job
    failed with an untried route that is not already explained here.
  - Verified: rows 21, 25 and 26; #3744 (no `evidence_type` rejection after it merged).
  - BeatAPI and OrcaRouter slot figures in row 27 are a replay model, not a measurement.
- **2026-12-29 (19:30 UTC, merges)** — #3785, #3786, #3787 and #3789 merged after a combined
  CodeRabbit review (no findings) and 10,204 passing tests; the Worker deploy of #3789's merge
  succeeded. Flow changes: finished slots are released before the next claim (55 s, two partials);
  a provider `rpm` covers all its routes, counted from completion for the second BeatAPI account;
  the primary BeatAPI account is 10 a minute and 4 at once; one AI Gateway attempt per dispatch;
  junk item keys are ignored. A post-merge check is scheduled for 23:45 UTC.
- **2026-12-29 (22:40 UTC)** — Flow changes: the locator lane sends Beam `reasoning.effort: low` (#3816); 53 recipes blocked by reply faults were reset and will be resubmitted by their producers. #3819 removes a hard-coded route list that failed the retirement PR #3773.
- **2026-12-29 (23:45 UTC post-merge check)** — Worker deploy succeeded. Evening window against
  12-28: chapter-locator completed 203 against 6, all completed jobs 673 against 835 (locator
  packets are far larger: 23.6M against 14.0M input tokens), answered judge items 3,470 against
  3,316. No Worker errors; CPU p50 1.5 to 3.3 ms and p99 29 to 60 ms. Rows written in the window
  12,294 against 10,613, 71,631 for the day so far. No Gemini `own_tpm` refusal after 14:21;
  Flash answered 86 calls today against 62 on 12-28. OrcaRouter's 800 a day is used up.
  `released_by` and `partial_refused` not checked: the API token cannot read the tail. Beam low
  effort (#3816) is too new to judge.
- **2026-12-30 (00:20 UTC, full-day check of 12-29)** — Row 25 stays closed. No code changed.
  - Durable Object rows read and written, in thousands: 12-25 2,045 and 48; 12-26 3,783 and 82;
    12-27 5,123 and 84; 12-28 4,577 and 78; 12-29 1,481 and 72. 12-29 had no errored invocation
    (12-28 had 9 Durable Object exceptions). The logs themselves were not read.
  - Completed jobs in the outcome record (rows start 05:58 on 12-26, none before): 12-26 3,155,
    12-27 4,137, 12-28 5,136, 12-29 4,751. In the same 06:00 to 22:00 window, which leaves out
    the outage: 2,647, 2,998, 3,566, 3,237.
  - The fall from 12-28 is the `chapter-agenda` queue running out (674 jobs on 12-28, none seen on
    12-29). Without that lane: 4,462 to 4,751 for the day (+6%), 3,140 to 3,237 in the window
    (+3%). Judge items on completed jobs: 49,579 and 50,248. Much of 12-29 was limited by the
    work submitted, so this does not measure capacity.
  - Calls that returned usage (`/v2/stats`, includes invalid replies): 12-24 2,298, 12-25 2,837,
    12-26 4,201, 12-27 4,494, 12-28 4,907, 12-29 4,777. Calls without usage: 12%, 10%, 17%, 21%,
    10%, 10%.
  - Wasted calls on 12-29: 517 of 5,294 returned no usage, plus 55 jobs with invalid replies
    (about 11% together). Largest failure classes: `own_rpm` 227 (163 on the second BeatAPI
    account, row 28; 59 OrcaRouter), OpenRouter's free Decider 86 refusals (row 29), content
    blocks 67, response timeouts 55.
  - Lost answers on 12-29: (1) 433 of 20,953 judge items left out of completed replies, 426 by
    Nemotron on `judge:sibling` (row 16); (2) 29 `judge:anchor` jobs (314 items) failed on
    content blocks; (3) 55 invalid jobs: moments 30 and locator 17, mostly OrcaRouter DeepSeek for
    moments. The fixes #3787 and #3809 merged during the day; re-measure on 12-30.
  - Row 31: Beam `output_budget_exhausted` 4 on 12-29 (16 on 12-28); #3816 merged late in the
    day.
  - This check's six detailed `/v2/stats` calls read about 140,000 rows on 12-30.
- **2026-12-30 (13:00 UTC daily session)** — 172 queued (278 at 02:27). Opened #3839 (row 32, the
  largest loss found) and #3840 (row 33).
  - Earlier fixes, from today's outcome rows and `route_failures` up to about 13:00 UTC:
    - #3826 (list minimums): `judge:sibling` answered 10,631 of 10,698 items (99.4%) from 02:00
      today, against 97.7% before 20:00 on 12-29. `judge:adjudicator` 98.8%.
    - #3786 (BeatAPI per-provider rate): no BeatAPI `own_rpm` refusal today (163 on the second
      account on 12-29).
    - #3809 and #3787 (form slips): moments invalid 1 of 411 jobs, locator 2 of 99.
    - #3816 (Beam low effort): not measurable, Kilo is down (row 33).
  - `judge:anchor` failed 21 jobs on content blocks in today's rows (row 4's path).
  - `judge:anchor` ingress 556 of 556 by 12:53: no lane borrows another's reservation before 12:00
    UTC (site_config `llm_lane_budget`), so refused packets wait for the sweep. That is by design;
    row 32 is why they then failed.
  - Rows written: 34,340 of 90,000 by 13:00.
  - The packing report took over 10 minutes from a laptop: it reads each record object in turn.
    A parallel read of two days (3,119 objects) took about 2 minutes.
- **2026-12-30 (17:30 UTC)** — #3839 and #3840 merged and deployed. Kilo key replaced (row 33). Row
  36 found while checking how row 32's jobs failed.
- **2026-12-30 (option A)** — #3854: a failure before the send is handled by its cause (row 36).
  Check after merge: no job fails with `attempts` 0 except `provider_payload_missing`,
  `provider_payload_unreadable` after ten retries, or one whose every route refused the request.
- **2026-12-31 (13:00 UTC daily session)** — 70 queued (172 a day earlier), 42 of them Qwen.
  Completed jobs in the outcome record on 12-30: 4,076, with 136 failed and 24 invalid. Of the
  failed, 102 were row 32 (fixed) and 34 Decision content blocks.
  - Wasted calls now, from gateway logs since 12-30: NVIDIA's cut-offs (row 35: 106 calls, about
    9 hours of slot time, on the route with a concurrency of 4), then BeatAPI GLM 524 (row 38),
    OpenRouter's free Decider 429 (115 calls) and OrcaRouter GLM 429 (82 calls). Fixed the first.
  - Lost answers: judge items left unanswered fell to 165 of 19,124 on `judge:sibling` (row 16
    closed). Content blocks fail about 314 anchor items a day (1.1%); no packet repeated, and
    halves are asked again.
  - Verified: rows 16, 32, 33 and 36, and #3809/#3787 (2 invalid moments jobs on 12-30, 30 on
    12-29).
  - Not explained: 7 to 10% of judge items have no accepted record (row 39). Look at this first.
  - Considered and dropped: sending a producer-rejected reply back to the Worker for another route
    (row 34's numbers).
  - Phase 1 (§8.4, due 01-02), early look at 12-30 and 31: every failed job is a content block
    (both Decision keys tried; an anchor job names one model), row 32, or one Qwen request defect
    on its only route. No untried route found.
  - Phase 4 (size arms) can be turned on after the 01-02 check: review/78 §11.3.
- **2026-12-31 (judge re-measure, row 16)** — after #3813 and #3826, `judge:sibling` `grade` is
  94.1% (target 95%); `validate`, `gate` and `choose` pass. `judge:adjudicator` is below on
  `gate`, `grade` and `choose`. Numbers and causes: review/78 §9.2.
- **2026-12-31 (20:15 UTC, secondary BeatAPI key)** — Root cause of the stuck 1/min checks:
  macOS Keychain had `citypods/BEATAPI_API_KEY_SECONDARY` as the service (`svce`) of the old
  `henrysson80` item (`cp2`, `credit_balance: 0`), while the topped-up `abecoder` item (`cp_abe`,
  `credit_balance: 12`) had `svce=<NULL>`. Repointed the Keychain service fields (`henrysson80` →
  `citypods/BEATAPI_API_KEY_HENRY`, `abecoder` → `citypods/BEATAPI_API_KEY_SECONDARY`) and pushed
  the `abecoder` key to GitHub secrets. Probed with both BeatAPI providers paused: 9 of 9 valid
  calls across `deepseek-v4.1-flash-free`, `kimi-k3.2-flash-free`, and `hy4.1-flash-free`
  succeeded in 14 s and the 10th returned `429` ("at most 10 successful requests per minute per
  account", with 1 trailing call still inside the 60 s window); 4 overlapping valid calls all
  returned `200`. Raised `beatapi_secondary` and its five routes to `rpm: 10`, `concurrency: 4`
  and removed `rpm_counted_from: completion`. (`hy4-flash-free` returned `404` on `abecoder`;
  left untouched here as a separate follow-up.)
- **2026-12-31 (20:40 UTC, proof for #3866)** — `NVIDIA_API_KEY` is in `citypods-env`, so NVIDIA can
  be probed from the maintainer's machine. Long streamed calls through AI Gateway: Nemotron passes;
  GLM 5.3 Flash and MiniMax M3.1 Flash returned no byte before a 504 at 302 s, on large and tiny
  requests alike. #3866 narrowed to Nemotron. NVIDIA GLM currently answers nothing; its route health
  blocks it between probes, and `judge:adjudicator`, moments and titles have other GLM routes.

- **2026-12-31 (21:40 UTC, after deploy)** — #3865 and #3866 merged; Worker deployed 21:29. The
  first 7 Nemotron calls on NVIDIA were streamed, returned 200 in up to 158 s, and were stored as
  `.sse` results that assemble to valid JSON with all 25 questions answered. None ran past 340 s
  yet. Next session: successes longer than 340 s, no 520 at that time, and Worker CPU.
- **2026-12-31 (22:00 UTC)** — Maintainer asked for a daily NVIDIA GLM and MiniMax diagnosis until
  each returns 200, then a streaming test for larger requests (§3.1, row 40). Next session: #3866
  (successes over 340 s, no 520, Worker CPU), row 39, row 40, and the Phase 1 check due 01-02.
- **2027-01-01 (13:00 UTC daily session)** — 347 queued (67 on 12-31): 307 `judge:sibling` (300
  Qwen, 6 Nemotron, 1 Decider), 46 `judge:anchor` (all `pplx-decider-v1.3`), 3 `chapter-titles`.
  Routes: 50 healthy, 4 backoff, 5 half-open, 1 stood down; `row_budget` 25,914/90,000 written.
  - **PR #3913 opened (row 41):** `authorizeRetry` skipped route quota and backoff feedback for
    every class except `own_tpm` once `job.attempts > MAX_429_RETRIES` (default 1). Fixed for
    `own_rpd`, `own_tpd`, `own_tpm`, `own_rpm`, and `unknown_429`, keeping `payment_required` in
    `completeBatch`. CodeRabbit CLI reviewed (3 findings, 2 changelog fixes applied, 1 verified in
    `index.js:1892-1996`); Worker tests pass (223/223 `coordinator.test.js`).
  - **Row 39 root cause found:** 100% of `judge:anchor`'s 12-30 missing-valid gap (1,698 items)
    and 83% of `judge:sibling` (780/936) and `judge:adjudicator` (804/964) are `missing_part_keys`
    that never arrive on 12-31 (`+0`). Three of four traced episodes had 100% orphaned `pending`
    markers because `r6-moments` regenerated candidates (`zai/glm-5.3-flash`), changing
    `subject_id`; the fourth (`762ea1bc`, 31 current `tag` markers) still needs a check.
  - **Rows 3 and 15:** three `judge-eval-cohort.yml` runs on 12-31 (`15:40`, `17:55`, `23:00Z`)
    pushed Qwen queued to 300 (~2 weeks at ~21 calls/day on Groq) and left 879 completed judge
    jobs without `valid` rows in the 12-31 packing report.
  - **Packing report (2026-12-31):** `judge:anchor` on `openrouter_pplx_decider_v1_3_free` 78%
    valid vs 99% on `gemini_decision_1_*` (97 items lost, 9 extra attempts);
    `orcarouter_zai_glm_5_3_flash_free` 12 `provider_response_timeout` on 12-31 (8 so far on
    01-01) and 66 `own_rpm` 429s on 01-01; `judge:adjudicator` 10% lost across 5 routes (606
    items). `chapter-locator` "43% lost" reflects `len(boundary.anchors)` vs agenda items, not
    dropped answers. `kilo_nemotron_3_5_super_vl_free` took 20 x 503 on 01-01 (backoff rung 4).
    `beatapi_glm_5_3_flash_free` had 2 x 404 `model_unavailable` around midnight UTC and 4 x 524
    (38 BeatAPI GLM 524s on 12-31).
  - **Verified fixes:** #3866 Nemotron streaming 476/476 HTTP 200 (0 x 520, max 324.5 s; none >=
    340 s yet); #3865 packing report finished cleanly; `judge:sibling` 1,332/1,333 (100%) and
    `r6-moments` 1,000/1,000 (995 valid) on 12-31.
  - **Row 40 (§3.1):** `nvidia/nemotron-3.5-super-vl-120b-a12b` 200 (0.8 s),
    `z-ai/glm-5.3-flash` **200 (210.0 s)** plus 22/23 live Worker calls 200 since 21:29Z (one
    504 at 302.4 s), `minimaxai/minimax-m3.1-flash` 504 (302.4 s) through gateway and 60 s 0-byte
    timeout direct (`max_tokens: 16`, non-streaming and `stream: true`). All four remain listed.
  - **Suggested follow-ons:** (1) after #3913 deploys, verify `gemini_3_8_flash_primary` stops
    after its first `own_rpd` 429 and `orcarouter_zai_glm_5_3_flash_free` backs off on retries;
    (2) check why `762ea1bc`'s 31 current `tag` markers stayed pending and add `valid.add` to
    `runner.py:1808`; (3) decide policy on `judge-eval-cohort.yml` Qwen cap/pause and cleaning up
    settled orphaned `pending` markers; (4) complete the Phase 1 check due 2027-01-02 (review/78
    §8.4) and decide on enabling `judging.sibling_size_arms`; (5) test larger non-streaming NVIDIA
    GLM requests for a ~302 s cutoff per §3.1.
- **2027-01-01 (17:50 UTC, maintainer decisions & PR #3920)** — Merged PR #3913 (row 41). Maintainer
  decided: leave `judge-eval-cohort.yml` unchanged (row 15); drop settled orphaned `pending`
  markers in `_count_superseded_outstanding` (row 39, opened **PR #3920**, CodeRabbit CLI 0
  findings, 181/181 `tests/test_judging.py` passing); enable Phase 4 controlled size arms
  (`judging.sibling_size_arms`) after tomorrow's (2027-01-02) Phase 1 check.
- **2027-01-01 (20:28 UTC, row 40 GLM streaming proof & PR #3922)** — Merged PR #3920. Confirmed
  NVIDIA GLM 5.3 Flash's ~302 s non-streaming 504 cutoff in AI Gateway logs since 2026-12-28
  (96/96 200s < 300 s, max 299.5 s; 25/25 504s at 302.1–302.9 s, median 302.4 s) and live (16k
  non-streaming probe: 504 at 302.35 s; 4k: 200 at 119.75 s). Passed the review/75 §3 streaming
  proof through AI Gateway: 364.48 s (16k, 1.92 MB SSE, first byte 27.90 s, max gap 3.08 s) and
  456.53 s (32k, 2.80 MB SSE, first byte 17.26 s, max gap 3.01 s), plus a 5-item `json_schema`
  `stop` reply (20.15 s, `schema_ok: True`), all parsed identically by `parseChatStreamTail` and
  `assemble_chat_stream`; direct non-gateway streaming also verified (17.50 s, `stop`, valid
  schema and usage). Opened **PR #3922** (`stream_response: true` on `nvidia_z_ai_glm_5_3_flash`;
  CodeRabbit CLI 1 question verified). MiniMax M3.1 Flash remains open in row 40.
- **2027-01-02 (04:46 UTC, #3913 check, `762ea1bc` & PR #3927)** — PR #3922 merged and deployed
  (04:42Z). Live check of PR #3913 (deployed 2027-01-01T17:50:29Z): zero `gemini_3_8_flash` 429s
  (1 × 200; Flash Lite 38 × 200, 1 × 503) and only 2 `own_rpm` on OrcaRouter GLM (one `01:48Z`
  burst, both `attempt: 1`); neither the `own_rpd` nor the `attempts >= 2` `own_rpm` path has
  fired live yet. For row 39, `762ea1bc`'s 25 pending `tag` subjects (31 markers, `rule:2`) are
  all `candidate_state: "historical"`, excluded by `tag_task.py:52`, so all four traced episodes
  were superseded. Opened **PR #3927** to record `ValidItems` for synchronous `JobResult` returns
  at `runner.py:1832` (182/182 `tests/test_judging.py`; CodeRabbit CLI 1 test finding fixed).
- **2027-01-02 (13:00 UTC daily session)** — 303 queued: 269 `judge:sibling` (all Qwen, down from
  300 on 01-01; oldest 42.8 h), 33 `judge:anchor` (25 Gemini Decision, 8 `pplx-decider-v1.3` in
  capacity rung 4 with 70 × 429 vs 52 × 200 today), 1 `chapter-titles`. Routes: 61 total (53
  healthy, 3 backoff, 4 half-open, 1 stood down); `row_budget` 23,181/90,000 written;
  `completed_today: 1,436`, `failed_today: 11`.
  - **PR #3935 opened (`nvidia_z_ai_glm_5_3_flash` output limit):** raised stale
    `output_context_limit: 4096` to `32768` (proven in #3922; below `MOMENTS_OUTPUT_TOKEN_BUDGET`
    `36864`) after a live `judge:adjudicator` `output_budget_exhausted` at `4096` (`4095` reasoning
    tokens, `10:58Z`). CodeRabbit CLI: 0 findings; 241 Python + 48 Worker route tests pass.
  - **Phase 1 check (`review/78` §8.4, due 01-02) passed; PR #3936 opened:** enabled Phase 4
    controlled size arms (`judging.sibling_size_arms.enabled: true`) per maintainer's 2027-01-01
    approval (`judge:sibling` 2027-01-01: 22,898 valid items, 99% valid share, 100% completion).
    CodeRabbit CLI: 1 question verified (`config/site_config.yml:515`); 182/182 judging tests pass.
  - **New findings (rows 42–43):**
    - `orcarouter_zai_glm_5_3_flash_free` ignores every reasoning-control flag tested
      (`chapter-titles` `01a2d33b` replay: all 6 variants hit `finish=length` with 2,047 reasoning
      tokens; `none`/`disabled` returned 400). On 2027-01-01 packing report it caused 14/21
      `judge:adjudicator` timeouts (`448 s` p50, `8.6` valid/attempt, `1,635` out tok/item) vs
      BeatAPI GLM (`40 s` p50, `18.8` valid/attempt, `122` out tok/item; 135/135 HTTP 200).
    - `payload_unreadable` burst (23 events, `00:25–00:42Z`) failed `df88df66` (`attempts: 0`)
      after 10 back-to-back ~1-min retries without backoff.
  - **2027-01-02 `llm_packing` (1,452 outcomes, 4,967 valid rows):** 1,435 completed, 11 failed
    (10 Gemini Decision content blocks after trying both keys; 1 `provider_payload_unreadable`), 6
    invalid (3 DeepSeek V4.1 Flash `judge:adjudicator` with 10k–14k reasoning tokens, 53 items; 1
    BeatAPI GLM `judge:adjudicator`; 1 Groq Qwen `judge:sibling` writing `"check"` singular; 1
    BeatAPI GLM `r6-moments`).
  - **Verified earlier fixes:** #3866 Nemotron streaming closed (**605/606** HTTP 200, 0 × 520, 3
    calls ≥ 340 s up to `429.1 s`); #3922 NVIDIA GLM streaming (**15/16** HTTP 200 since `04:42Z`,
    2 calls > 302 s: `303.5 s`, `322.3 s`; 1 × 504 at `302.3 s` prefill); #3927 merged `05:24Z`;
    #3913 not yet exercised live (Gemini 3.x 0 × 429; OrcaRouter GLM 2 × 429 both `attempt: 1`);
    BeatAPI GLM 135/135 HTTP 200 (0 × 524).
  - **Row 40 (§3.1) MiniMax check:** `minimaxai/minimax-m3.1-flash` 504 at `302.19 s` via gateway
    (control Nemotron 200 in `1.02 s`), 0 bytes at `35 s` direct (`stream: false` and `stream: true`
    + `reasoning_effort: "low"`), still the only MiniMax model in `/v1/models`.
  - **Suggested follow-ons:** (1) maintainer decision on promoting BeatAPI GLM above OrcaRouter GLM
    and whether to A/B `reasoning: {"zai/glm-5.3-flash": "low"}` on `r6-moments` (row 42);
    (2) maintainer decision on exponential backoff for `payload_unreadable` (row 43); (3) test
    `reasoning_effort: "low"` / `json_object` on DeepSeek V4.1 Flash `judge:adjudicator` (row 34);
    (4) add a parser alias only if Qwen's singular `"check"` recurs; (5) review/merge PRs #3935 and
    #3936 once CI is green.
- **2027-01-02 (15:00 UTC, Phase 1 one-week check)** — Not passed, replacing the earlier "passed" (row 6, PR #3936): 102 `judge:anchor` jobs failed with no route tried on 12-30 (rows 32 and 36, fixed that day; none found since) and 9 terminal jobs have no outcome row. Tests, split coverage and timeout figures pass. Details in review/78 §8.4; #3513 stays open.
