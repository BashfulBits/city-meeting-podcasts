# review/78 — Adaptive LLM packing

**Status: Phase 1 is built (§8). Phase 2 is L3 (development-ready, §9), designed 2026-12-26 from measured replies. Phase 3 is L3 (§10), designed 2026-12-29. Phase 4 is L3 (§11), built and switched off. Phases 5 and 6 are L2.** Related: [`review/58`](58-llm-pipeline-throughput-balance.md)
(slot time and deadlines), [`review/65`](65-locator-split-packet-design.md) and
[`review/68`](68-moments-split-packet-design.md) (split and merge), [`review/55`](55-adaptive-input-token-admission.md)
(input-size learning), [`review/79`](79-llm-dispatch-health-and-update-log.md)
(telemetry and the daily session).

Issues: #3766 tracks all phases; #3513 (1), #3767 (2), #3768 (3), #3769 (4), #3770 (5), #3771 (6).

## 1. Goal

Return the most valid items per day across every LLM job type that packs work, on every route,
without hand-tuned sizes. In order:

1. No packet stays stuck: a packet that fails for a size-related reason is re-planned smaller.
2. If failures cost more throughput than smaller packets would, pack smaller.
3. If packets are smaller than they could be, pack larger.

Occasional timeouts are acceptable when the work is re-planned and completes.

One rule outranks all three: **a job does not fail, and is not re-planned, while an eligible route
with enough room has not tried it.**

## 2. What exists, and the gaps

| Mechanism | What it learns | Gap |
|---|---|---|
| Provider-catalog probe | What size a provider accepts | Not completion rate, time or items per day. A timeout is never a refusal (`limits.py` `reduction_observation`). |
| Worker learned input ceilings | Size refusals (7-day TTL) | Only refusals. |
| Worker ratio calibration and pack ceiling | Token ratios; largest admissible input | An upper limit, not a best size. Packers add static limits under it. |
| Route failover | Two timeouts, or one size refusal, exclude a route for the job | Retries the same packet. Some other failures end the job with routes untried (§4.1). |
| Split on `unadmissible` | Halves a packet too large for every route | No split after timeout, cut-off or repeated invalid reply. |

A recipe that fails `MAX_TERMINAL_FAILURE_RETRIES` (3) times is `exhausted` and is not submitted
again (`llm_deferred.py`). Deterministic packers can also rebuild the same packet.

### 2.1 Evidence (2026-12-24)

- Worker job list: 498 failed. 150 `unadmissible`, 4 `timeout_recovery_exhausted`, 5
  `provider_output_budget_exhausted`. Timeouts rarely strand work, because failover absorbs them.
- B2 failure markers since 2026-12-10: 441 `exhausted`, about 350 of them schema validation
  failures (mostly judge). Markers are per recipe; the work may since have been re-planned.
- NVIDIA Nemotron 3.5 Super: 63 `provider_response_timeout` by about 16:00 UTC, against 323
  successful calls, each timeout holding a slot for 720 s.
- On the three Nemotron 3.5 Super routes, typical output is 12k to 15k tokens for inputs from 8k
  to 23k. The logs mix job types, so this shows only that **output size may not follow packet
  size**. Smaller packets could lower throughput. Sizes must be tested, not assumed.
- Routes bind on different resources: Kilo (200 requests/day) on requests; OpenRouter
  (concurrency 1) on time.
- The Worker's row budget was not binding (32k of 90k).

Sources: 99,003 AI Gateway log rows (2026-10-29 to 2026-12-24), `/v2/stats`,
`/v2/jobs:terminal-feed`, `state/llm_deferred_failures/`. Gateway logs omit calls the Worker
aborts on some providers.

## 3. Scope: every packing job type

One shared system. Each job type registers a `PackingLane`; adding one must not need tuner changes.

| Lane | Unit packed | Size controls today | Split today (on `unadmissible`) |
|---|---|---|---|
| `topic-tags:tagger` | chapters | 93% of smallest measured route capacity; size tiers | `split_unadmissible_tag_request` |
| `r6-moments` | transcript windows | Worker tiers; 36,864 output reserve | `resplit_window`, depth 3 |
| `chapter-locator` | transcript windows | split only when over the route cap | locator split |
| `chapter-titles` (agenda) | chapters, meetings | 10 chapters/job; bundles of 30 chapters or 40,000 chars | none found (moves to next model) |
| `chapter-titles` (transcript) | chapters | 10 chapters, 60,000 chars | none found (moves to next model) |
| `judge:anchor` | questions | decision ceilings (45,000 to 58,000 tokens) | questions become due again |
| `judge:sibling` | questions | `SIBLING_CEILINGS` (tokens, items) | questions become due again |
| `judge:adjudicator` | questions | 60,000 tokens, 20 items | questions become due again |
| Audit remedy | findings | 12 findings, evidence token budget | not checked |

Not packed, so not tuned: `chapter-agenda`, `interactive-classify`, `remedy:p3`. Out of scope: ASR
and GPU micro-batching (different resources), catalog probes.

## 4. Design

```mermaid
flowchart LR
  T[Rung table] --> P[Packer]
  P --> W[Worker routes]
  W --> C[Collector]
  C -->|outcome record| L[(Packet ledger)]
  C -->|size-related failure| S[Split and resubmit]
  S --> W
  L --> U[Daily tuner]
  U --> T
```

### 4.1 Every eligible route first

A route is **eligible** for a job when the job's policy allows it (including its backup models,
paid or free), it is not retired (`rpd: 0`) or cloud-batch only, and the packet fits its context
window, configured input ceiling and output limit. A busy, paused, cooling or out-of-quota route is
still eligible: the job waits for it.

Learned limits (from other jobs' refusals) and route health only change the **order** routes are
tried in. They never make a route ineligible.

A lane's backup models normally join after `backup_after_attempts` failed calls. A job whose
primary routes are all down (health ladder rung 3 or higher: repeated failures, cooling for 15
minutes or more) never makes a call, so the Worker turns its backups on directly, with the lane's
current backup list. A paused route means wait. Added 2026-12-26: about 400 chapter-locator jobs
waited on two dead providers beside healthy backups. A route the provider answered 403, 404 or 410
for, and that is still blocked for it, counts as down too: those blocks do not climb the ladder.

The Worker records, per job, each route that has had its turn and why. The job fails only when no
eligible route is left.

| Failure on a route | Counts as that route's turn |
|---|---|
| Size refusal, output cut-off, content policy, request defect | after 1 |
| Invalid or empty structured reply (including a rejected result) | after 1 |
| Response timeout | after 2, and only once every other eligible route has had a first try |
| Server error (5xx) | after 3 on that route |
| Capacity, rate limit, gateway limit, payment, route unavailable | never; the job waits |
| Before the send: the request cannot be built for this route | after 1 (no route health penalty) |
| Before the send: the route's key or setting is missing | never; the route stands down and the job waits |

A payload that cannot be read from storage says nothing about any route: the job is retried up to
ten times. A payload that is missing fails the job at once. (Decided by the maintainer 2026-12-30.)

A content block also splits a packet of more than one item, since one item's words refuse all of
it. A judge question the anchor still refuses on its own moves to the next independent anchor
(maintainer decision 2026-12-26). About 25 poison questions explained nearly all of the 309
Gemini-refused packets seen 2026-12-24 to 26.

Server errors are limited (three per route, decided by the maintainer 2026-12-25) so that a job which
always draws one cannot loop for ever. Waiting never fails a job: there is no age limit, because it could end a job that no route has
tried. Long waits are reported by the Worker health report (`llm-worker-health-report.yml`), which
lists queued age and healthy routes by lane, for a maintainer to act on.

Where today's Worker breaks the rule (`coordinator.js`, 2026-12-25):

| Path | Today |
|---|---|
| Server error (5xx) | Fails after `MAX_5XX_RETRIES` (1), whatever routes are left. |
| Output cut-off | One retry for a single-model job; a shared count of 8 otherwise. |
| Invalid or empty reply, gateway limit | A shared count of 8; the route is not excluded, so it can be retried in place of an untried one. |
| Request defect | Fails on the first route. |
| Claim-time `unadmissible` | Applies learned limits, so a job can fail on routes that never tried it. |

Already correct: timeouts and size refusals move through the remaining routes. `route_stranded`
(every eligible route blocked for a long time) keeps its alarm but must not trigger a split.

### 4.2 Split on failure (all lanes)

Once every eligible route has had its turn:

| Reasons recorded across the routes | Action |
|---|---|
| Any size refusal, timeout, output cut-off or invalid reply | split |
| Content policy | split, when the packet holds more than one item (2026-12-26) |
| Only request defects | fail to the producer as today |

One item's words can get a whole packet refused: on 2026-12-24 to 26 about 25 questions explained
309 refused Gemini Decision packets out of 1,443.

Halves are new recipes that name their parent, and start with no route history. The parent is
marked superseded and does not spend their retry budget. Depth limit 3. A single item that still
fails is parked and reported, never dropped. Lanes without a split function add one and, where
replies must be joined, a merge.

### 4.3 Keep the good answers

Where a reply is a list of answers keyed by item, one bad answer must not discard the rest. Today
`ChatJudgeBackend.parse` returns nothing if the reply fails validation, and the structured-output
check before it rejects the whole reply.

- Validate each item. Accept the valid ones, and re-plan only the missing or invalid ones.
- Re-planned items try a route that has not answered them badly before going back to one that has.
  An item that fails on every eligible route is parked and reported.
- Split (§4.2) applies only when nothing in the reply is usable.
- Both validation layers change. Lanes whose reply is one indivisible object are unaffected.
- Cut-off replies come second: the Worker does not store them today.
- Built (#3530, #3553): a judge reply now keeps every answer that passes its own check. §9 holds
  what is left.
- Built early (2026-12-26): repeated ids. Judge replies that loop (10 of 87 sampled sibling
  replies) now keep their agreeing answers instead of failing the reply's unique-id check.

### 4.4 Packet ledger

One record per packet, written payload-free to `llm_packing/`, one object per poll.

- At submit: lane, model pool, rung, item count, estimated input tokens, output reserve, recipe,
  parent recipe, split depth.
- At collect: result, terminal reason, attempts, route, input and output tokens, valid items,
  busy time, timeouts per route.

Worker change: `jobs:poll-batch` returns `response_timeout_routes` and a new per-job `busy_ms`,
written in the update that already touches the row, so it adds no row writes. Without it, a
timeout followed by a successful failover looks free.

### 4.5 Rungs

A rung is a pair (maximum items, maximum input tokens). Each lane has a ladder with steps of about
1.4x. Bounds:

- never above the Worker's pack ceiling or a route's provider limit;
- item count is not capped for quality: the maintainer has never seen the number of questions
  affect it;
- current constants are the starting rung.

The tuner chooses per (lane, model pool). About 80% of new work uses the best rung and 10% each the
neighbors, assigned by a hash of the work unit. Arms run at the same time, so a slow provider day
affects all of them alike.

**A work unit keeps its first rung until it completes or splits.** Packet shape is part of some
recipes, so re-packing pending or finished work would submit it again. Each lane must show that a
rung change does not do this before it is enabled.

### 4.6 Score

For each route that served a rung:

    calls/day = min(rpd, rpm * 1440, concurrency * 86400 / mean busy seconds, tpd / mean tokens)
    items/day = calls/day * mean valid items per packet

Failed attempts add requests, time and tokens, and no items. Shared account or provider limits cap
the routes that share them. The pool score is the sum over its routes. This finds whichever
resource binds without being told. With no backlog, the same ratio (cost per valid item) still
applies. If the Worker's row or request budget nears its stop, packet count is charged against it
too.

### 4.7 Moves

- Recent data counts more (half-life 3 days).
- Move one step when a neighbor scores at least 10% better with at least 50 packets on each.
- Fast step down: more than 30% size-related failures in the last 20 packets.
- Too few samples: keep the current rung. Low-volume lanes may stay at their defaults for good.

### 4.8 Per route

One packet may run on any route in its pool, so the packer sizes for the pool. The ledger also
shows each route's success by rung. A route that keeps failing a rung that others complete gets a
per-lane size preference, and the Worker tries it last for larger packets. It stays eligible
(§4.1). The preference expires after 7 days.

### 4.9 Failure of the tuner

A missing, stale or invalid rung table means today's constants. `CITYPODS_ADAPTIVE_PACKING=0`
disables it. Output caps stay fixed runaway guards and are not tuned.

## 5. Phases

Each ships and is useful alone.

1. **Outcome record** (§4.4), **every eligible route first** (§4.1), **split on failure** (§4.2).
   Planned in §8.
2. **Keep the good answers** (§4.3), judge lanes first.
3. **Report** on the record: success rate, time and items by lane, route and size.
4. **Controlled sizes** on `judge:sibling` (most volume), all three rungs, no automatic moves.
   Answers whether smaller or larger wins.
5. **Tuner** for `judge:sibling`, then one lane at a time.
6. **Per-route preferences** (§4.8), only if the record shows routes that differ.

## 6. Acceptance

- No job fails while an eligible route has not had its turn. Worker tests cover every failure
  class.
- A packet that fails for a size-related reason is split or parked with a report; none is
  `exhausted` with no successor.
- A rung change resubmits no finished or pending work.
- For each enabled lane, valid items per day per unit of the binding resource is no worse than the
  fixed baseline, run alongside it for two weeks.
- Adding a packing lane needs a registry entry, a split function and tests, with no tuner change.

## 7. Open questions

- Does reply size follow item count, per lane? (Phase 4.)
- Do bad-format replies fall with smaller packets? (Phases 1 to 3.)
- Why NVIDIA slots look about a third busy in gateway logs while work is queued. If slots sit
  idle, claim pacing limits throughput more than packet size does.

## 8. L3 plan: Phase 1

Three pull requests, in this order. Line numbers are from `main` at `4366abbe`.

### 8.1 PR 1: outcome record (built, #3513)

Landed first, so the effect of PRs 2 and 3 can be measured.

| File | Change |
|---|---|
| `workers/llm-dispatch-v2/src/coordinator.js` | `jobs.busy_ms`, added up in the job update `completeBatch` already makes. `pollBatch` returns, for settled jobs, purpose, token estimates, busy time, timeouts per route and routes refused for size. |
| `citypods/compute/llm_packing.py` | Builds rows and writes one object per poll, under `llm_packing/<utc day>/`. |
| Packers | `inputs["packet"]`: `items`, later `parent_recipe` and `split_depth`. |
| `citypods/compute/llm_deferred.py` | The pending record keeps `packet` across re-writes. |
| `citypods/compute/llm.py` | Stores `packet` at submit; writes rows at the end of a batch poll, which covers the sweep and inline collection. |

The prefix is outside `state/` because the durable-state cleanup deletes `state/` objects a full run
has no local copy of. Rows carry no prompts or replies; readers de-duplicate by job id. Valid items
per packet need each lane's own validation and come with Phase 2. Audit remedy is one evidence set
per call and reports no item count. Deleting old rows comes with the Phase 3 report.

### 8.2 PR 2: every eligible route first (built)

All in `workers/llm-dispatch-v2/src`. As built: claim-time failures keep `unadmissible` when only
size refusals are recorded, because producers re-plan on that reason today; `max_tokens` and quota
rules are unchanged; `MAX_SINGLE_MODEL_OUTPUT_BUDGET_RETRIES` is gone; a second request defect on
one job does not move another route's health ladder. Until PR 3, `split_required` is an ordinary
producer failure, so **merge PR 3 before or with this one**: a single-route lane now fails after one
invalid reply instead of retrying eight times.

| Where | Change |
|---|---|
| `coordinator.js` columns | `route_turns` JSON: per route, counts of `invalid`, `defect`, `server_error`. Size and timeout turns keep their columns. A third `server_error` on a route uses its turn. |
| `routes.js` `routesEligibleFor` | Exclude routes whose turn is used (§4.1). Hide a route with one timeout while another eligible route has had no try, judged on the full catalog, not the pause-filtered one. |
| `routes.js` `modelsForJob` | Backup models start when every primary route has had its turn, for any reason. |
| `coordinator.js` `completeBatch` (~9375) | Requeue while an eligible route remains. Remove the `MAX_5XX_RETRIES`, single-model output-cut and shared upstream-count fail paths for eligibility classes. |
| `coordinator.js` `rejectResult` (~10854) | Record `invalid` against the route that answered. |
| `coordinator.js` `_exceedsEveryLiveCeiling` (~2314) and unroutable sweep | Fail `unadmissible` only on configured limits. If learned ceilings block every eligible route, ignore them for that job, so each gets a real try. |
| `coordinator.js` terminal reasons (~7087, ~8788, ~9975) | When turns run out: `split_required` if any turn was size, timeout, cut-off or invalid; otherwise today's reason. Quota and tag-quota reasons are unchanged. |
| `route_health.js` caller | A job's second and later request defect does not advance a route's defect ladder, so one bad job cannot cool healthy routes. |

Deploy after PR 3's reader (`split_required` recognised in `llm.py`). An older producer would treat
it as an ordinary failure, which is safe but wastes a retry.

Tests (`coordinator.test.js`, `dispatch.test.js`): for each failure class, a job with three eligible
routes reaches all three before failing; paused, cooling and out-of-quota routes hold the job; a
backup model is tried; second timeouts wait for first tries; learned ceilings never fail a job
untried; a single-route job still ends; one defective job leaves route health unchanged.

### 8.3 PR 3: split on failure (built)

A marker records `split_required: true`; `needs_split()` is true for that or `unadmissible`. A lane
that can still make a packet smaller declares `inputs["packet"]["splittable"]`, and
`terminal_failure_retry_allowed` then refuses the unchanged recipe, so the lane's refusal handler
splits it. A packet that cannot shrink is retried as before. The parent's failures never count
against the children.

| Lane | How it splits | Stops at |
|---|---|---|
| `tags.py` | `split_unadmissible_tag_request` halves chapters, then one chapter's segments | 3 generations, or one segment |
| Moments, unsplit (`stages.py`) | Forced into time-window parts at 60% of the failed size, with `CITYPODS_MOMENTS_SPLIT` on | Too few segments |
| Moments, split part | `resplit_window` halves it | Depth 3 or the segment floor |
| Locator | `plan_split` cuts the part budget to 70% | One unit, a part budget of 20k tokens, or no smaller cut |
| Judges | Each question of the failed packet keeps `pack_cap` (half the items) in the ledger; packing honors it | One item |

**Not splitting yet:** `chapter-titles` (agenda and transcript) and the audit remedy. No split
function exists for them; a failed packet still moves to other routes and retries under the old
rules. Splits are not yet listed in the outcome record (no `parent_recipe` or `split_depth`).

Old failures were released once on 2026-12-26 (684 markers); the script and workflow were then
removed.

### 8.4 Acceptance for Phase 1

- Worker tests cover every failure class in §4.1.
- Each §3 lane either splits or is listed here as not yet splitting.
- After one week live: the record accounts for every terminal job, no job failed with an untried
  eligible route, and timeouts per completed packet are reported by lane and route.

#### One-week check (run 2027-01-02, about 15:00 UTC)

Window: 2026-12-26 to 2027-01-02. Read-only: the packet record, the Worker's terminal feed,
`jobs:poll-batch` and `stats`, AI Gateway logs, and a few B2 failure markers. **Result: not
passed.** This replaces the "passed" recorded earlier the same day (review/79 row 6).

| Item | Result |
|---|---|
| Worker tests cover every §4.1 class | **Pass.** 964 of 964 Worker tests pass on `7a7d26bc6` |
| Each §3 lane splits or is listed | **Pass.** Tags, moments, locator and judges split; titles and the audit remedy are listed in §8.3 |
| The record accounts for every terminal job | **Fail.** 9 terminal jobs have no row |
| No job failed with an untried eligible route | **Fail.** 102 jobs on 2026-12-30; none found since #3854 |
| Timeouts per completed packet are reported | **Pass.** Tables below |

**Record coverage.** 31,506 jobs have a row (31,771 rows, 265 repeats; first row 2026-12-26
05:56). Two checks for jobs without one:

- Terminal feed: 179 jobs the Worker still holds from the window; 11 have no row, 8 of them
  finished before the first row.
- Gateway logs: 28,902 job ids (logs name the job from 2026-12-26 15:34).
- Together, after the record started: 9 missing. Six `chapter-agenda` (2026-12-27: `1228ea8d`,
  `e71d28d0`, `f157d629`, `f9989c8a`, `f9ff43ae`, `fa281bee`), two `interactive-classify`
  (2026-12-26: `412a1ffa`, `b50939b7`) and one `r6-moments` (2026-12-29: `7afd88df`). Cause not
  found.
- Cannot be checked: a job that never called a provider and has since been deleted.
- For 2027-01-02 the Worker counted 12 failed and the record has 12.

The record holds the collection time, not the finish time, and not the routes a job tried, so the
next table needed gateway logs.

**Failed jobs (387).**

| Jobs | What | Verdict |
|---|---|---|
| 206 | `judge:anchor` content blocks, 2 attempts (both Decision keys) | No breach |
| 102 | `judge:anchor`, 2026-12-30, 0 attempts | **Breach, after #3696** |
| 3 | `chapter-locator` `unadmissible`: `53b0e0eb`, `ed3fb30c`, `1a5e0267`, 2026-12-27 12:49 to 14:55 | **Breach, before #3696** (which fixed it) |
| 58 | `judge:anchor` request defects, 2026-12-26: 50 tried both keys, 8 collected before the every-route deploy (06:03) | No breach |
| 2 | Same, `af91f36e`, `ca66eb22`: 1 attempt, collected 06:57 | Cannot date |
| 3 | `0c1892eb`, `57446b61`, `0a9eb261`: old Worker code (before 06:03 on 2026-12-26) | Before Phase 1 |
| 9 | `chapter-titles` `split_required`: two timeouts on MiniMax, the only model the job named | No breach |
| 3 | `5ebaf5b7` (moments, larger than any Gemini minute quota), `ef7511e4` (Decision, larger than the minute quota), `b3b8373a` (Qwen, one route) | No breach |
| 1 | `df88df66`, 2027-01-02: payload unreadable ten times, no route tried | Allowed by §4.1 |

The 102: a resubmitted deferred packet lost its request shape, the Worker could not build it, and
a failure before the send ended the job on the first try (review/79 rows 32 and 36). Fixed by
#3839 (merged 2026-12-30 17:26) and #3854 (23:16). Job id prefixes:

```text
032cea00 03d3817d 058f74f3 074b3387 08f7b904 09ed6134 0d4bfa09 11403e6a 1ae8fd97 1ba1d6c2
1c67a12d 1ee9abe6 238f357f 24074e2e 29d700f6 2b9041ab 2c6e2bfc 2c7d64a5 2dccfddf 31b4bdf5
3d464ba5 3eb7519c 408e4f35 4105aed6 43ca9f56 444b6821 46bc88bf 46e52aa3 48644e6a 4a1d61fc
4c48f89f 4d446d65 4d7c4309 4f13adef 5296f61b 534c3e1b 536998fb 53cd8632 55b0664f 574fae7d
60617265 6a61777a 6aed811d 6aef9673 7d0c81f6 827eaed4 85f75b3a 86b9c92f 8945ef99 8cf335ee
9421aefe 973efc5c 9881ed78 98bf3814 9f8d00ae a10b232d a13a6766 a16a21e7 a32d15e3 a8a12acf
a8a28be9 acbd149c aed30ad3 af446cb8 b187ecde b418a37b b49241ea b4ecfe0b b9762f9e bc48ede2
c3702ed9 c75c33b7 c7c7a633 c807886b c819d48e c8e3c8c1 cbd42f0d cc8c2bb2 cc8d88e5 ce38207b
d23344f7 d6803acd d88152be da0985a2 db75f9d4 dd3ac359 dedba102 e6557be1 e6c1b323 eb3da8a3
ecd7f3f2 ed6c2b48 f2bcd454 f602d8f6 f7a4f58e f7cba89e f85f4df9 f8c7817a fa5d115e fba74307
fc05fe52 fe6c9c80
```

**Not counted above, for the maintainer.** 444 jobs (168 since #3696) ended `invalid`: the
producer's schema check rejected a reply the Worker had accepted, and that job went to no other
route. Only the streamed-reply check sends a reply back (`jobs:reject-result`). §4.1 says a
rejected result uses one route's turn; whether it covers these is a decision.

**Response timeouts per completed packet** (timeouts on any finished job, over completed packets):

| Lane | Timeouts | Completed | Per packet |
|---|---|---|---|
| `judge:adjudicator` | 94 | 2,381 | 0.039 |
| `chapter-locator` | 84 | 2,792 | 0.030 |
| `chapter-titles` | 63 | 2,671 | 0.024 |
| `chapter-agenda` | 28 | 1,401 | 0.020 |
| `judge:sibling` | 90 | 7,055 | 0.013 |
| `r6-moments` | 52 | 5,394 | 0.010 |
| `remedy:p3` | 6 | 1,098 | 0.005 |
| `judge:anchor`, `interactive-classify` | 0 | 7,883 | 0 |
| **All** | **417** | **30,675** | **0.014** |

By route (timeouts / completed packets on that route; routes with none are left out):

| Lane | Routes |
|---|---|
| `judge:adjudicator` | `orcarouter_zai_glm_5_3_flash_free` 36/643, `nvidia_z_ai_glm_5_3_flash` 20/274, `beatapi_glm_5_3_flash_free` 18/392, `beatapi_secondary_glm_5_3_flash_free` 15/301, `beatapi_deepseek_v4_1_flash_free` 3/343, `beatapi_secondary_deepseek_v4_1_flash_free` 2/168 |
| `chapter-locator` | `nvidia_minimaxai_minimax_m3_1_flash` 43/0, `nvidia_moonshotai_kimi_k3_1_pro` 23/0, `beatapi_secondary_deepseek_v4_1_flash_free` 10/330, `beatapi_deepseek_v4_1_flash_free` 6/485, `beatapi_secondary_kimi_k3_2_flash_free` 1/284, `beatapi_kimi_k3_2_flash_free` 1/335 |
| `chapter-titles` | `nvidia_z_ai_glm_5_3_flash` 32/420, `nvidia_minimaxai_minimax_m3_1_flash` 20/0, `beatapi_glm_5_3_flash_free` 6/390, `beatapi_secondary_glm_5_3_flash_free` 3/315, `orcarouter_zai_glm_5_3_flash_free` 2/877 |
| `chapter-agenda` | `gemini_3_1_flash_lite_primary` 16/684, `gemini_3_1_flash_lite_secondary` 12/708 |
| `judge:sibling` | `nvidia_nemotron_3_5_super_vl_120b_a12b_free` 86/4,230, `kilo_nemotron_3_5_super_vl_free` 2/853, `openrouter_nvidia_nemotron_3_5_super_vl_free` 2/1,615 |
| `r6-moments` | `orcarouter_zai_glm_5_3_flash_free` 18/337, `beatapi_secondary_glm_5_3_flash_free` 11/146, `beatapi_glm_5_3_flash_free` 9/189, `gemini_3_8_flash_secondary` 4/21, `gemini_3_8_flash_primary` 4/24, `gemini_3_6_flash_secondary` 3/45, `beatapi_deepseek_v4_1_flash_free` 2/129, `beatapi_secondary_deepseek_v4_1_flash_free` 1/36 |
| `remedy:p3` | `beatapi_deepseek_v4_1_flash_free` 3/184, `beatapi_secondary_deepseek_v4_1_flash_free` 2/114, `beatapi_glm_5_3_flash_free` 1/167 |

### 8.5 Do not modify

Output caps and `MAX_ROUTE_OUTPUT_TOKENS`, route pacing and quota accounting, response deadlines,
the stream hop, decision-batch retries, recipe hashing for work that is not split, ASR and GPU
dispatch.

## 9. L3 plan: Phase 2

### 9.1 What was measured

AI Gateway request and reply bodies, joined to the outcome record by `job_id`, 2026-12-26 05:56 to
2026-12-27 01:25 UTC. Replies were re-checked with the validator on `main`. "After" means after
#3553 merged (2026-12-26 20:12 UTC). Stored `results/` objects could not be used: they are removed
after collection.

**Rejected replies are now rare.** Judge sibling jobs ending invalid: 38 of 405 before, 3 of 203
after. After #3553, 4 of 196 logged sibling replies were rejected whole (96 questions) and none held
a usable answer, so per-answer keeping has nothing left to save there.

**The loss is inside accepted replies.** After #3553, sibling replies answered 2,945 of 4,254
questions (69%). Of 4,158 questions in accepted replies, 864 were answered and then dropped by
their own kind's check, and 293 were absent.

**Cause: the wrong value field.** 836 of the dropped answers are `choose` (636) or `grade` (188)
questions, or close variants, answered with `verdict`. Nemotron 3.5 Super, share with the right
field:

| Kind | Before #3553 (`anyOf` schema) | After (flat schema) |
|---|---|---|
| validate | 3,378 of 3,697 | 1,774 of 1,944 |
| gate | 215 of 232 | 256 of 268 |
| grade | 144 of 162 | 17 of 237 |
| choose | 0 of 1,056 | 1 of 720 |

The flat schema leaves `verdict`, `level` and `choice` all optional, and the model fills `verdict`
for every kind, although each item already says `answer_with`. #3553 did not fix `choose` in
production and broke `grade`, which worked before. Its test sent one captured packet to NVIDIA
directly; production replies do not match it, and why is not known.

A dropped question is asked again with the same model and schema: 199 of 978 `choose` and `grade`
questions were already asked twice in this window.

### 9.2 PR 1: a schema that cannot take the wrong field (urgent)

Candidates, tried in this order. Each avoids `anyOf`.

| # | Schema | Cost |
|---|---|---|
| A | One array per field (`verdicts`, `levels`, `choices`), each item requiring its own field. A packet's schema and prompt name only the arrays its kinds need | Same packing; new parser |
| B | One required string field `answer` ("yes", "no", "2", "B") for every kind | Same packing; the schema cannot check the value against the kind |
| C | One kind per packet, that kind's field required | More packets against the same daily quota |

**Gate before merging.** On at least three captured packets holding all four kinds, sent through
the gateway to the NVIDIA and Kilo routes as the Worker sends them (same `response_format` and
`stream`): at least 95% of each kind answered with the right field, and reply tokens per answered
question no more than 20% above today's. Take the first candidate that passes.

- The new shape is a new contract version. Old versions stay readable for replies in flight.
- A request revision re-sends every unanswered packet. Before deploying, count queued judge jobs
  and check that the old ones are cancelled or allowed to drain (review/79 §4 row 15).
- The adjudicator shares the schema and takes the same change.
- Acceptance: 24 hours after deploy, the §9.1 table re-run shows at least 95% on every kind.

**Gate result (#3663, candidate A).** Three captured packets on the NVIDIA and Kilo routes:
every question answered (25 of 25 each), against no `grade` or `choose` with the old schema, at
about 750 reply tokens per answered question against 1,275. Qwen on Groq (five packets): 26 of 27.
GLM adjudicator on BeatAPI: 17 of 18. Not verified: OrcaRouter (rate limited) and NVIDIA's GLM
route, where the old and new formats both timed out at 720 s.

**Status: built, measured 2026-12-28, short of the 95% target.** Gateway request and reply
bodies, `judge:sibling` and `judge:adjudicator`, 2026-12-27 03:45 to 2026-12-28 04:00 UTC: 950
requests, 846 in the new format (831 replies) and 104 in the old one (jobs queued before the merge).
"Right" means the right field in the right list, passing the parser on `main`, out of every question
asked in a reply received (rejected and empty replies count as unanswered). Before is the §9.1
"after #3553" column.

| Model (questions) | validate | gate | grade | choose |
|---|---|---|---|---|
| Nemotron, before | 91.3% | 95.5% | 7.2% | 0.1% |
| Nemotron, after (12,076 / 1,496 / 1,473 / 1,432) | 94.9% | 96.7% | 94.0% | 92.1% |
| Qwen on Groq, after (9 / 4 / 20 / 0) | 100% | 100% | 100% | none asked |
| GLM adjudicator, after (1,692 / 35 / 262 / 186) | 95.6% | 82.9% | 72.9% | 97.8% |
| DeepSeek adjudicator, after (64 / 6 / 51 / 72) | 92.2% | 83.3% | 92.2% | 86.1% |

- **The wrong field is fixed for Nemotron:** no answer in the wrong list alone. About 0.1% of
  questions were answered in two lists, and are dropped.
- **What is left for Nemotron is ids.** 634 asked ids were absent from parsed replies, and 467
  reply ids matched no question: 320 were the subject id without its question and tier, 114 had
  dropped `subj-`. 19 replies hold 430 of the absent ids. The same happened before (387 absent in
  277 replies).
- **GLM on NVIDIA writes `grade` answers in `choices`:** 53.9% right on that route (152 asked), 32
  of them as a digit in range, 18 as a letter. GLM on BeatAPI and OrcaRouter: 98.4% and 100%.
- **NVIDIA GLM does complete new-format calls:** 57 of 58 returned a reply, 53 usable.
- Rejected whole: Nemotron 7 (all three lists empty), GLM 2. Empty: Nemotron 1, GLM 2 (all 4,096
  output tokens spent on reasoning), DeepSeek 1 (content filter).
- Reply tokens per answered question, Nemotron: 682, against 1,005 by the same method from
  2026-12-26 20:12 to the merge.

**Follow-up (maintainer, 2026-12-28): three changes, request revision 6, `judge-answers-v5`.**

1. Items are numbered `q1`, `q2` in the packet's order, and the order is part of the packet's
   identity.
2. The lists are `checks`, `grades` and `picks`. The request is serialized with sorted keys, so
   NVIDIA was sent `choices` first and wrote its lists in that order; GLM put grades there. In the
   same window BeatAPI and OrcaRouter wrote `verdicts` first and scored 98% to 100% on `grade`.
   The new names sort in the order yes/no, grade, choose.
3. For requests already sent, a shortened id counts when only one question in the packet with that
   value field can be meant.

**Replays** (2026-12-28, captured packets through the gateway, numbering and new names together,
`purpose: schema-test`). GLM replays were streamed, because non-streamed calls from outside the
Worker ended in a gateway 504 after about 300 s; production does not stream.

| Model (replies) | validate | gate | grade | choose |
|---|---|---|---|---|
| GLM on NVIDIA (3 packets whose grades had all been lost) | 28/29 | 4/5 | 16/16 | 10/10 |
| Nemotron, NVIDIA and Kilo (10 replies) | 119/120 | 43/54 | 49/50 | 20/20 |

Nemotron: about 674 reply tokens per answered question, against 682 before. All 11 missed `gate`
questions are in two replies that listed no `gate` item at all. Both packets answered every `gate`
question when sent again, production had skipped all of one packet's `gate` items under the old
request, and the old request answered all of them on a resend. So the omission comes and goes. The
§9.2 gate of 95% per kind is therefore **not shown for `gate`** on this sample, which was weighted
towards packets that had failed. A dropped question is asked again. Re-measure 24 hours after
deploy.

**Re-measured 2026-12-29, after #3732: `validate` and `choose` pass; `gate` and `grade` do not.**
Gateway logs for `judge:sibling` and `judge:adjudicator`, 2026-12-28 06:30 to 2026-12-29 07:00 UTC,
parsed with the code on `main`: 865 calls, of which 809 new-format replies, 45 old-format requests
(28 Qwen, 16 DeepSeek and 1 GLM adjudicator; some still arriving at the end of the window), 7
Decider adjudicator calls (a different format), 3 calls with no reply and 1 with no request log.

| Model, route (replies) | validate | gate | grade | choose |
|---|---|---|---|---|
| Nemotron, NVIDIA (459) | 9,864/9,904 (99.6%) | 527/605 (87.1%) | 394/426 (92.5%) | 68/68 |
| Nemotron, Kilo (155) | 3,262/3,283 (99.4%) | 196/222 (88.3%) | 147/160 (91.9%) | 32/32 |
| Nemotron, OpenRouter (162) | 3,347/3,382 (99.0%) | 221/240 (92.1%) | 172/176 (97.7%) | 12/14 |
| Qwen, Groq (21) | 29/31 | 2/3 | 27/27 | none asked |
| GLM adjudicator, NVIDIA (11) | 198/198 | 1/2 | 6/6 | 6/6 |
| GLM adjudicator, BeatAPI (1) | 2/20 | none asked | none asked | none asked |
| **All (809)** | **99.3%** | **88.3%** | **93.8%** | **98.3%** |

| Nemotron | validate | gate | grade | choose | reply tokens per answered question |
|---|---|---|---|---|---|
| After #3663 (above) | 94.9% | 96.7% | 94.0% | 92.1% | 682 |
| After #3732 | 99.4% | 88.5% | 93.6% | 98.2% | 583 |

- **Ids and list names are fixed.** No reply id was anything but a `q` number; one `q` number was
  not asked. No reply was rejected whole. One was empty (Nemotron on OpenRouter, all 10,228 output
  tokens spent on reasoning; the job completed on its next attempt).
- **`gate` is now mostly left out, and more often than before.** 17 of 293 Nemotron replies with
  `gate` items listed none of them (94 of the 123 missed answers); they stopped normally and
  answered the other kinds. Under the old request it was 9 of 357. By question, "unsafe or unfit
  to publish" fell from 96.5% to 86.2% and "does the summary editorialize" from 97.9% to 94.1%
  (the old-request window re-read, exact ids, right list). The change and the drop coincide; that
  #3732 caused it is not proven.
- **`grade` misses:** 34 questions absent (18 of them in three replies that answered everything else),
  12 answered `4` on a four-level question (levels 0 to 3), 2 in the empty reply, 1 in two lists.
  `4` also occurred before (15 of 1,379). Whether in-range grades are shifted by one is not known.
- **GLM on NVIDIA no longer puts grades in the wrong list** in this sample, which is only 6
  questions. The one BeatAPI reply, sent with no `response_format`, put 18 `validate` answers in
  `picks`.
- **Outcome records agree:** 1 of 877 sibling and 1 of 29 adjudicator jobs ended invalid, both
  old-format requests. Completed sibling rows with a count answered 18,722 of 18,953 items (98.8%).

**Proposed next step, not built (needs the maintainer).** A missed question is dropped and asked
again, so this costs quota rather than judgments; whether the re-asks succeed was not checked. To
close the gap, replay packets that lost all their `gate` items, one change at a time: a per-packet
schema with `minItems` equal to the items due in each list (the decoders may ignore it), and the old
list name `verdicts` against `checks`. For `grade`, numbering the listed levels in the prompt is a
separate test.

**Replay of the proposed changes (2026-12-29).** 54 packets from 2026-12-28 and 29 on which
Nemotron had listed no `gate` item or answered a level off the scale, each sent once in four forms
to the NVIDIA and Kilo routes (`purpose: schema-test`). All four forms replied on every packet.
These packets had failed before, so the shares are below normal traffic.

| Form | validate | gate | grade | choose | replies with no usable answer |
|---|---|---|---|---|---|
| Current request | 98.8% | 80.7% | 91.2% | 94.7% | 0 |
| Numbered grade levels | 97.4% | 88.1% | 93.8% | 100% | 0 |
| List `checks` renamed `verdicts` | 94.5% | 91.3% | 79.2% | 94.7% | 3 |
| Both | 93.3% | 89.1% | 86.5% | 89.5% | 3 |

- **Numbered grade levels ship** (`"0: …"`, `"1: …"`): no level off the scale (11 before). The
  higher `gate` share may be chance: one reply per packet and form, and numbering has no known way
  to affect `gate`.
- **The rename does not.** An earlier replay of 25 packets favoured it, but here it answered fewer
  `grade` and `validate` questions, and some replies stopped partway or returned every list empty.
- GLM on NVIDIA, 10 packets, current against numbered: `validate` 147/153 to 153/153, `grade` 24/24
  in both, `gate` 2/3 in both.
- **The request revision is unchanged:** the questions and their meaning are the same, so queued
  jobs are not sent again.
- `gate` stays short of 95%. A minimum list length helped in the 25-packet replay (91.3% against
  79.1%) and was not built.

**Minimum list lengths (2026-12-29, built).** The schema sent for a packet now gives each list
`minItems`, the number of its items answered there (`inputs["schema_min_items"]`). Replies are still
validated without it. Replayed with numbered levels, without and with the minimum
(`purpose: schema-test`; right field out of asked):

| Model, route (packets) | validate | gate | grade | choose |
|---|---|---|---|---|
| Nemotron, NVIDIA and Kilo (55) | 100% to 99.6% | 85.8% to 97.5% | 96.0% to 98.6% | 100% both |
| GLM, NVIDIA (12) | 175 to 165/179 | 6 to 12/13 | 36 to 33/36 | 10 to 8/10 |
| GLM, BeatAPI (10) | 139 to 156/158 | 1 to 0/2 | 16/16 both | 12/12 both |
| GLM, OrcaRouter (8) | 112/112 both | 2/2 both | 23/23 both | 18/18 both |
| DeepSeek, BeatAPI (13) | 218/218 both | 3/3 both | 10/10 both | 16/16 both |
| Qwen, Groq (6) | 23 to 24/26 | 0/3 both | none asked | none asked |

- Nemotron: replies listing no `gate` item fell from 6 to 1.
- GLM on NVIDIA's lower totals are one empty reply (all 20 items) among 12; the other 11 answered
  everything. That packet came back empty in 2 of 4 tries with the minimum and 0 of 4 without, so
  the decoder there does not enforce it and may sometimes give up. An empty reply is rejected and
  the job retried.
- Some replies met the minimum partly by repeating ids (GLM on NVIDIA, one reply with 11 repeats;
  Nemotron, 5 of 55). Identical repeats count once; conflicting ones are dropped.
- DeepSeek on OrcaRouter was not tested (rate limited). The Nemotron packets had all failed before,
  so normal traffic has less to gain.
- Acceptance: 24 hours after deploy, the §9.2 table re-run shows at least 95% on every kind.

**Re-measured 2026-12-31, after #3813 and #3826: `grade` fails on `judge:sibling`.** Gateway logs
for `judge:sibling` and `judge:adjudicator`, 2026-12-30 00:30 to 2026-12-31 06:50 UTC, parsed with
the code on `main`: 2,229 calls, of which 1,925 replies whose schema had `minItems`, 169 older
requests (156 replies and 13 failures; the last from a model other than Qwen at 13:56 on 12-30),
123 new requests with no reply, and 12 Decider calls (a different format). Scored as on 12-29.
Older requests are left out below.

| Model, route (replies) | validate | gate | grade | choose |
|---|---|---|---|---|
| Nemotron, NVIDIA (768) | 14,921/14,951 (99.8%) | 1,472/1,509 (97.5%) | 1,081/1,131 (95.6%) | 174/176 (98.9%) |
| Nemotron, Kilo (133) | 2,413/2,576 (93.7%) | 257/292 (88.0%) | 203/229 (88.6%) | 34/34 |
| Nemotron, OpenRouter (286) | 5,441/5,553 (98.0%) | 509/528 (96.4%) | 372/399 (93.2%) | 77/80 (96.3%) |
| Qwen, Groq (15) | 68/70 | none asked | none asked | none asked |
| **`judge:sibling` (1,202)** | **98.7%** | **96.1%** | **94.1%** | **98.3%** |
| GLM, NVIDIA (83) | 1,344/1,456 (92.3%) | 29/36 (80.6%) | 46/64 (71.9%) | 14/34 (41.2%) |
| GLM, BeatAPI (335) | 5,635/5,812 (97.0%) | 57/97 (58.8%) | 228/237 (96.2%) | 184/190 (96.8%) |
| GLM, OrcaRouter (125) | 2,166/2,166 | 33/34 | 68/68 | 64/64 |
| DeepSeek, BeatAPI (149) | 2,067/2,197 (94.1%) | 96/98 | 309/327 (94.5%) | 152/168 (90.5%) |
| DeepSeek, OrcaRouter (31) | 383/464 (82.5%) | 6/15 | 26/40 (65.0%) | 52/68 (76.5%) |
| **`judge:adjudicator` (723)** | **95.9%** | **78.9%** | **92.0%** | **88.9%** |
| **All (1,925)** | **97.7%** | **94.3%** | **93.5%** | **92.3%** |

| Nemotron | validate | gate | grade | choose | reply tokens per answered question |
|---|---|---|---|---|---|
| After #3732 (12-29) | 99.4% | 88.5% | 93.6% | 98.2% | 583 |
| After #3826 | 98.7% | 96.1% | 94.1% | 98.3% | 587 |

- **Timeouts inside a reply.** 12 Nemotron "replies" on Kilo and OpenRouter were HTTP 200 with
  only an error body (11 timeouts, 1 unavailable). They count as empty above. Without them
  `judge:sibling` is 99.6% / 97.0% / 94.96% / 99.0%, so `grade` still fails.
- **`gate` omission is largely fixed.** 6 of 634 Nemotron replies with `gate` items listed none
  (17 of 293 on 12-29). GLM on BeatAPI, sent the schema only in its prompt, still listed none in
  20 of 60.
- **No level off the scale** in any reply (12 on 12-29).
- **The minimum is now met by padding.** 63 of 1,175 Nemotron replies (5.4%) repeated ids, and they
  hold 243 of Nemotron's 246 missed answers in replies with content. 92 of those were answered in
  two lists and dropped; 69 are `grade` questions also written into `checks` (1 two-list `grade`
  miss on 12-29).
- **A parser change would likely pass `grade`.** Keeping the entry from the list the item's
  `answer_with` names would take `judge:sibling` `grade` from 94.1% to 98.1% and `gate` from 96.1%
  to 96.4%. Not built, and whether those kept answers are sound was not checked.
- **Empty and rejected adjudicator replies.** GLM on NVIDIA: 7 of 83 stopped at the 4,096 output
  limit with nothing usable (3 repeating ids, 2 ending in whitespace, 2 with no content); each job
  completed on a retry. DeepSeek: 12 replies rejected after long reasoning and 2 stopped by a
  content filter; older requests lost replies this way at a similar rate (7 of 79, against 14 of 180).
- **No provider refused the schema.** The one 400 was Groq's JSON mode failing on an older request.
- **Calls with no reply.** NVIDIA returned 520 after about 340 s on 73 Nemotron calls: 68 of 624
  on 12-30 and 5 of 224 on 12-31, against 14 of 510 on 12-29 before the merge. Cause not shown.
- **Packet size.** Nemotron misses do not grow with size up to 25 items (24 to 25: 99.3%
  answered). Nothing above 25 was sent. At 24 to 25 items the median call took 151 s and the 95th
  percentile 319 s, close to the 340 s at which NVIDIA's 520s came.
- **Outcome records.** Sibling: 0 of 1,188 new-format jobs invalid, 99.2% of items answered.
  Adjudicator: 14 of 709 invalid (12 DeepSeek, 2 GLM, each matching a rejected reply in the logs),
  98.7% answered. Older requests: 0 of 36 sibling and 6 of 118 adjudicator jobs invalid.

**Two-list answers checked 2026-12-31; the parser change merged in #3874.** 117 answers sat in
two lists with a usable entry in the `answer_with` list.

- All 17 `grade`, `validate` and `gate` ones read by hand were consistent with their reason. The
  other entry was usually a copy of the same reason with a made-up yes or no.
- 67 of 69 Nemotron `grade` ones quoted their own item (99% for single-list answers).
- 50 later `grade` answers from the same model to the same item were all within one level, 60%
  exact. Two different models match exactly 48% of the time on single-list answers.
- With the change, `judge:sibling` `grade` is 98.1% and `gate` 96.4% on the same replies, so all
  four kinds pass. Padding itself is not fixed.

This says the kept answers are as good as the model's other answers, not that they are correct.

**GLM writes the mirrored `choose` letter.** Both orders of a `choose` question are packed into one
packet. In adjudicator replies from 2026-12-24 to 12-31, 93 of 578 GLM answers had a reason quoting
a different option from the letter, and in 92 the letter is the one that quote has in the other
order (DeepSeek: 2 of 568). By route: BeatAPI 68 of 265, NVIDIA 19 of 106, OrcaRouter 6 of 192.
Where GLM's two letters disagreed, its two reasons still quoted the same option 84 times of 86. So
the two orders are not independent answers, and a slip shows as an unstable winner. In 3 pairs the
letters agreed while the reasons did not. It predates #3732 (12-27: 15 of 199). Not fixed; putting
the two orders in different packets is the candidate change.

### 9.3 PR 2: stop asking a question a model cannot answer

- `judging/ledger.py`: count, per `question|judge_model`, replies that were accepted but left the
  question unanswered, stored with the request revision.
- `judging/runner.py`: at 3, stop planning that question for that model and count it in the run
  summary. Never drop it silently.
- A new request revision resets the count, so a fix releases parked questions by itself.
- A rejected or failed packet does not count: §4.1 and §4.2 cover those.

### 9.4 PR 3: record answered items (built)

The outcome row has the packet's `items` but not how many were answered, so this regression was
invisible to it. Add `answered_items`: how many of the packet's items the validated reply answered,
set in `llm.py` when the row is written. Only reply ids that were asked (`q1` to `qN`, §9.2) count;
requests sent before items were numbered have no count. Until 2026-12-28 it was the length of the
`answers` list, which counted ids that were never asked. The daily session (review/79) reports answered share by lane and
model, and treats a drop of more than 10 points as a finding.

### 9.5 Not in Phase 2

- Sending a re-asked question to a different route: every Nemotron route fails alike, and each
  sibling lane is one model.
- Salvaging cut-off replies: none seen (`finish_reason` was never `length`).
- Moments (9 of 168 invalid after #3553) and locator (1 of 22): their replies are one object, not a
  list of independent answers.
- Seven of 22 adjudicator replies after #3553 were empty. Not investigated.

### 9.6 Do not modify

Packing sizes, verdict thresholds, prompts beyond naming the reply's arrays, the anchor's decision
format, and the ledger's existing judgments.

## 10. L3 plan: Phase 3 (report, #3768)

Goal: the most valid items from the free daily limits. The report says where items and requests
are lost, and whether the fix is operational or in our own prompts and code. It changes no packing
size, route or retry rule.

### 10.1 What the record shows today (2026-12-26 to 12-29, 17,756 rows)

- `judge:anchor`, `judge:sibling`, moments and the locator are the four largest lanes by rows.
- Only judge rows have `answered_items`, and `judge:anchor` has none. No lane records how many
  items passed its own validation.
- 71% of `judge:sibling` packets have exactly 25 items and the rest are leftovers, so this data
  cannot compare sizes. That needs Phase 4.
- A row names only the last route. Refusals on other routes are in `/v2/stats`, not the record.
- `topic-tags` had no rows.

### 10.2 Measures

A **valid item** is one the producer accepted and kept. Grouped by lane, route and size bucket
(1, 2-5, 6-15, 16-25, 26-50, 51+):

| Measure | Definition |
|---|---|
| Valid items per day | Sum of valid items. |
| Valid items per attempt | Valid items over the Worker's `attempts`, failed jobs included. The main measure: free limits are mostly request limits. |
| Valid share | Valid items over `items`, completed jobs only. |
| Completion | Completed over completed, invalid and failed. |
| Cost | Median and 90th percentile busy time; input and output tokens per valid item. |

Gateway logs stay the authority on provider calls; `attempts` is the Worker's count.

| Lane | Valid items come from |
|---|---|
| Judge sibling and adjudicator | Judgments recorded by `judging/runner.py` `_collect`. `answered_items` stays as the answered count. |
| `judge:anchor` | The same function. |
| Chapter titles (agenda and transcript) | `accepted` from `finalize_titles` and `finalize_transcript_titles`. Abstentions are counted separately. |
| Chapter locator | Anchors in the artifact from `finalize_locator_job`; 0 when it raises. |
| Tags | **Not checked per chapter.** A chapter may rightly get no tag, so a completed packet counts all its items and the report marks the lane "assumed". |
| Moments, agenda extraction, audit remedy | One item: completed counts 1. |

### 10.3 PR 1: record valid items (built)

The poll cannot know what a producer will accept, so the producer writes a second kind of row to
the same prefix:

```json
{"kind": "valid", "at": "...", "recipe_hash": "...", "parts": {"<part>": 3}, "abstained": {"<part>": 1}}
```

`part` is the question id for a judge and the episode uid for a bundled title job, so a recipe
collected over several passes adds up and a replay does not count twice. Readers take the union of
`parts` per `recipe_hash` (the later value wins) and attach it to that recipe's latest completed
job. A row with no `kind` is an outcome row.

| File | Change |
|---|---|
| `citypods/compute/llm_packing.py` | `ValidItems`; written with the existing `write_rows`. |
| `citypods/judging/runner.py` `_collect` | Collect accepted `(recipe_hash, qid)` pairs; write one object per pass. |
| `citypods/stages.py` chapter-title and locator finalize loops | Collect counts, including 0 for a rejected reply; write one object per pass. A transient failure writes nothing. |
| `tests/` | Each lane: accepted, partly rejected, fully rejected, replayed, and a storage write that fails without failing the run. |

No IDs, titles or reply text beyond the fields above.

### 10.4 PR 2: the report (built)

`scripts/llm_packing_report.py --day YYYY-MM-DD --days 7 --out DIR`: yesterday (UTC) beside the
7 days ending then. It de-duplicates by `job_id`, reads route refusals with the budget monitor's
`fetch_stats`, and writes `report.md` and `report.json`. A lane with no rows is listed as such.

Findings are split by who has to act. Both lists are ranked by valid items lost per day, then by
attempts wasted.

| Section | A finding goes here when | Typical action |
|---|---|---|
| **Route health** (operational) | One route is 20 points or more below the other routes of the same lane and size bucket in completion or valid share; or one route holds over half the lane's timeouts; or `/v2/stats` shows `own_tpm`, `provider_response_timeout` or `job_unroutable` for it. | Quota or rate setting, pause, another route (maintainer approval per review/79 §3). |
| **Prompt, processing and flow** (our code) | The loss is within 20 points across every route of the lane (two or more); or invalid and unanswered items, oversize or cut-off replies, more than 1.5 attempts per completed job, or packets mostly under half the lane's usual size. | Prompt, schema, parser, split or packing change. |
| **Cannot tell** | The lane has one route, or under 20 jobs on the routes being compared. | Read gateway logs before acting. |

Comparisons need 20 jobs on each side. The thresholds are constants in the script.

As built: a group with more than 10% of its jobs uncounted shows no valid-item figures, and loss
shares are taken over every item sent, so missing counts cannot read as total loss. The period
average covers the days a lane ran and was counted. The small-packet rule applies only to the judge
lanes, which fill packets from a queue; a `/v2/stats` refusal is listed from 5 a day.

| File | Change |
|---|---|
| `scripts/llm_packing_report.py` | New, as above. Read-only. |
| `scripts/llm_budget_monitor.py` | Appends a short section: the top three findings of each list. They count toward `has_findings`. If the record cannot be read, the section says so and the rest of the report is unchanged. |
| `.github/workflows/llm-reports.yml` | B2 credentials for the `budget` job only. |
| `review/79` §2 and §3 | The daily session runs the script (with `citypods-env`) in step 2 and works the two lists separately. No new report or issue. |
| `tests/` | Each rule on built rows, including one-route and small-sample cases, duplicates and an empty day. |

### 10.5 PR 3: delete records after 30 days (built)

A B2 lifecycle rule for this prefix would overlap the bucket-wide retention rule, which B2
rejects. Instead `scripts/llm_packing_prune.py` (dry run unless `--apply`) deletes objects whose
`llm_packing/<day>/` is more than 30 days old and refuses any other key. It runs as a step in
`.github/workflows/audio-gc.yml`. Deleted versions stay recoverable for the bucket's usual
window (30 days). The workflow is weekly, so a record can reach 37 days before it goes.

### 10.6 Acceptance

- After one week live, at least 95% of completed jobs in the judge, title and locator lanes have a
  valid row.
- The report's job totals match the record for the day, and every finding names its lane, size of
  loss and section.
- The budget issue shows the section; a storage failure leaves the budget report intact.
- No object older than 37 days remains under `llm_packing/`.

### 10.7 Do not modify

Packing sizes, routes, quotas, retry and requeue rules, the Worker, prompts, and lane validation
rules: Phase 3 only counts what they already decide.

## 11. L3 plan: Phase 4 (controlled sizes on `judge:sibling`, #3769)

Question: do smaller or larger sibling packets give more valid items per attempt than today's 25?
No automatic moves.

### 11.1 Arms

| Arm | Item limit (usual 25) | Token limit |
|---|---|---|
| `small` | 0.72 (18) | usual |
| `base` | 1.0 (25) | usual |
| `large` | 1.4 (35) | up to 1.4 times, never above the Worker's safe pack ceiling |

Items are what bind today (71% of packets hold exactly 25), so the arms scale the item limit. A
small arm keeps the token limit: cutting it would turn a large single item into an oversize one.

A work unit's arm is a hash of the judge model and the meeting, so a later pass or a retry gets the
same one. Each arm takes a third, not §4.5's 80/10/10: nothing is chosen yet, and equal arms answer
sooner. Packets are sent in order of their first item, so no arm is sent ahead as a block; under a
tight run cap a packet's older items can still go before another arm's newer one. A rung change
submits nothing twice: waiting and judged questions are never re-planned, whatever their packet's size.

Cost: each arm packs on its own, so a pass can end with up to two more part-filled packets per
model than today.

### 11.2 Built

`judging/packing.py` `pack_arms`; `Packet.rung`, sent as `packet.rung` and kept in the packet
record; `judging.sibling_size_arms` in `config/site_config.yml`, **off**; a "Size arms" table in
`scripts/llm_packing_report.py`. `CITYPODS_ADAPTIVE_PACKING=0` or a bad value packs as before.

### 11.3 Turning it on

Set `enabled: true` after the Phase 1 one-week check (§8.4) and the judge re-measure (§9) pass,
and once the report shows valid items for `judge:sibling`.

### 11.4 Reading the result

After at least 100 packets per arm: an arm wins if its valid items per attempt are 10% or more
above `base` and its completion is no worse by more than 2 points. Otherwise 25 stays. Compare
items per packet too: an arm that did not fill to its limit has not been tested.

