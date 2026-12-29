# 58 — LLM pipeline throughput balance

Status: **L3 — implemented and deployed** (WP1a to WP6b, WP8, WP8a, WP9 on 2026-11-13; WP7 in #2690 on
2026-11-14; the stale-recipe locator backfill was dropped, §12.3). Originally measured and proposed
2026-11-11.
Evidence: [`evidence/2026-11-11-llm-pipeline-throughput.md`](evidence/2026-11-11-llm-pipeline-throughput.md)
(queries, sources, data limits, pause log). Window: 2026-11-04 03:31Z to 2026-11-11 03:31Z unless
stated. Production was read only; no pause or resume was issued.

### Locator backup decision (2026-11-21)

The maintainer approved replacing the one-model queue accounting with conservative pooled
accounting so a size-selected primary can fall back to eligible alternatives or Kimi K3.1 Pro
after repeated failures or when its routes are excluded. DeepSeek is not a backup above its
76,000-token safe input band. The reservation rises from
four to six ingress units per job; the compiler redistributes the fixed account budget. This
trades some queue capacity for recovery and preserves existing size bands. The queued output
reservation is 6,144, Kimi's configured route limit; `route_max` still dispatches each route at
its own limit. Actual usage can exceed the initial reservation until settlement, so transient
token pacing is less conservative than with a 20,000-token reservation. A 26-item long-meeting
MiniMax probe used 1,196 completion tokens and finished at
that cap; Kimi's matching probe timed out. Neither proves quality or output sufficiency across
the catalog. See `evals/chapter-locator/manual-review-v2/README.md` for the evidence and limits.
Existing completed artifacts remain reusable; pending jobs keep the old policy until re-planned
or re-enqueued, and the changed policy fingerprint reopens retry-exhausted work.

### Kimi K3.1 Pro replaced by K3.2 Flash (2026-12-27)

K3.1 Pro stopped answering on NVIDIA. Its route is removed and `moonshotai/kimi-k3.1-pro` is now an
alias of `kimi-k3.2-flash` (BeatAPI, both accounts), so the locator lane list and recipe models are
unchanged. K3.2 Flash scored 90.8% item and time within 60 s over 36 meetings
(`evals/chapter-locator/results/2026-12-27-kimi-k32-flash.json`). It ignores a `json_schema`
response format, so its routes use `json_object`.

### Reflection locator backup (2026-12-26)

Reflection Beam Contributor joins the chapter-locator lane as a free Kilo route
(`kilo_reflection_beam_contributor`) with `json_object` structured output and a 20,000-token output
limit. It qualified on the 12-meeting long-context cohort with 11/12 valid responses, 82.8% timing
recall on the full cohort (85.0% valid-only), and 87.0% joint item-plus-timing recall on the full
cohort (89.5% valid-only). Backups now activate after 2 failed attempts instead of 12, so a failing
primary or pooled Nemotron Ultra hands over sooner. The lane repeats all five models in `models`
and `backup_models`; reservation rises from seven to eight ingress units per job, and the compiler
redistributes the fixed account budget. Existing completed artifacts remain reusable; the changed
policy fingerprint reopens retry-exhausted work.

## 1. Summary

The dispatcher is the binding stage, and it is bound by how it holds slots, not by any quota.

Of every in-flight slot-second the Worker held in the 7-day window (7.06M; mean 11.7 of 20 slots):

| Use of a held slot | Slot-seconds | Share |
|---|---:|---:|
| A call that returned an accepted 200 | 925,761 | 13% |
| A call that failed | 2,064,859 | 29% |
| … of which ran to the 720 s response timeout | 1,527,844 | 22% |
| Nothing: the call had ended, the slot waited for the bundle's slowest call | 4,066,819 | 58% |

Measured against the configured 20 slots, productive use is 7.7%. The queue never ran empty (the
smallest depth logged on an empty tick is 554), so this is unsaturated capacity with eligible work
waiting, which is the starvation the owner does not accept.

The five largest bottlenecks, in order of lost throughput:

1. **Slots are released per bundle, not per call** (58% of held slot-time is idle hold).
2. **Doomed calls run to 720 s** (22% of held slot-time; 2,122 timeouts, 1,556 of them on Google AI
   Studio Gemma, whose successes finish in under 120 s).
3. **Broken or saturated routes are re-picked every tick** (JEV 400s, BeatAPI 524s, Gemma 503s, a
   100%-timeout NVIDIA DeepSeek route).
4. **Results are collected about three times a day** (the deferred sweep is the only collector; it
   gathers about 1,600 results a day against about 2,100 to 3,300 settled).
5. **GitHub runs about a third of the scheduled producer crons**, and two lanes hold eligible work
   behind producer gates (locator stale-recipe backfill, tagger daily budget).

Expected effect of the fixes: slot-seconds per accepted result fall from 473 to about 130, which
moves the ceiling from about 2,100 accepted results a day to the 6,000 jobs/day ingress cap and the
90,000-row DO budget. Those two, plus the Gemma provider pool for `judge:sibling`, are the named
limits that remain.

## 2. Flow as measured

```
upstream (starvation here is acceptable)
  audio.yml      21 of 42 scheduled runs/week      1,161 episodes without audio
  asr.yml        20 of ~35                         12,641 with audio, no transcript; 0-4 transcribed/run
  agenda text    --                                6,374 non-provider episodes without agenda text
        |
producers (GitHub Actions; enqueue and exit, never poll)
  chapter-agenda   12/day scheduled -> 3.9/day run   p50 14 min   enqueue p50 1, max 493
  chapter-locator  12/day -> 3.9/day                 p50 15 min   enqueue p50 10.5, max 425
  judge            12/day -> 3.9/day                 p50 43 min   enqueue p50 129, max 1,237
  moments           9/day -> 8.9/day                 p50 21 min   enqueue p50 0, max 110
  tag               3/day -> 2/day                   p50 126 min  enqueue p50 529, max 4,958
        |  POST /v2/jobs:enqueue-batch (129 calls/week)   lane write-unit budgets, 6,000 jobs/day
        v
DO queue: 554 to 3,215 queued all week, never empty
        |  one claim per 60 s tick; <= 6 routes; 1 job per route; in-flight cap 20
        v
bundle (mean 3.3 jobs; 77% of ticks claim)
  calls run concurrently, one lane per route
  ONE completeBatch when the slowest call ends: p50 108 s, p90 723 s; 24% of bundles run >= 700 s
        |  results to B2; job row completed/failed
        v
return path: llm-deferred-sweep only (4/day scheduled -> 3/day run, median start delay 201 min)
  per run p50: 402 completed + 123 failed collected, 200 to 1,450 handles left pending
        |  B2 completed record
        v
producer's next run finalizes the artifact (median gap between runs about 6 h)
```

Lane dependencies: agenda text → `chapter-agenda` → (+ transcript) → `chapter-locator`; provider or
generated chapters → `topic-tags:tagger`; transcript → `r6-moments`; tag and moment candidates →
`judge:anchor` / `judge:sibling` → `judge:adjudicator`. `remedy:p3` makes no LLM calls today.

## 3. Measured capacity by stage

| Stage | Sustainable rate (measured) | Demand placed on it | Binding? |
|---|---|---|---|
| Producers, enqueue | Up to 4,958 jobs in one run; 3,494 ingested on 11-10 | Eligible backlog below | Not the rate; cadence and gates are (B5) |
| Ingress caps | 6,000 jobs/day; lane units below | 3,494 peak day | Tagger lane only, on 11-06 and 11-07 |
| DO queue | 20,000 jobs | 554 to 3,215 | No |
| Dispatcher, claims | 3,682 claimed jobs/day (25,774/week) | Queue never empty | **Yes** |
| Dispatcher, accepted results | 2,133/day (14,934 gateway 200s/week) | Queue never empty | **Yes** |
| DO rows | 90,000/day safe stop | 39k to 60k/day; 10.7 rows per claimed job | No |
| Cron invocation | 900 s wall; all 10,161 ended `ok`; max 750 s | — | No |
| Return path | about 1,600 results/day (525 per sweep × 3 runs) | 2,100 to 3,300 settled/day | **Yes** |

Little's law per route family, successes only (AI Gateway, 7 days). "Slot cost" is what the
dispatcher actually pays per success once failures on that route are added (Worker logs).

| Route family | Successes | p50 / p90 / p99 / max (s) | Failures that held slots |
|---|---:|---|---|
| Gemini 3.1 Flash Lite (AI Studio) | 3,635 | 3 / 21 / 131 / 553 | negligible |
| Gemini 3.5 Flash Lite (AI Studio) | 2,453 | 3 / 12 / 74 / 198 | negligible |
| Nemotron 3.5 Super (NVIDIA, Kilo, OpenRouter) | 3,759 | 54 / 150 / 290 / 603 | few |
| Gemma 4 31B (AI Studio, two accounts) | 2,011 | 63 / 89 / 201 / 683 | 6,934 × 503 (26 s mean), 1,556 × 720 s |
| DeepSeek V4 Flash (OrcaRouter) | 1,323 | 68 / 153 / 241 / 311 | few |
| Gemma 4 31B (NVIDIA) | 809 | 122 / 418 / 664 / 713 | 299 × 720 s |
| GLM 5.3 Flash (OrcaRouter) | 535 | 280 / 527 / 702 / 712 | 59 × 720 s |
| Nemotron 3 Ultra (NVIDIA, Kilo, OpenRouter) | 224 | 203-310 / 496-538 / 668 / 673 | 102 × 720 s |
| DeepSeek V4.1 Flash (NVIDIA) | 6 | 242 / 435 / 608 / 608 | 103 × 720 s |
| GLM 5.3 Flash (BeatAPI, both accounts) | 0 logged | — | 721 × 524, median 391 s held |
| JEV 1.13 (BeatAPI) | 26 | 1 / 2 / 2 / 2 | 717 × 400 |

Which ceiling binds: `in_flight_call_limit` (1,100 empty ticks) and `mixed_admission_limits` (923),
then `active_bundle_limit` (243, all before the 11-05 change to 12). `MAX_ACTIVE_BUNDLES` 12 is
unreachable: 20 in-flight is reached at about four bundles (peak active bundles 9, mean 3.3 to 3.7).
`route_lane_limit`, `route_bundle_limit` and `dispatch_window_capacity` rejected nothing. The row
budget, the bundle and job day caps, CPU (p99 65 ms, max 182 ms, no `exceededCpu`) and subrequests
did not bind.

Tick utilization: cron wall time p50 68 s, p90 722 s, max 750 s; 19% of invocations run past 600 s;
3.2 invocations overlap on average (max 9). Claim RPC p50 265 ms (max 14.6 s); first call starts
p50 1.5 s, p90 15.6 s, max 39 s after invocation start.

## 4. Eligibility funnel per lane (as of 2026-11-11 03:00 to 03:30Z)

Upstream, retained catalog of 26,788 episodes: 25,627 have audio; 12,986 have a transcript (12,641
wait on ASR, 43 of them published in the last 30 days); of 13,994 non-provider-chapter episodes
7,620 have agenda text and 7,434 have agenda chapters; 3,332 are locator-eligible. New arrivals are
small: 22 episodes published in 7 days, 174 in 30. Every eligible-not-done backlog below is deep
archive (median publish age 5 to 9 years).

| Stage | agenda | locator | tagger | moments | judge (anchor / sibling / adjudicator) |
|---|---:|---:|---:|---:|---|
| 1 In scope | 13,128 | 13,128 | 16,903 | 8,138 | 16,907 |
| 2 Upstream ready | 6,993 | 2,974 | 16,903 | 3,920 | 16,907 |
| 3 Eligible, not done | 152 | 2,436 | 11,324 | 145 | ≤ 16,508 (upper bound) |
| 4 Submitted, pending handle | 66 | 642 | 0 last run | 99 | 175 / 301 / 62 packets |
| 5 Queued in DO | 0 | 274 | 337 | 6 | 193 / 246 / 46 |
| 6 In flight | not observable | not observable | not observable | not observable | not observable |
| 7 Completed, not collected | not observable | not observable | not observable | not observable | not observable |
| 8 Durable | 6,841 | 538 | 5,579 | 3,775 | 399 episodes |
| 9 Errored / blocked upstream | 86 / 6,135 | 71 / 10,154 | 0 / 0 | 46 / 4,218 | 0 / 0 |

Stages 6 and 7 are global only (14 leased; about 440 finished-but-unreconciled handles, from 1,558
deferred-index refs against about 1,116 queued or leased). No eligibility timestamp exists, so
oldest age and median wait are not derivable; publish-to-durable medians for recent episodes are
33 h (agenda), 62 h (tags) and 98 h (moments). `remedy:p3` emits no telemetry.

Classification:

| Lane | Class | Evidence |
|---|---|---|
| chapter-agenda | (a) input-starved | 152 eligible; 6,135 blocked on agenda text, flat all week. Was gated until 11-10 (493 of 512 candidates behind the terminal-retry gate), then 493 enqueued in one run |
| chapter-locator | (b) producer-limited, then (c) | 1,723 stale-recipe episodes sit "ready" and are never submitted (corrected in §12.3: current results with stale record labels, not unlocated work); six runs failed on `model_not_in_lane` (11-09 to 11-10); the >76k-token band has no working route (B3) |
| topic-tags:tagger | (c) dispatcher-limited; (e) budget-capped on 11-06 and 11-07 | 11,324 eligible; done grew 1,676, 3,074, ~600, ~300 per day; `purpose_write_budget_exceeded` deferred 639 to 753 on three runs, 2,205 refused once |
| r6-moments | (a) input-starved | 145 eligible; 4,218 blocked on transcripts |
| judge:* | (c) dispatcher-limited, (d) return-path-limited | stops on outstanding-packet caps (11 of 28 runs) and adjudication budget (15 of 28) while uncollected results count as outstanding; sibling lane 1.56M failed slot-seconds; anchor route returns 400 |

## 5. Ranked bottlenecks

### B1. In-flight slots are held until the bundle's slowest call ends

- Evidence: one `completeBatch` per bundle after `Promise.allSettled` (`index.js` scheduled
  handler); `active_call_count` is set at claim and never decremented, and route and provider leases
  are deleted only in `completeBatch` (`coordinator.js`). Call end to commit: p50 20 s, p90 678 s,
  p99 725 s over 23,007 logged calls. 24% of bundles last 700 s or more.
- Lost: 4.07M slot-seconds, 58% of all held slot-time. A Flash Lite call that returns in 3 s can
  hold its slot, and its route's single lane, for 12 minutes.
- Root cause: bundle-level settlement predates slow routes; it was chosen to bound DO writes.
- Fix (WP4): commit settled calls early. The Worker flushes settled results through a partial
  completion when at least one call has settled and either all have or 20 s have passed since the
  last flush, at most three commits per bundle. The DO decrements `active_call_count` and releases
  those jobs' route and provider leases. Lease expiry and stale-token handling are unchanged for
  the remaining calls.
- Implemented (WP4, branch `feat/58-wp4-early-slot-release`): `completePartial` on the DO runs
  the same settlement as `completeBatch`; the bundle entry keeps `settled_job_ids`, so a retried
  partial or a final that repeats a job settles nothing twice; the final is never delayed by a
  partial. The 20 s / three-commit setting above does not fit the row budget at 6,000 results a day
  (section 8), so the defaults are one partial per bundle after 60 s
  (`EARLY_SLOT_RELEASE_DEBOUNCE_SECONDS` 60, `EARLY_SLOT_RELEASE_MAX_COMMITS` 2), and the DO refuses
  partials past `EARLY_SLOT_RELEASE_DAILY_ROWS` (3,000 rows a day, prorated; section 8) or while the day is
  ahead of the 85,000-row pace. `EARLY_SLOT_RELEASE_ENABLED: 0` switches it off. `bundle_completed`
  adds `partial_flushes`, `commits` and per call `released_by`; `hold_ms` now ends at the commit
that released the call.
- 2026-12-29: debounce 55 s and three commits. At 60 s the partial landed just after the next
  claim, so concurrency-1 accounts ran every other minute (review/79).

### B2. Doomed calls run to the 720 s response timeout

- Evidence: 2,122 `provider_response_timeout` attempts, 1.53M slot-seconds. AI Studio Gemma: 1,556
  timeouts, yet of its 2,011 successes only 11 took more than 300 s (p99 201 s). Timeout share does
  not vary with input size where size is known (13% under 10k tokens, 16% at 10k to 25k).
- Lost: 22% of held slot-time, plus the B1 hold these calls impose on bundle-mates.
- Root cause: one global timeout for routes whose healthy latency differs by 100×; no route streams,
  so there is no idle detection.
- Fix (WP2): a per-route `response_timeout_seconds` in `config/provider_limits.yml`, capped by
  `MAX_RESPONSE_SECONDS`. Initial values: AI Studio Gemma 240; Gemini Flash Lite 300; Nemotron 3.5
  Super 420; DeepSeek V4 Flash 420; all others unset (720). For Gemma this gives up 0.5% of
  successes and returns 480 s on each of 1,556 timeouts (747k slot-seconds a week).
- Implemented (WP2): values set on `gemma_4_31b_primary` and `gemma_4_31b_secondary` (240); the two
  Gemini 3.5 and two 3.1 Flash Lite routes (300); `kilo_nemotron_3_5_super_vl_free`,
  `openrouter_nvidia_nemotron_3_5_super_vl_free`, `nvidia_nemotron_3_5_super_vl_120b_a12b_free`,
  `orcarouter_deepseek_v4_flash_free` and `beatapi_deepseek_v4_flash_free` (420). Left unset:
  every DeepSeek V4.1 route, Nemotron 3 Ultra, other-provider Gemma routes (NVIDIA, OpenRouter,
  SambaNova, Gemma 4 26B) and MiniMax M3.1 Flash. The evidence file has per-route latency only
  for Gemma; the 300 and 420 values are the review's initial figures to tune from the new
  `response_timeout_ms` and `call_duration_ms` fields of `bundle_completed`.

### B3. Failing routes are re-selected every tick

- Evidence and cause, per route:
  - `beatapi_jev_1_13_free` (`judge:anchor`): 717 × 400 against 26 successes. `request_defect` is
    terminal for the job and sets no route cooldown; 0 of 882 jobs whose first failure was a request
    defect recovered. Its `yields_to` rule also holds back the `beatapi_*` backup routes. Cause
    (WP3c, 2026-11-11): not a request defect. BeatAPI withdrew `jev-1.13-free` from the key (HTTP
    400 `bad_request`, "not available to this key", `retryable: false`); the Worker classes this
    route-level availability failure as `request_defect`.
  - AI Studio Gemma (`judge:sibling`): 6,934 × 503 `upstream_capacity`, route cooldown 5 s or less,
    up to 8 requeues; 7.5% of attempts succeeded in the last 48 h.
  - BeatAPI GLM 5.3 Flash (both accounts, `judge:adjudicator`): 721 × 524. BeatAPI's edge ends a
    non-streaming call at about 125 s and streaming is disabled for CPU, so any call needing more
    than about 125 s cannot succeed. 264k slot-seconds.
  - `nvidia_deepseek_v4_1_flash_free` (`chapter-locator` above 76k tokens, and some
    `judge:adjudicator`): 6 successes (AI Gateway) against 103 timeouts (Worker log), about 5%.
    The only other V4.1 route is BeatAPI (128k context, same 125 s edge limit), so this locator
    band has no dependable route. 398 results were pending on this model at 03:30Z. Owner decision
    2 in section 10 moved this band to MiniMax M3.1 Flash (WP8, done 2026-11-11): packets of
    76,001 to 500,000 estimated tokens now go to `nvidia_minimaxai_minimax_m3_1_flash`, V4.1 is out
    of the locator lane (it stays in `judge:adjudicator`), and the 7 larger packets are held as
    deferred. Takes effect when the owner deploys the Worker with the recompiled config.
- Retries after a failure go to the same route 58% of the time, another route of the same model
  36%, another model 5%. Preferred/backup fallback (review/46) is not what recovers jobs; repetition
  is.
- Fix (WP3a config, WP3b coordinator): stand down the routes that cannot succeed; add a route health
  ladder that escalates cooldown on consecutive same-class failures with no intervening success
  (request defect, response timeout, upstream capacity), reset by the first success.
- WP3b as built (PR open, branch `feat/58-wp3b-route-health-ladder`): thresholds timeout 1,
  capacity 2, request defect 3 consecutive; rungs 60 s / 300 s / 900 s / 3600 s on the route's
  `blocked_until`, then one half-open probe; the first success resets. A single request defect
  still fails only its job. The "not available to this key" 400 is still classed `request_defect`
  (`classify.js` rule 10): a route-scoped class is not a one-line change, because the auth block
  stands down the whole account, so the three-in-a-row rule is what stands JEV down. AI Gateway
  retries: the Worker sends `cf-aig-max-attempts: 1` only for AI Studio Gemma (both keys) and
  SambaNova; every other route uses the gateway's own policy (3 attempts, 5 s exponential), so one
  Worker-visible failure there is up to three provider attempts. For Google Gemma the ladder
  supersedes review/56's 5 s availability cap from the second consecutive 503 on a route.

### B4. The return path collects about three times a day

- Evidence: producers never poll (`BatchingDispatchBackend.poll_batch` returns `{}`); 64
  `poll-batch` and 40 `terminal-feed` calls in 7 days. `llm-deferred-sweep` ran 21 of 28 scheduled
  times with a median start delay of 201 minutes; each run leaves 200 to 1,450 handles pending.
- Lost: results wait up to a sweep interval plus a producer interval (typically 6 to 12 h) before a
  later lane can use them; judge admission is throttled because uncollected packets count as
  outstanding; ingress-deferred jobs wait for the next sweep even after the 00:00 UTC budget reset.
- Fix (WP5): schedule the sweep hourly with the existing concurrency group and a 45-minute budget.
  At one third delivery that is at least eight runs a day, about 4,200 results a day at the measured
  525 per run, and more per run once dispatch is faster.

### B5. Producer cadence and gates

- GitHub executed 3.9 of 12 scheduled runs a day for agenda, locator and judge, 14 of 21 for tag,
  21 of 28 for the sweep. Median gap between runs is about 6 h, worst 14.5 h. No run was cancelled
  by a concurrency group.
- Agenda and locator spend about 85% of each run on restore, load and a 7 to 8 minute state push.
- Locator: 1,723 stale-recipe episodes are never submitted (corrected in §12.3: about 1,800
  current results whose record labels were stale, counted "ready" but not work); a busy `chapter-record-write` lease
  fails the run; the step timeout is 38 minutes against a 204-minute stop budget.
- Tagger: 316 to 353 oversized chapter batches per run until 11-09 (17 since); the lane's
  2,057 jobs/day ceiling closed ingress on two days.
- Fix (WP6): treat a busy lease as a clean skip; align the locator step timeout with its budget;
  submit the stale-recipe locator backfill; tag every four hours. The cron drop rate itself needs an
  owner decision (section 10).
- Implemented (WP6 part B, owner decision 1): the dispatch Worker's cron fires
  `repository_dispatch` for the five producer workflows from `config/producer_triggers.yml`
  (sweep :52 hourly; agenda :03 even hours; locator :13 odd hours; tag :14 every four hours;
  judge :33 even hours; each 3 to 5 minutes before its GitHub cron minute and never on a cleanup
  minute). Stateless (decided from `scheduledTime`; no DO access), one subrequest per due
  workflow, sequential, 5 s timeout, at most 3 per tick, detached from the claim, one
  `producer_trigger` log line per attempt. A cron minute Cloudflare skips is a skipped trigger;
  the GitHub `schedule:` stays as the fallback and a schedule run skips itself when a dispatched
  run succeeded and started within 45 min (sweep), 90 min (agenda, locator, judge) or 180 min
  (tag). Inert until the owner sets the `GITHUB_DISPATCH_TOKEN` Worker secret.

### Not bottlenecks (measured)

DO row budget; job and bundle day caps; `MAX_ACTIVE_BUNDLES`; cron wall and CPU limits; subrequests;
per-route start rate (one start per route per minute is 1,440 a day per route, above every free
route's daily request limit); enqueue rate; `MAX_QUEUED_JOBS`; dispatch pauses.

## 6. Retry and failure remediation

Definition. The "~50% retried" figure is `retried_today ÷ completed_today` (1,426 ÷ 2,979 = 48% on
2026-11-10). That counter also includes jobs handed back for missing the dispatch window and
excludes in-window and 429 retries. The stable measure is per attempt: 12,474 failed of 27,408
provider attempts (45.5%), and 25,774 claims for 14,934 accepted results (1.73 claims per result).

| Failure class | Attempts | Slot-seconds | Recovers on retry? | Remedy |
|---|---:|---:|---|---|
| `provider_response_timeout` | 2,122 | 1,527,845 | Rarely on the same route (47 of 230 Gemma jobs) | WP2 route timeouts; WP3b ladder |
| `server_error` (BeatAPI 524) | 716 | 271,902 | No, for calls over ~125 s | WP3a stand-down |
| `upstream_capacity` (Gemma 503) | 7,206 | 186,489 | About half (693 of 1,473 jobs) | WP3b ladder |
| `structured_output_invalid` | 669 | 45,447 | About a third | Leave; one corrective resubmit exists |
| `request_defect` (JEV 400) | 1,061 | 14,283 | Never | WP3a stand-down; WP3c diagnosis |
| `output_budget_exhausted` | 53 | 8,757 | — | Leave |

Targets after WP2 to WP4: failed attempts under 20% of attempts (from 45.5%); timeouts under 3% of
attempts (from 7.7%); claims per accepted result at or under 1.3 (from 1.73). The largest single
gain is success rate on `judge:sibling`, which today spends 1.56M failed slot-seconds for 88k
successful.

## 7. Timeout recommendation

Measured inputs: finalization (`completeBatch`) p50 156 ms, p99 300 ms, max 4.4 s; commit to
invocation end at most 3.2 s; first call start at most 39 s after invocation start; no invocation
longer than 750 s.

- **Do not raise the global timeout now.** Successes between 600 s and 720 s: 61 of 14,934 (32
  OrcaRouter GLM, 16 NVIDIA Gemma, 7 Nemotron 3 Ultra). Extrapolating each tail by another 60 s
  recovers roughly 25 of the 460 timeouts on those three families per week. Applied to all routes
  it would add 2,122 × 60 s = 127k slot-seconds a week of doomed waiting, and more through B1.
- **Shorten per route first** (WP2); that is where the measured gain is.
- **Then, optionally, permit 780 s on the three slow-generation families only** (WP7), with this
  set, which satisfies `validateConfig`:

  | Knob | Now | Proposed |
  |---|---:|---:|
  | `DISPATCH_WINDOW_SECONDS` | 30 | 30 |
  | `MAX_RESPONSE_SECONDS` (ceiling for route values) | 720 | 780 |
  | `FINALIZATION_RESERVE_SECONDS` | 90 | 45 |
  | `LEASE_DURATION_SECONDS` | 840 | 870 |

  30 + 780 + 45 = 855 ≤ 870 < 900. Worst invocation: 39 s to start + 780 + 5 s to commit = 824 s,
  76 s under the cron limit. The 45 s reserve is ten times the largest finalization observed. Net
  modeled effect: about 25 more results a week for 28k slot-seconds (0.4%), so it ships last and
  only if B1 is fixed. **Implemented in §12.5** on four routes (OrcaRouter GLM and the three
  Nemotron 3 Ultra legs; Gemma left at 720), with every other route pinned and a 30 s bound on the
  B2 result write.
- **Not recommended: moving calls off the cron lifetime.** A DO alarm also has a 15-minute wall
  limit, and holding the DO active for calls would use about 10,800 of the 13,000 GB-s daily Free
  duration allowance. Queues on Free allow 10,000 operations a day. No measured limit of the cron
  invocation is binding.

## 8. Balanced target design

| Stage | Setting | Steady state |
|---|---|---|
| Dispatcher slots | `MAX_IN_FLIGHT_LLM_CALLS` 20 counts live calls (WP4); `MAX_ACTIVE_BUNDLES` 12 unchanged | Slot-seconds per accepted result ≤ 150 (from 473) |
| Route timeouts | Per route (WP2) | Timeouts < 3% of attempts |
| Route health | Ladder on consecutive failures (WP3b) | Failed attempts < 20% |
| Ingress | 6,000 jobs/day, 38,400 units unchanged | Tagger lane ceiling reviewed after WP4 (section 10) |
| Return path | Sweep hourly, 45-minute budget (WP5) | Collection lag p90 ≤ 2 h |
| Producers | Tag every 4 h; lease-busy skip; locator backfill (WP6) | No run fails on a busy lease |

Capacity arithmetic: at the measured mean of 11.7 held slots, 11.7 × 86,400 ÷ 150 ≈ 6,700 accepted
results a day; at 62 s (pure success latency) it would be 16,000. So after the fixes the binding
limits are, in order:

1. `MAX_JOBS_PER_UTC_DAY` 6,000.
2. DO rows: 10.7 rows per claim × 1.3 claims per result ≈ 14 rows per result (18.5 today). At
   6,000 results a day that is about 84k rows before WP4, against the 90,000 safe stop. WP4's cost,
   measured in `row-accounting.test.js`: a partial commit adds exactly one row per bundle in legacy
   and packed modes (completion rows for a three-call bundle with 0, 1, 2 partials: legacy 13, 14,
   15; packed 7, 8, 9), and two in packed mode when the partial and the final touch routes on the
   same telemetry shard. At 2,364 bundles a day, two partials per bundle would add 4,700 to 9,500
   rows (88.7k to 93.5k), and even one per bundle 2,400 (86.4k): the proposed 20 s / three commits
   does not fit 85k. No limit was raised. Defaults instead: one partial per bundle after 60 s, and a
   daily partial budget of 3,000 rows (`EARLY_SLOT_RELEASE_DAILY_ROWS`, charged at two rows each,
   prorated over the day); partials also stop while the day is ahead of the 85,000-row pace. Why
   3,000 (it was 1,000 in the first draft of WP4):
   - Headroom. Production wrote about 2,100 billed rows in the first 94 minutes of 2026-11-13 UTC,
     a pace of about 32,000 rows a day, and idle hold was still 43 to 49% of held slot-time on
     2026-11-12/13. That leaves tens of thousands of rows a 1,000-row budget (about 500 partials)
     could not spend.
   - Hard bound. The 2,364 bundles a day above is an uncapped projection; the claim refuses once
     `bundle_count_today` reaches `MAX_BUNDLES_PER_UTC_DAY` (1,400, reset at UTC midnight). At
     `MAX_COMMITS` 2 a bundle makes at most one partial, charged 2 rows, and up to
     `MAX_ACTIVE_BUNDLES` (12) bundles claimed before midnight can make theirs after it, so partials
     write at most (1,400 + 12) × 2 = 2,824 rows a day. 3,000 is above that, so the budget does not
     refuse at any volume (perhaps a few partials just after midnight, where the prorated line is
     lowest and carried-over bundles have a head start), yet it still bounds the day if
     `MAX_COMMITS` or the bundle cap is raised.
   - The trade at 6,000 results a day (about 84,000 rows of other work). On a uniformly heavy day
     the pace line refuses partials and the day stays at about 85,000. On a back-loaded day the
     morning's partials spend headroom the evening needs, and the prorated budget lets up to 3,000
     through, so the day ends at or under about 87,000: above the 85,000 target, under the 90,000
     stop. Simulated in `row-accounting.test.js` (one ask per bundle, two rows each): at the
     1,400-bundle cap, uniform 84,970, half-day 1.25× 86,296, half-day 3× 86,626, last quarter 4×
     86,692, front-loaded 84,032; at the uncapped 2,364, the highest is 86,942. If results a day
     approach 6,000, the owner should lower `EARLY_SLOT_RELEASE_DAILY_ROWS` back toward 1,000
     (or lower the job cap as this section already provides). Worst-case DO RPCs per bundle: claim, one per authorized 429
   retry, `MAX_COMMITS − 1` partials, final (one more than before at the default); per tick the same,
   since a tick runs one bundle.
3. Provider pools: AI Studio Gemma for `judge:sibling` (2,011 successes a week at a 7.5% recent
   success rate) and free-tier daily request limits per route.
4. Upstream: 12,641 episodes waiting on ASR and 6,374 on agenda text.

DO reads: WP1 adds none. The hourly sweep adds about 20 `terminal-feed` and poll calls a day to the
104 a week measured today.

## 9. Permanent observability and SLOs

Signals (WP1a Worker logs, WP1b producer telemetry and dashboard), none of which add DO rows:

- Worker log `scheduled_claim` on every claimed tick (jobs, routes, in-flight, active bundles) and
  `bundle_completed` (duration, and per call: route, purpose, outcome, duration, hold). Successful
  calls on non-Gemma routes are not logged at all today.
- Producer run-event `llm_work`: split `queued` into waiting at the Worker and completed-not-
  collected (the poll response already distinguishes them); add oldest-eligible age and first-seen
  timestamps; add per-purpose admitted, replayed and deferred counts; give `remedy:p3` and judge
  packet-level counts.
- `/admin/status` lane table: for each lane, the class from section 4 computed from those fields
  ("waiting on transcripts", "waiting on agenda text", "eligible backlog N, oldest X h"), slot
  productivity, and failed-attempt share.

SLOs, measured over a UTC day while the DO queue is non-empty:

| SLO | Target | Today |
|---|---|---|
| Slot productivity (successful call-seconds ÷ held slot-seconds) | ≥ 50% | 13% |
| Idle hold share | ≤ 10% | 58% |
| Minutes with fewer than 10 live calls while queued > 0 | ≤ 10% | 39.5% |
| Failed attempts ÷ attempts | < 20% | 45.5% |
| Response timeouts ÷ attempts | < 3% | 7.7% |
| Collection lag, Worker completion to B2 record, p90 | ≤ 2 h | not measurable; up to 6 h+ by cadence |

First reading with every package deployed (2026-11-13 02:15Z to 06:22Z, 203 bundles, 441 provider
attempts including in-window retries; details and limits in the evidence file): slot productivity
60%, idle hold share 23%, failed attempts 10.0%, response timeouts 5.2%. Claims saw a mean of 5.4 calls in flight against 20 admissible.
Slot productivity and failed attempts meet their targets; idle hold and timeouts do not yet.

"In-flight ÷ admissible" cannot be computed until WP1a logs admissible capacity per tick; that SLO
is added then.

## 10. Owner decisions (2026-11-11)

1. **Producer triggering: decided.** The Worker's cron fires `repository_dispatch` for the producer
   workflows. This needs a GitHub token as a Worker secret (owner sets it) and one subrequest per
   trigger. Added to WP6. Implemented as WP6 part B (`feat/58-wp6b-worker-cron-producer-trigger`):
   the token is `GITHUB_DISPATCH_TOKEN`, a fine-grained personal access token for this repository
   only with "Contents: read and write" (what the dispatches endpoint requires); the repo uses no
   GitHub App today. `PRODUCER_TRIGGER_ENABLED=0` switches it off.
2. **Locator packets above 76k tokens: decided, MiniMax M3.1 Flash.**
   - Why it matters: 494 of the 716 pending locator packets (69%) are above the 76,000 cutoff, and
     the only approved route for them, V4.1 on NVIDIA, succeeded on about 5% of calls this week.
   - Scored on 2026-11-11 on the 12 long meetings (item and time within 60 s, baseline prompt):
     MiniMax M3.1 Flash 88.0% with 12 of 12 valid at a 56 s median; Nemotron 3.5 Super VL 82.4%;
     Nemotron 3 Ultra 82.6% on the 9 it answered, with three timeouts; Gemini 3.1 Flash Lite 74.5%
     on 11; Gemini 3 Flash Preview 94.2% on 7 but limited to 20 requests a day; HY3 rejected every
     packet as too large. Reference: Kimi K3 90.7% (retired), V4.1 89.8% at a 502 s median. Full
     tables are in `evals/chapter-locator/manual-review-v2/README.md`.
   - Decision: route packets above 76,000 estimated tokens to `minimaxai/minimax-m3.1-flash`
     (`nvidia_minimaxai_minimax_m3_1_flash`) with the production prompt. Remove V4.1 from the
     locator lane. This is WP8.
   - Cap: **500,000 estimated tokens** (`LOCATOR_OVERFLOW_MAX_INPUT_TOKENS`, next to the 76,000
     split in `citypods/chapter_locator.py`), set from the WP8a probe: MiniMax admitted up to
     941,663 provider tokens (610,831 estimated) and rejected 709,545 estimated with HTTP 400
     (evidence file, "MiniMax input-size probe (WP8a) and pause log"). The cap covers 487 of the
     494 overflow packets (342 up to 191,294 plus 145 from 191,295 to 500,000).
   - The 7 packets above 500,000 are held as deferred (counted as `locator-over-input-cap` in the
     producer's run event) and become eligible on their own if the cap is raised. The largest is
     862,960 estimated tokens and no free route admits it as one request; it needs a split-packet
     design, tracked in [GH#2651](https://github.com/BashfulBits/city-meeting-podcasts/issues/2651)
     and not in this plan.
   - **Update 2026-11-19:** a second direct probe admitted 1,034,675 provider tokens and saw HTTP
     400 `context_length` (limit 1,048,576) at 1,053,919. The route ceiling is now 1,034,675 and
     the cap is no longer a constant: `LOCATOR_OVERFLOW_MAX_INPUT_TOKENS` is derived from the
     compiled route (ceiling / 1.59 = 650,738 estimated). NVIDIA's provider `tpm` was removed (it
     has none; its x5 reservation gate was refusing every MiniMax job above 450,000), the retired
     NVIDIA V4.1 route (HTTP 410) was removed, and `upstream_capacity` refusals (including 529)
     now retry without spending the job's retry budget.
   - Risks: accuracy above 191,294 estimated tokens is unmeasured, the probe checked admission
     only, and 2 of its 5 admitted large answers were invalid (duplicate locator unit; the producer
     makes one corrective resubmit, then gives up). If large-packet quality proves poor, lower the
     one constant (for example to 300,000). The score rests on 12 meetings and one pass; MiniMax's
     output limit is 12,800 tokens (about 2.6 times the ~4,900 an 84-item agenda needs); the route
     allows one call at a time at 1 RPM (at most 1,440 calls a day; observed latency 44 to 225 s)
     and shares NVIDIA's three slots.
   - No free Kimi K3 route exists on any configured provider (checked 2026-11-11).
3. **JEV diagnosis: approved, done 2026-11-11 (WP3c).** BeatAPI withdrew the free model, so the
   400s are not a defect in our request (see the evidence file's "JEV 400 diagnosis (WP3c)").
   Restoring anchor judging now needs an owner decision on the anchor model: wait for a free jev
   model, approve a paid `jev-1.13`/`jev-1.14` route, or choose a different anchor.
   **Decided 2026-11-12 (owner correction): a different anchor.** BeatAPI retired the free JEV
   tier on 2026-11-05, so the anchor moves to Google's Gemini Decision 1 in the same shadow state, with
   no new switch and no added authority (WP9). The API, replay against JEV, independence
   consequences and what must be re-measured are canonical in
   [review/49](49-judge-consensus-admission.md#gemini-decision-1-as-the-anchor-2026-11-12-review58-wp9).
4. **Tagger daily ceiling: approved** to raise once WP4 shows the dispatcher drains it, within the
   6,000 global cap.
5. **AI Gateway read permission: granted** on the ops token. Gateway retry, rate-limit and error
   bodies are to be read before WP3b is briefed.

## 11. Work packages

Order is the production-safety order. Only one coordinator-touching PR is in flight at a time
(WP3b, then WP4, then WP7).

| # | Package | Model | Depends on | Expected gain | Verification |
|---|---|---|---|---|---|
| WP1a | Worker logs: `scheduled_claim`, `bundle_completed` (`index.js` only) | Sonnet | — | Measurement for all later gates | Workers Logs: both events present on every claimed tick **Status: implemented in `feat/58-wp1a-dispatch-worker-logs` (PR open); owner deploys the Worker.** Admissible capacity is not in the claim response, so it is not logged; the in-flight ÷ admissible SLO still needs a coordinator change |
| WP1b | Producer funnel telemetry + `/admin/status` lane table (**implemented, PR pending merge**: producer events carry `queue`, `admission`, `packets`, run-local first-seen times; the status table classes every lane; the waiting-vs-completed split, slot productivity and failed-attempt share read "not measured" because producers do not poll and those figures are dispatcher-side) | Sonnet | — | Closes the visibility gap | Status page shows a class for every lane |
| WP2 | Per-route response timeout (config, compile script, `index.js`) | Sonnet, Opus review | WP1a | ~750k slot-seconds/week | Gemma timeouts end at 240 s; timeout share < 3% **Status: implemented in `feat/58-wp2-per-route-response-timeout` (PR open); merging deploys the Worker.** `bundle_completed` calls carry `response_timeout_ms` |
| WP3a | Stand down routes that cannot succeed; fix stale tuning comments. **Status: implemented in PR (branch `fix/58-wp3a-stand-down-failing-routes`), awaiting merge and owner deploy.** `rpd: 0` on `beatapi_jev_1_13_free` and both `beatapi*_glm_5_3_flash_free`; the primary BeatAPI chat routes' `yields_to` JEV removed (re-add when WP3c restores JEV). `judge:adjudicator` keeps GLM via OrcaRouter and DeepSeek V4.1 via NVIDIA, BeatAPI primary and secondary. | Sonnet | — | ~350k slot-seconds/week; stops 882 terminal failures | Zero attempts on the stood-down routes |
| WP3b | Route health ladder (coordinator). **Status: implemented in PR (branch `feat/58-wp3b-route-health-ladder`), awaiting merge; merging deploys the Worker.** Ladder state on `scheduler.route_health_json` (no extra row for a healthy route, no extra read); `admissible_calls` added to the claim diagnostics and `scheduled_claim`; rung in `/v2/stats?routes=1`; off switch `ROUTE_HEALTH_LADDER_ENABLED: 0` | Opus | WP1a | Failed attempts < 20% | `attempt_outcome` counts per route per day; `route_health` events |
| WP3c | JEV 400 diagnosis. **Done 2026-11-11:** BeatAPI withdrew `jev-1.13-free` from the key; restoring needs an owner decision on the anchor model (free model returns, paid route, or other anchor). | Opus | owner Q3 | Restores `judge:anchor` | Anchor success rate |
| WP4 | Early slot release (coordinator + `index.js`). **Status: implemented in PR (branch `feat/58-wp4-early-slot-release`), awaiting merge; merging deploys the Worker.** `completePartial` with per-bundle dedupe; defaults one partial after 60 s and 3,000 partial rows/day (section 8: 20 s / three commits does not fit 85k at 6,000 results; 3,000 is above the 2,824 the bundle day cap allows, and a back-loaded 6,000-result day ends under about 87k); off switch `EARLY_SLOT_RELEASE_ENABLED: 0` | Opus | WP1a, WP3b merged | Removes the 58% idle hold | Hold share ≤ 10%; rows/day < 85k; `bundle_completed` `released_by`, `partial_flushes` |
| WP5 | Hourly sweep (**implemented 2026-11-11**: cron `57 * * * *`, concurrency unchanged, budget 32 < step 41 < job 45 min; about 20 more terminal-feed/poll calls a day) | Sonnet | — | Collection lag ≤ 2 h | `poll-batch` calls/day; pending handles per run |
| WP6 | Producer fixes (lease-busy skip, locator timeout and backfill, tag cadence, Worker-cron `repository_dispatch` trigger). **Status:** part A in PR; part B (Worker-cron trigger) implemented in `feat/58-wp6b-worker-cron-producer-trigger` (PR open), inert until the owner sets `GITHUB_DISPATCH_TOKEN`; locator backfill open | Sonnet; Opus for the backfill | — | No failed runs; locator backlog drains; producers run on cadence | Run conclusions; locator `ready` count falls; `repository_dispatch` runs at the table's minutes and `producer_trigger` logs with status 204 |
| WP7 | Optional 780 s for three slow families. **Status: implemented in `feat/58-r2f-slow-route-families` (§12.5), PR open; merging deploys the Worker.** 780 s on four routes, all others pinned, bounded result write, Ultra reasoning-off declared but unused; follow-ups in #2689 | Opus | WP4 verified | ~25 results/week | Successes with duration 720 to 780 s |
| WP8 | **Done 2026-11-11.** Locator overflow to MiniMax M3.1 Flash: lane model list, size split 76,001 to 500,000 estimated tokens (cap from WP8a), hold larger packets as deferred, drop V4.1 from the lane, route output limit check. Result: locator lane is V4 Flash + MiniMax; V4.1 stays only in `judge:adjudicator`; locator `max_tokens` clamps to MiniMax's 12,800; queued V4.1 locator jobs are cancelled and re-planned; no routing-version bump, so V4 Flash results stand | Opus | — (owner deploys the compiled route config) | 487 of 494 overflow packets get a working route; 7 held | Locator results on `nvidia_minimaxai_minimax_m3_1_flash`; no locator attempts on V4.1; `locator-over-input-cap` deferred count reported (expected 7) |
| WP8a | **Done 2026-11-11.** MiniMax input-size probe (approved by the owner 2026-11-11): with the route paused, send real pending locator packets of increasing size above 191,294 estimated tokens through the evaluation runner until one is rejected or times out; record admitted and rejected provider token counts and latency; update `hard_input_ceiling` and the WP8 cap from the result. Result: admitted up to 941,663 provider tokens (610,831 estimated), rejected 709,545 estimated (HTTP 400); `hard_input_ceiling` 941,663, cap 500,000; 2 of 5 admitted large answers invalid; two route pauses logged and released | Lead (holds the pause) | — | 145 more packets (191,295 to 500,000) | Evidence file, "MiniMax input-size probe (WP8a) and pause log" |
| WP9 | Gemini Decision 1 as the `judge:anchor` model (owner correction 2026-11-12): Worker `decisions` API shape, two routes on the existing Gemini keys, `DecisionBackend`, anchor independence across all judges, per-anchor-model report; canonical in [review/49](49-judge-consensus-admission.md#gemini-decision-1-as-the-anchor-2026-11-12-review58-wp9) | Opus | WP3a (JEV stood down) | Restores `judge:anchor` in shadow at about one request a minute per key | Attempts on `gemini_decision_1_*` succeed; anchor judgments carry `judge_model: gemini/gemini-decision-1`; first-day 429s match the published limits |

**Status 2026-11-13.** WP1a, WP1b, WP2, WP3a, WP3b, WP3c, WP4, WP5, WP6 parts A and B, WP8, WP8a
and WP9 are merged and deployed (#2653 to #2661, #2665, #2666); this supersedes any "awaiting
merge" or "PR pending" wording in the rows above. WP4 shipped with one partial commit per bundle
after 60 s and a 3,000-row daily budget, not the 20 s and three commits proposed in B1. WP7
(optional 780 s) is in its PR (§12.5). The stale-recipe locator backfill under WP6 was dropped: see §12.3.

**WP6 status.** Part A is in the `fix/58-wp6a-producer-run-fixes` PR: the chapter-lane record-write
lease skip (bounded wait, then a clean deferral stamped `record_write: skipped_lease_busy` on the
run event), the locator timeouts (job 240 and step 225 minutes against the 204-minute stop budget,
matching chapter-agenda) and the tag cadence (`19 */4 * * *`). Part B is in the
`feat/58-wp6b-worker-cron-producer-trigger` PR: the Worker-cron `repository_dispatch` trigger
(`config/producer_triggers.yml`, `src/producer_trigger.js`) and the self-skipping schedule fallback
in the five producer workflows (`scripts/producer_schedule_guard.sh`); it does nothing until the
owner sets the `GITHUB_DISPATCH_TOKEN` Worker secret. The stale-recipe locator backfill is not
needed: those results were current and only mislabelled; §12.3 replaces it with a metadata repair
that makes no LLM calls.


## 12. Follow-up round (2026-11-13)

### 12.1 Producer cadence: tag every two hours, moments on the Worker trigger

**Tag cadence history.** The tag workflow ran three times a day until 2026-11-12, then every four
hours (WP6 part A). It was held at four hours because the tagger lane's daily ingress ceiling, not
the cadence, was the limit; R2-D re-derives that ceiling separately. On 2026-11-13 the owner asked
for every two hours. No lane cap changes here.

**What changed.**

- `tag`: Worker trigger `14` on every even UTC hour (was every fourth), GitHub fallback
  `19 */2 * * *`, guard window 90 minutes (was 180), matching agenda, locator and judge.
- `moments`: now a Worker-trigger entry like the other producers: minute 23 on odd UTC hours
  (minute free of every other entry, not a cleanup minute), a `repository_dispatch` type
  `moments`, one GitHub fallback `28 1-23/2 * * *` replacing nine irregular daily crons, and the
  same `schedule_guard` step (id, `if:` conditions on every later step, window 90). Concurrency
  group `r7-speaker-evaluation-state` is unchanged.
- The compiled `producer_triggers.json` is regenerated; tests pin cadences, trigger types, guard
  wiring and the absence of minute collisions.

**Moments per-pass slot counter.** The workflow comment claimed a shared counter of 89 extraction
and 445 judge slots per pass. Reading the code: `llm_lanes["r6-moments"]` sets no
`max_dispatches_per_run` (removed with the other lanes' budgets; the lane keeps `max_queued_jobs`,
`reserved_write_units` and `daily_write_units`), so `StageContext.moment_max_dispatches` is `None`
in production and `_admit_r6_dispatch` never defers on it. The counter never shared a budget with
the judge lanes: judge packets use `judge_run_caps`, filled from each judge lane's own (unset)
`max_dispatches_per_run`. The only things left were the stale workflow comment and a telemetry
row labelled `r6-shared-moments-and-judge`, which printed `None` as its slot cap. Both are removed;
the row now appears only when ingress preflight closes the lane (cap 0). Kept: the meeting-family
rollout filter, the lane daily caps and reservations, the preflight closure (it is Worker
admission state, not a budget), and shadow and manual defaults. The `rollout-dispatch-cap` deferral
reason still exists for the closure case. Moments has no wall-clock stop window (its run prints
"Worker-admission-bounded"); its bound is the 165-minute step timeout.

**Concurrency group starvation.** Moments shares `r7-speaker-evaluation-state` with diarization
(four runs a day, 330-minute job) and the weekly speaker review. The group runs one job at a time
and keeps one pending run: a newly queued run replaces an older pending one even across workflows.
From the code, a moments run is bounded only by its 165-minute step and 180-minute job timeouts;
there is no measured typical duration here (no production data was used). If a moments run lasts
longer than two hours, the next slot's run and its fallback queue behind it and can displace a
pending diarization run at its :31 slots (hours 0, 6, 12, 18); a run of an hour or less cannot.
The Worker trigger fires at :23 and the fallback at :28 on odd hours, and diarization starts at
:31 on even hours, so they do not share a slot. Owner check after the first day: diarization runs
are not cancelled while pending, and moments run durations stay under two hours; if not, give
moments a wall-clock window (as tag and judge have) rather than changing the group.

**Owner follow-up.** Merging deploys the Worker (the trigger table changed). Verify
`producer_trigger` log lines for `tag` and `moments` every two hours with status 204, and that
moments run summaries show no per-pass cap line.

### 12.3 Stale-recipe locator episodes: metadata, not work

**Finding.** The "1,723 stale-recipe episodes" in section 4 and B5 are not unlocated work. In the
2026-11-10 record snapshot, 1,824 completed locator results carried stale record metadata
(1,815 labelled Gemini 3.5 Flash Lite / `locator-v2`), yet 1,816 of them were produced under the
current prompt version by a reusable model. Their record labels were wrong, not their results. The
1,723 in the 11-11 census is the same condition a day later (it cannot be reconciled exactly
without that run's state). A capped LLM backfill would have re-sent about 1,800 current results.

| Class (2026-11-10 snapshot) | Episodes | Evidence in the record |
| --- | ---: | --- |
| A. Chapters already current, V4 Flash | 1,631 | Stored chapters carry `locator-baseline-v3`; chapter hash equals `locator_recipe` |
| A. Chapters already current, V4.1 (overflow band) | 41 | Same; 40 labelled Gemini, 1 labelled Kimi K3 |
| B. Completed with no chapters | 144 | Planning-time policy fingerprint is v3 with V4 Flash and Kimi K3 |
| C. Genuinely old (`locator-v1`, Gemini) | 8 | Zero accepted agenda items; markers from 2026-08-27/28 |

All 1,824 had a chapter hash equal to `locator_recipe` and a boundary key naming that recipe; 1,816
had the v3 policy fingerprint; 1,814 completion markers were stamped 2026-11-09 and 1,802 of them
matched the stage's input fingerprint as of 11-10, so the stage skipped the episodes as clean. 709
of the 1,824 also have canonical `ep.chapters`; generated chapters are shadow-only
(`generated_chapters_enabled: false`), so listeners saw no difference either way.

**Mechanism.** The record merge let the chapter-agenda lane own every `generated_agenda_candidates`
key except six locator keys. `locator_model`, `locator_prompt_version`, `locator_routing_version`,
`locator_error` and the five `locator_retry_*` keys were missing from the locator set, so the
agenda lane wrote its stale copy back on every save, and the locator lane's own saves could never
replace those keys (the merge keeps a remote key a lane does not own). The lane prefilter and the
census read the stale labels and said "ready"; the completion marker said "clean"; the stage never
saw the episodes.

**What changed (this PR).**

- Ownership (`citypods/records.py`): the chapter-locator lane owns every locator key, removals
  included; the chapter-agenda lane can no longer overwrite them or add one back from a stale
  snapshot, except `locator_status`, which it writes as `not_applicable` for provider chapters.
  Sibling lanes (tags, moments, judge) own whole record blocks, not keys inside a shared block, so
  they cannot have the same omission.
- Repair without an LLM call (`ChapterBoundaryLocatorStage.process`): a completed result whose
  labels are stale is restamped only when the stored evidence proves it current. Required: the
  boundary file under the record's own `locator_recipe`, written for this episode, this agenda
  recipe and this transcript hash by a reusable model under `locator-baseline-v3`; the stored
  chapters hashed to that recipe and equal, chapter by chapter (item, start, title), to what that
  file yields, each carrying the current prompt version, the file's model and its key; and the routing version shown
  by the record or by a planning-time policy fingerprint for the current prompt and routing
  versions (lane lists V4 Flash with Kimi K3, with V4.1, or the current list). A result with no
  chapters must have that fingerprint. Anything else is reported "not provable" and planned as
  before. The check runs after the stop check (so the wall-clock budget bounds it) and before
  planning; a restamped result takes the plain reuse path on every later run. Switch:
  `CITYPODS_LOCATOR_METADATA_REPAIR` (on by default; `0` turns it off). It is an environment
  variable rather than a `site_config.yml` key so that switching it off does not deploy the Worker.
- Census agreement: one helper defines "current metadata" for the stage, the lane prefilter and
  the census. An agenda with zero accepted items is no longer "ready" (census state `blocked`); its
  result is not touched. `stage_is_dirty` treats a locator episode the prefilter calls ready as
  dirty, so a completion marker can no longer hide it.
- Telemetry: the run event's `llm_work` purpose carries `outcomes` counts (`metadata-repaired`,
  `metadata-not-provable`, `zero-agenda`), and the stage's quality counts
  (`locator-metadata-repaired`, `locator-metadata-not-provable`, `locator-zero-agenda`) appear in
  the run summary, its log line and the `llm_submission_stage` event. The zero-agenda count is
  taken from the census, because the lane prefilter keeps those episodes away from the stage.

**WP8 side effect (#2656, 2026-11-12).** Adding MiniMax to `LOCATOR_MODELS` changed the recipe
string in every locator completion fingerprint, so every completion marker went dirty and the
first locator run after the deploy (11-12 11:26Z) processed every eligible episode. Stale labels
sent the stale-recipe results to planning:

- V4 Flash band (up to 76k estimated tokens): the request recipe did not change, so the deferred
  registry answered from its stored completions with no LLM call. The run log shows 1,689 "cached
  complete" V4 Flash candidates and 14 fresh V4 Flash submissions; the stage reported 1,689 ran.
  The replays rewrote identical boundary files and chapters, but the labels stayed stale (the
  ownership bug), so those episodes stayed "ready". The registry keeps completions for 38 days;
  once the 11-09 completions expire (mid-December), every further visit would have been a real
  resubmission of about 1,700 results.
- Over-76k band (the 41 V4.1-served results): the band now routes to MiniMax, so the request
  recipe changed and the registry had nothing to replay. The same run made 95 fresh MiniMax
  submissions, which is consistent with these 41 being re-sent alongside other overflow work; the
  log does not name episodes, so the exact count is not established. The run also reported 41
  "terminal retry limit" errors; whether these are the same 41 is not established.
- Later runs (11-12 20:54Z, 11-13 01:54Z and 11:13Z) reported 1,690 to 1,813 reused, because
  markers were restamped in sources with no errors; those episodes still read "ready".

After this PR the repair runs before planning, so the proven-current results are restamped
instead of replayed or re-sent. A V4.1-band episode whose MiniMax job is still pending is left to
that job.

**Owner checks.** The PR makes no LLM calls and enqueues nothing. The first locator run after
merge rewrites the three label fields on up to about 1,800 episode records in B2. Merging does not
deploy the Worker. Verify: the locator run summary's quality line shows
`locator-metadata-repaired` near 1,800 on that run and near zero afterwards; the run event's
`outcomes` agree; the `/admin/status` lane table's chapter-locator "ready" count falls to about the
genuinely new work. To stop the repair, set `CITYPODS_LOCATOR_METADATA_REPAIR=0` on the locator
workflow.

### 12.4 Lane submission caps

**Question.** The per-lane caps in `config/site_config.yml` `llm_lanes` (`reserved_write_units`,
`daily_write_units`, `max_queued_jobs`) came from a planning case of 800 meetings a day. Filled at
once, they would cost about 2.3 times the 85,000-row pace. This section sizes each lane from what
one meeting needs, then adds a separately stated allowance for the backlog the lane carries today.

Sources, all read-only:

- Workers Logs and Cloudflare GraphQL to 2026-11-13 ~13:20Z;
- run events to 23:00Z;
- the 2026-11-10 catalog snapshot.

The evidence tables are in `review/evidence/2026-11-11-llm-pipeline-throughput.md`, under "Lane
submission caps (R2-D)".

**Revision (2026-11-13 evening, after owner review).** The first version of this PR sized every
cap as 1.3 × the largest day submitted since 11-11. Those days were not demand:

- the locator's 743 and 527 were mostly registry replays of the stale-recipe episodes (§12.3);
- the sibling's 1,146 was the one-off re-plan after the anchor swap.

The caps came out 40 to 400 times the steady state. The owner chose two numbers per lane with
separate jobs, and that is what follows.

**Demand: new meetings.** Published per day: 4.7 (last 7 days), 6.2 (30 days), 6.0 (90 days),
7.2 (365 days). Over the last 90 days, daily counts have a median of 5, **p90 of 14** and a maximum
of 28. By family over 365 days: other 68%, council 22%, P&Z 11%.

**Demand: jobs per meeting.** From the 365-day snapshot of 2,616 meetings:

| Lane | Definition of one job | Share of meetings | Jobs per meeting |
|---|---|---:|---:|
| chapter-agenda | one call per meeting that needs generated chapters (no provider chapters, has an agenda) | 212 / 2,616 = 8.1% | 0.081 |
| chapter-locator | one call per meeting with a completed agenda; corrective resubmits measured at about 0 (errored counts flat at 75–79 across runs, no resubmit loop) | 200 / 2,616 = 7.6% | 0.076 |
| topic-tags:tagger | 1.18 batches per tagged meeting (measured 11-11/12: 425 jobs for 360 episodes; batches split by size, not chapter count) × the 63% of meetings with LLM tag candidates | 63% | 0.742 |
| r6-moments | one per eligible meeting (council or P&Z, with a transcript) | 556 / 2,616 = 21% | 0.213 |
| judge:anchor | 49.5% of meetings have judging subjects (mean 12.5, p90 29). One packet holds ~32 items (the 45k-token ceiling binds before the 60-item maximum). Items include escalation re-asks and the 5% all-tiers sample; the escalation rate is not logged separately, so ≤ 35% extra is assumed. Packets pack within one source and one pass, so a judged meeting costs ~1.2 packets (p90: 2) | 49.5% | 0.594 |
| judge:sibling | one sibling per subject, ~24.5 items per Nemotron packet. Since §12.6, Qwen3.8 takes the Nemotron-produced entries in packets of at most 10 items, so a judged meeting can need a packet on each slot: ~1.5 packets, both models together | 49.5% | 0.742 |
| judge:adjudicator | contested subjects (1.3% since the anchor change: 56 contested in 8,376 judgments, two per subject) plus the 3% calibration sample = ~0.5 items per judged meeting, which costs a packet about half the time | 49.5% | 0.247 |

**Reconciling the locator figure.** The first version used 0.7 locator jobs per meeting. That was
wrong: it counted every meeting with chapters, including the 64% whose chapters come from the
provider, and those are locator `not_applicable`. The lead's count is right. 200 of 2,613 meetings
have the locator completed, pending or still to run, and all 200 are meetings with a completed
agenda (198 completed + 2 pending; their locator status is 93 completed, 27 pending, 78 not yet
run).

**Supply.** Measured from `bundle_completed`, 02:15Z plus 9.1 h. Route capacity is the most each
route could take in a day at its limits and measured latency. Lanes share provider concurrency:

- NVIDIA (4) is shared by MiniMax (locator), Nemotron 3.5 Super (sibling, tagger) and Nemotron
  Ultra (agenda). Since §12.6 and §12.7, Gemma is no longer a sibling and V4.1's NVIDIA leg is
  stood down (`rpd: 0`).
- OrcaRouter (2) is shared by V4 Flash (locator, tagger, moments), GLM 5.3 (moments, adjudicator)
  and hy3 (agenda).

| Lane | successful / attempts | measured pace/day | route capacity/day |
|---|---|---:|---|
| sibling | 492 / 554 (89%) | 1,292 (Nemotron alone: 469 ok, ~1,230/day) | Re-derived for the §12.6 roster: Nemotron Super (NVIDIA) ~2,870 if alone, Kilo 200, OpenRouter 200; Qwen3.8 on Groq ~200k tokens/day at ≤ 4,500 tokens per packet = ~44 packets/day (40 outstanding at most). Gemma's ~370 is gone |
| locator | 345 / 347 (99%) | 906 | MiniMax 1,440 (1 rpm), V4 Flash 800 |
| agenda | 130 / 149 (87%) | 342 | Gemini 3.1 Flash Lite 2 × 500, Nemotron Ultra (NVIDIA + 2 × 200), hy3 |
| adjudicator | 29 / 36 (81%) | 76 | Re-derived for the §12.7 roster: GLM 5.3 (OrcaRouter) ~430; V4.1 on the two BeatAPI legs about 60–120 packets/day (§12.7); the NVIDIA V4.1 leg (~144) is at `rpd: 0` |
| anchor | 28 / 32 (88%) | 74 | 2 × 10,000 nominal; ~74 in practice (problem (b)) |
| tagger | 1 / 1 | 3 | Gemini 3.5 Flash Lite 1,000, Nemotron Super pool, V4 Flash |

**Row model.** Billed DO rows per day from Cloudflare GraphQL: 11-10 60,299; 11-11 28,940;
11-12 26,899; 11-13 27,019 by 13:20Z.

The check point is 14,785 rows on the coordinator's counter at 06:22Z. Of those, 8,779 are
logged `do_row_write_budget` deltas. The other 6,006 are one unlogged write at 03:47Z (problem
(c)), most likely the judge run's enqueue of ~1,049 jobs. The logged rows break down as:

- claimDispatchWindow 2,174, completeBatch 1,771, enqueueBatch 1,696;
- cancelBatch 703 (the one-off 240-job JEV cancellation);
- confirmPurge 570, purgePendingBatch 558, completePartial 534, retireConsumed 463;
- schemaRetry 209 (deploys);
- ackResults, recountQueuedJobs and authorizeRetry, about 100 together.

Through 13:19Z there were 1,281 successful calls out of 1,459 final attempts, in 653 bundles. The
Worker-side execution rows per successful call were:

| Execution phase | Rows per successful call |
|---|---:|
| Claim | 4.06 |
| Completion, including early-release partials | 4.36 |
| Retire / ack | 1.10 |
| Cleanup (purge + confirm) | 2.11 |
| **Total** | **11.6** |

Enqueue costs about 1.5 rows per write unit, which is `ROWS_PER_INGRESS_WRITE_UNIT`.

**What write units are.** A lane's "write units" (`3 + indexed models` per job: 4 for single-model
lanes, 5 for moments, 6 for agenda, 7 for the tagger) are a pessimistic currency that counts
enqueue only. Billed rows per admitted job come to about `1.5 × units + 12`: 18 for single-model
lanes, 19.5 for moments, 21 for agenda and 22.5 for the tagger. A fixed ~1,500 rows a day comes
from recounts and deploy schema retries. Check: on 11-12, 1,329 submitted jobs cost 26,899 rows,
or 20.2 per job including the fixed part.

**Rule (option 1).** Each lane gets two numbers with different jobs.

1. **Reservation (`reserved_write_units`): the guaranteed steady-state share.**
   - Jobs per meeting × 14 new meetings a day (the p90 day) × a headroom factor, rounded up to 10
     jobs, × units per job.
   - The headroom factor carries the priority for when rows are short: ×4 for the feeders (agenda,
     locator), ×3 for tagger and moments, ×2 for the judge lanes.
   - Headroom also covers days above p90 (the 90-day maximum, 28, is 2 × p90) and retries.
2. **Ceiling (`daily_write_units`; `max_queued_jobs` = two days of it).**
   - Reservation + a backlog-drain allowance.
   - The allowance is the lane's one-time backlog divided by a stated drain target: 2 days for
     feeders and moments, 21 days for the tagger, 7 days for the judge lanes.
   - The allowance is at least 100 jobs a day, so a recipe-change re-run can start without a
     config change. A planned large backfill raises one lane's ceiling for its duration.
   - The ceiling is bounded by measured route supply.

**One-time backlogs, re-measured at 23:00Z** (after #2676 removed the replayed locator backlog):

- **agenda:** ~50 jobs queued (49–54 at the last runs). The errored count is flat at 51 and is not
  resubmitted.
- **locator:** ~200 queued; nothing "ready" since #2676.
- **tagger:** 10,810 episodes ready × 1.18 = ~12,760 jobs (blocked by #2671).
- **moments:** 14.
- **judge:** the planner reports 11,839 subjects ready to plan and ~5,060 already pending at the
  Worker, about 16,900 not yet judged. That works out per role to:
  - anchor: 11,839 × 1.35 / 32 = ~500 packets;
  - sibling: 11,838 / 24.5 = ~480 packets;
  - adjudicator: 4.3% / 20 per packet = ~25 packets.

The whole catalog holds 145,783 judging subjects (11,120 meetings), which would be ~6,150 anchor
packets at 32 per packet. The planner's 16,900 says most of them are already judged or not eligible
(about 3,000 per run are reported `no_independent_anchor`). This was not reconciled subject by
subject.

| Lane | units/job | steady jobs/day (× 14) | headroom | **reserved** jobs (units) | backlog (jobs) | drain target | allowance | **ceiling** jobs (units) | queue | drain at the ceiling | rows at the ceiling |
|---|---:|---:|---:|---|---:|---|---:|---|---:|---|---:|
| chapter-agenda | 6 | 1.1 | ×4 | **10 (60)** | ~50 | 2 d | 100 | **110 (660)** | 220 | < 1 day | 2,310 |
| chapter-locator | 4 | 1.1 | ×4 | **10 (40)** | ~200 | 2 d | 100 | **110 (440)** | 220 | 2 days | 1,980 |
| topic-tags:tagger | 7 | 10.4 | ×3 | **40 (280)** | ~12,760 | 21 d | 610 | **650 (4,550)** | 1,300 | ~21 days (once #2671 is fixed) | 14,625 |
| r6-moments | 5 | 3.0 | ×3 | **10 (50)** | 14 | 2 d | 100 | **110 (550)** | 220 | same day | 2,145 |
| judge:anchor | 4 | 8.3 | ×2 | **20 (80)** | ~500 | 7 d | 100 | **120 (480)** | 240 | 5 days (~7 at today's 74/day supply, #2672) | 2,160 |
| judge:sibling | 4 | 10.4 | ×2 | **30 (120)** | ~480 | 7 d | 100 | **130 (520)** | 260 | 5 days | 2,340 |
| judge:adjudicator | 4 | 3.5 | ×2 | **10 (40)** | ~25 | 7 d | 100 | **110 (440)** | 220 | same day | 1,980 |
| remedy:p3 | 4 | — | — | 0 (closed research lane, unchanged) | — | — | — | 200 (800) | 800 | — | 3,600 |
| **total** | | | | **130 (670)** | | | | **1,540 (8,440)** | | | **31,140 + 1,500 fixed = 32,640** |

Before this PR the same columns read: reserved 16,116 units, ceilings 10,097 jobs, 49,600 units and
~195,600 rows. Every ceiling is within measured supply:

- The tagger's 650 is under Gemini 3.5 Flash Lite's 1,000/day primary.
- With the §12.6 and §12.7 rosters, the sibling's 130 is far under Nemotron's ~1,230/day.
- The adjudicator's 110 is under GLM 5.3's ~430/day plus BeatAPI V4.1's 60–120/day.

One sub-share is tight. The Nemotron-produced entries can only go to Qwen3.8, at ~44 packets a day
(40 outstanding). Those few drain at that rate whatever the lane ceiling.

**The tagger cap has no effect today.** The producer submits 0–1 jobs per run (#2671), so neither
number changes anything until that is fixed. Both are sized for the fixed producer.

**Worst case: every lane at its ceiling.** The Worker's global guards would stop admission at:

- 6,000 jobs (`MAX_JOBS_PER_UTC_DAY`);
- 38,400 units (`MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY`);
- 90,000 rows. The enqueue, claim and optional row stops all clamp to the account-safe stop,
  100,000 − 10,000 reserve, in `_enqueueRowStop` and its siblings.

With every lane at its ceiling, admission reaches 1,540 jobs, 8,440 units and ~32,600 rows, so
**none of those guards is reached**. The day sits at about 38% of the 85,000 pace.

Each lane also gets its reservation, and in fact its whole ceiling. Admission refuses a job when
`ingressWriteUnits + newlyAdmitted + job > 38,400 − _withheldReservationUnits(otherUnspent)`, where
`_withheldReservationUnits(u) = ceil(u × (1 − f))` and `f` = `_reservationBorrowFraction`: 0 with
more than 12 hours left in the UTC day, 0.5 with 6 to 12 hours left, 1 with 6 hours or less.

- The worst case for any lane is `f = 0`, so before 12:00Z.
- Every other lane is then already at its ceiling, and its unspent reservation is 0. If none has
  started, the unspent total is at most 670 units.
- The left side is at most 8,440. The right side is at least 38,400 − 670 = 37,730.
- So `ingress_write_budget_reserved` cannot refuse any lane below its ceiling at any hour.

**If ceilings are raised later.** At this lane mix (~5.5 units and ~20 rows per job), the 90,000
row stop is reached first, at about 4,400 jobs a day. The 38,400-unit guard would bind at about
7,000 jobs and the 6,000-job limit at about 120,000 rows. Neither the row stop nor the job limit
withholds reservations; only the unit guard does. So once the sum of the ceilings' rows exceeds
about 90,000 − ~2,600 (the reservations' rows), a lane's reservation is guaranteed in units but not
in rows. At that point the guard to change is the enqueue row gate, which would need to be
reservation-aware. Nothing needs changing today.

**The owner's two questions.**

1. *Why did agenda (300) and locator (1,000) differ, when each meeting needs one of each?*
   - Per meeting they do not differ: 8.1% of meetings need an agenda call and 7.6% a locator call.
     That is about one of each a day at the p90 day.
   - The first design took the locator's size from 743 and 527 submission days. Those were registry
     replays of mislabelled results (§12.3), not new work.
   - The first design also mis-stated the locator at 0.7 jobs per meeting, by counting meetings
     whose chapters come from the provider.
   - The small remaining gap has one cause. The locator also needs the agenda to have accepted
     items (68 meetings blocked with none) and a timed transcript (3 blocked), while the agenda
     needs only the agenda document.
   - Both lanes now reserve 10 jobs and have a 110-job ceiling.
2. *Why is the anchor so high when one call judges many subjects?*
   - One anchor call judges about 32 items, and half of new meetings have judging subjects (mean
     12.5).
   - The steady need is therefore about one packet per judged meeting. It is not 12.5 / 32 of one,
     because packets pack within one source and one pass. A p90 meeting (29 subjects plus
     escalations) needs two.
   - That is ~8 packets a day at the p90 day, reserved at 20.
   - The first design's 400 came from the post-swap re-plan day (291 submitted). The new ceiling
     of 120 drains the measured ~500-packet anchor backlog in about five days. Today the anchor's
     supply (~74/day) binds before its cap, because of #2672.

**The trade, for the owner.** Ceilings above the reservations are drain speed. Rows are the shared
currency: about 18 per single-model job and 22.5 per tagger job. With the worst case at ~32,600
rows there is room to drain faster. For example:

- Tagger at 1,000/day (its primary route's limit): drain ~13 days instead of ~21, for +7,900 rows.
- Anchor and sibling at 300/day each: drain ~2 days instead of ~5, for +6,300 rows.

Both together would leave the worst case near 47,000 rows, still with every lane getting its whole
ceiling.

**Judge per-run caps (`run_caps`, `judging.max_outstanding_packets`).** No lane sets
`max_dispatches_per_run`; it was removed from every lane on 2026-10-19. So `judge_run_caps` starts
unset, and the only per-run limit is `_apply_backpressure` (`citypods/judging/runner.py`). It
shrinks each role's cap to the room under `max_outstanding_packets` {anchor 240, sibling 800,
adjudicator 66}. That limit protects three things the Worker's per-purpose `max_queued_jobs` does
not:

- **Per-model fairness.** Sibling room is counted per model, so one slow model cannot take the
  whole lane.
- **Uncollected results.** The outstanding count includes completed but uncollected packets.
- **Planning work.** `_item_budget` bounds the transcripts a pass reads.

`_closed_llm_lanes` (`citypods/run.py`) already zeroes a cap when the Worker reports a lane closed.
**Recommendation: keep the outstanding-only limit, with no code change.**

The new ceilings change how the two limits interact:

- The anchor's queue cap (240) equals its outstanding limit.
- The adjudicator's queue cap (220) is above its outstanding limit of 66.
- Sibling's outstanding limit (800 per model, 1,600 together) is far above its new queue cap (260).
  A pass that tries to fill that room gets admitted up to the lane's daily units (130 packets).
  The Worker then closes the purpose, and the rest defer without staging a payload.
- On a day that starts with more than 260 sibling packets already queued, each submission is
  instead refused `purpose_queue_full`. That refusal does not close the purpose, so each refused
  packet's payload is staged for nothing.

Follow-up for the judge-lane owner: set `judging.max_outstanding_packets.sibling` to at most 130
per model. This PR does not touch the `judging` block.

**Adjacent problems found (not fixed here; one issue each).**

**(a) Tag producer submits about 0 jobs with ~10,810 ready (#2671).**

- *Measured:* tag runs on 11-11 and 11-12 queued 251 and 174 jobs. From 11-13 01:21Z, runs queue
  1, 1, then 0, while `ready` stays at 10,810 and `errored` jumps from 43 to 204. There are no
  `tag-llm-no-quota` or `tag-llm-stop` deferrals, and the Worker refused nothing (2 tagger jobs
  ingested by 06:22Z).
- *Code:* `citypods/stages.py` ~2401–2420. Only one episode per run reaches the dispatch branch.
- *Not established:* the cause. Suspects are the jump to 204 errored episodes, or a `ready` count
  that does not match the set the stage visits.

**(b) The Decisions endpoint's "User location is not supported for the API use" HTTP 400 blocks
the anchor for 6 hours (#2672).**

- *Measured:* both Gemini Decision routes ran 03:52–04:08Z (28 ok, ~1 s each). The 400 at 04:08Z
  was classified `route_unavailable`; the route was blocked until 10:07Z and blocked again at
  10:13Z. That leaves ~74 packets/day against 20,000 nominal.
- *Rule:* `classify.js` ~493–500, `decisions-model-unavailable`. Any message containing "not
  supported" maps to `route_unavailable`, scope route.
- *Cooldown:* `coordinator.js` ~8057–8062 blocks the route for `ROUTE_UNAVAILABLE_BLOCK_SECONDS`,
  default 21,600 s = 6 h.
- *Not established:* which egress location is refused, and whether a quick retry succeeds.

**(c) A 6,006-row write with no log line (#2673).**

- *Measured:* `rows_written_today` jumped by 6,006 between two consecutive `do_row_write_budget`
  events at 03:47–03:48Z, while the logged deltas sum to 8,779 of the 14,785 by 06:22Z. The
  platform GraphQL total agrees with the counter, so these are real billed rows.
- *Attribution:* by timing, the 02:33Z judge run's ~1,049-job enqueue (~5.7 rows/job).
- *Code:* the wrapper in `coordinator.js` ~8660–8700 logs only after public `async` prototype
  methods.
- *Not established:* the writer, or whether the line was emitted and then dropped.

A later concurrency check reproduced a separate attribution defect: overlapping async RPCs could
combine their writes in the first call's `do_row_write_budget` event. RPC-local log tallies now
retain each cursor's originating context and discard rolled-back counts; the persisted daily budget
is unchanged. This does not identify the writer of the 6,006-row event or prove its log was lost.

Also noted:

- `r6-moments` costs 5 units per job. Its config comment said 6, which is corrected here.
- The locator "stale-recipe backfill" is gone. #2676 (§12.3) showed those ~1,800 episodes needed
  a metadata repair, not LLM work.

**What to watch on day one** (merging deploys the Worker):

- **Rows.** Billed DO rows per day against 85,000 (GraphQL `durableObjectsPeriodicGroups`, plus
  the coordinator's `rows_written_today`). Expect them to fall from 27–29k, since admission now
  stops at the ceilings.
- **Lane closures.** `purpose_write_budget_exceeded` / `purpose_queue_full` per lane, from the run
  summaries' ingress lines. The judge lanes and the locator will close daily while they drain. A
  closure is a deferral, not a failure.
  - Sibling starts above its 260 queue cap, so expect `purpose_queue_full` refusals until it drains.
- **Queue depth per lane** (`python -m citypods.cli llm-ingress-status`), which should fall toward
  two days of ceiling.
- **Sweep collection** keeping pace with completions.

**To revert:** revert this PR's `site_config.yml` hunk, run `python scripts/compile_llm_lanes.py`,
and merge. Merging redeploys the Worker with the old caps. To drain faster without reverting, raise
one lane's `daily_write_units` (and its queue cap) by the trade figures above.

### 12.5 Slow route families: reasoning, output budget and the 780 s ceiling

**Owner brief.** Improve the success rates of OrcaRouter GLM, NVIDIA Gemma and Nemotron 3 Ultra
with reasoning control, output token reservation or output-length hints in the prompt, in addition
to raising the timeout to 780 s. Choose the best combination and implement it. Tables, the direct
calls and the pause log are in the
[evidence file](evidence/2026-11-11-llm-pipeline-throughput.md#slow-route-families-and-the-780-s-ceiling-r2-f-2026-11-13-to-11-14-review58-125).

**Where the time goes.**

| Family | Lane today | Reasoning share of output | Tokens/s p50 | corr(duration, output) | Lever that could apply |
|---|---|---:|---:|---:|---|
| GLM 5.3 Flash, OrcaRouter | judge:adjudicator | 92% | 81 | 0.81 | reasoning effort (thinking cannot be turned off) |
| Nemotron 3 Ultra (NVIDIA, Kilo, OpenRouter) | chapter-agenda | 73 to 76% | about 55 | 0.70 to 0.88 | reasoning off on NVIDIA |
| Gemma 4 31B, NVIDIA | none since #2678 | 0 | 8.9 | 0.15 | none: provider throughput |

Every slow request finished with `stop` under a 65,536-token budget, so none was cut by its
budget. GLM and Ultra are slow because they reason at length. Gemma is slow because the provider is
slow.

**Hypotheses and test.** H1: a reasoning control shortens calls without losing answers. H2: a
tighter `max_tokens` (16,384) bounds the calls. H3: a sentence asking for brief reasoning (under
about 4,000 tokens) shortens it. H4: some calls finish between 720 and 780 s. The plan was fixed
before the first call: 10 fixed samples per family (production successes from 236 to 706 s plus
jobs that timed out at 720 s), arms A0 to A3, each reply checked with the lane's production
validator, and a direct-call timeout of 840 s so the 720 to 780 s tail would show. Each family ran
on its own paused route.

**Results.**

- **Ultra on NVIDIA** (40 calls):

  | Arm | Finished / 10 | Valid |
  |---|---:|---:|
  | A0 control | 1 | 1 |
  | A1 reasoning off | 5 | 2 |
  | A2 16,384 tokens | 5 | 0 |
  | A3 length sentence | 2 | 1 |

  - H1 is partly true. Reasoning off returned 0 reasoning tokens and finished five times as often,
    but recall against the production answers fell on 2 of 3 comparable requests (line coverage
    0.86, 0.84, 0.44).
  - H2 is false. Three of the five finished calls ran out of budget with truncated JSON, and none
    was valid.
  - H3 is false. The model reasoned 6k to 11k tokens anyway.
  - H4: no call in any arm finished between 720 and 840 s. The first five samples timed out in
    every arm, including with reasoning off. That is provider queueing, not generation.
- **GLM on OrcaRouter:** not measured. Every call on 2026-11-13 returned 429 ("free model capacity
  is limited"), and the OrcaRouter daily pool was spent on 2026-11-14.
- **Gemma:** not tested (no lane, no lever).

**Decision.** This PR implements the parts the evidence supports:

1. **The 780 s ceiling, on the four slow reasoning routes only.**
   - Routes: `orcarouter_zai_glm_5_3_flash_free` and the three Nemotron 3 Ultra legs (NVIDIA,
     Kilo, OpenRouter).
   - The §7 timing set: `MAX_RESPONSE_SECONDS` 780, `FINALIZATION_RESERVE_SECONDS` 45,
     `LEASE_DURATION_SECONDS` 870.
   - Every other route now pins `response_timeout_seconds` explicitly. Ordinary routes stay at 720
     (or their lower WP2 value), and Gemma stays at 720.
   - The compile script refuses an unpinned route while the ceiling is above 720, and
     catalog-added routes get 720, so raising the ceiling cannot quietly lengthen other routes.
2. **A bounded result write.** The measured margin was broken by one B2 result PUT that took
   125.5 s. `RESULT_WRITE_TIMEOUT_SECONDS: 30` now aborts that write. An abort settles as a
   retryable `server_error`, and `validateConfig` requires it to be shorter than the 45 s reserve.
   The executor's start fence (`leaseCoversCall`) now also counts this write. Before, a call
   delayed by 429 retries or a slow payload read could start late enough to end exactly at the
   lease deadline, which left no time to store the result. That gap was already present at 720 s.
   Such a call is now `deferred_late` instead.
   Worst case: 10.7 s to claim + 30 s window + 780 s + 30 s write + about 2 s commit, about
   853 s ≤ 870 s lease < 900 s cron.
3. **Ultra's reasoning switch declared but unused.** `reasoning_controls.off` is set on the NVIDIA
   Ultra route, and no lane sets it, so requests are unchanged. It records a verified,
   working control. Enabling it is a one-line `llm_lanes` change once a recall evaluation
   (#2689) says the success gain is worth the shorter agendas.

**Rejected.** A tighter output budget (truncation, 0 of 5 valid), the length sentence (not obeyed),
reasoning off on `chapter-agenda` now (recall loss), and any Gemma change (no lever, no lane).
Untested in the first PR and left to #2689 (results below): GLM `reasoning_effort: low` on
`judge:adjudicator`, the Kilo and OpenRouter reasoning parameters, and the Ultra recall evaluation.

**Expected gain.** Small, as §7 estimated: about 25 more results a week from the 720 to 780 s tail.
The experiment saw no call finish in that band, so the gain may be lower. The cost is up to 60 s
more slot hold on each of the four routes' timeouts, about 28k slot-seconds a week (0.4%) by §7's
model. The larger lever
is #2689's GLM effort trial.

**Follow-up results (#2689, 2026-11-15; tables and pause log in the evidence file).** 34 direct
calls on paused routes: GLM 20, NVIDIA Ultra 10, Kilo 2, OpenRouter 2.

| Item | Result | Action |
|---|---|---|
| GLM `reasoning_effort: low`, 10-request sample | Reasoning tokens p50 27.6k to 1.7k; latency p50 411 s to 37 s (max 838 s to 86 s); valid 9 of 10 in both arms; verdict agreement with A0 140 of 160 items (87.5%), against 88% for production against A0. A1 leans lenient: 16 flips to "supported", 4 the other way (59 against 47 items supported of 160) | Declared `reasoning_controls.low` on the route; `judge:adjudicator` asks for `low` on `zai/glm-5.3-flash` |
| Ultra on NVIDIA, reasoning off, 10 new agenda requests | All 10 finished (16 to 127 s, 0 reasoning tokens). Line recall against production: mean 0.88, median 0.98, four requests below 0.9 (0.88, 0.80, 0.66, 0.50). Items: fewer in 7 of 10, more in 2. Valid 2 of 10 (production 3 of 10, both limited by the quote check) | Enabled after the golden agenda eval below |
| Kilo and OpenRouter Ultra, `reasoning_effort: "none"` | 0 reasoning tokens on 2 of 2 calls per route (5 to 15 s); the `reasoning: {effort: "none"}` fallback was not needed | Declared `reasoning_controls.off` on both routes; `chapter-agenda` uses it (below) |

The GLM change shortens the adjudicator's calls about 11-fold and removes its 720 to 780 s tail
(two of ten default calls ran over 780 s). Its cost is a lean toward "supported" of about 7 points
per item, which matters for a lane told to try to disprove each claim. Watch the adjudicator's
supported share and its agreement with the second family after deploy; to revert, delete the
`reasoning` entry for `zai/glm-5.3-flash` in `judge:adjudicator` and recompile.

**Golden agenda eval (2026-11-15; evidence file, results in
`evals/chapter-agenda/results/2026-11-15-nemotron-reasoning*.json`).** Ultra's agenda failures
are timeouts (NVIDIA leg 10 ok against 11 timeouts since 2026-11-12), so the owner asked for the
golden set (main 29 + holdout 24) on two candidates, each on its own paused NVIDIA route at 780 s.

| Arm | Timeouts / calls | Call p50 (max) | F1 main | F1 holdout | Valid main / holdout |
|---|---:|---|---:|---:|---|
| Ultra, reasoning off | 0 / 56 | 8 s (89 s) | 0.749 | 0.825 | 100% / 100% |
| Super 3.5 VL, default reasoning | 0 / 57 | 50 s (454 s) | 0.708 | 0.860 | 100% / 96% |
| Ultra, reasoning on (Sept. golden, re-scored today) | prod.: 11 / 21 on NVIDIA | 57 s | 0.750 | 0.840 | 100% / 92% |

Ultra with reasoning off is about equal to reasoning on (same main F1 and recall; holdout 0.015
lower, from precision), and none of its 56 calls timed out. That is this run's population (golden
agendas are mostly short; R2-F saw five reasoning-off timeouts from provider queueing on
2026-11-13), so the production timeout reduction is an outcome to verify after the change: watch
the agenda lane's Ultra timeout share against 11 of 21. Super is weaker on main and best on the
holdout, and keeps a reasoning tail. Recommendation: turn Ultra reasoning off on `chapter-agenda`
(`reasoning: {"nvidia/nemotron-3-ultra-550b-a55b:free": "off"}` in `llm_lanes`). The lane map is per model, so all
three legs change together, and all three have a verified off switch. Not a re-key: reasoning
controls are not in the agenda recipe hash. **Enabled in this PR** (owner, 2026-11-15):
`llm_lanes.chapter-agenda.reasoning`; revert by deleting that entry and recompiling.

**What this changes and invalidates.** Merging deploys the Worker with the new tuning and limits.
Nothing is re-keyed: response timeouts and reasoning controls are not in any recipe hash. Two
lanes' requests change: `judge:adjudicator` asks GLM for `low`, and `chapter-agenda` asks the
three Ultra legs for reasoning off. Watch after deploy:

- `chapter-agenda` Ultra timeout share (11 of 21 on NVIDIA before) and its agenda success share;
- `bundle_completed` success share on the four routes;
- successes with duration 720 to 780 s (WP7's verification);
- timeout share;
- invocation length against the 900 s cron limit;
- `structured_output_invalid`;
- result-write `server_error`;
- `deferred_late` count, which should stay near today's.

Reverts:

- Timing set: first put the four routes back to 720, in the same change or an earlier one. The
  compile script rejects a route value above the ceiling. Then set 720 / 90 / 840.
- The four routes alone: back to 720, with the 780 ceiling kept.
- `RESULT_WRITE_TIMEOUT_SECONDS`: remove it; the Worker falls back to 30 s.
- The Ultra control: delete it.

### 12.6 Judge siblings and free decision models

**Owner brief.** Remove Gemma from the sibling lane. Find a free decision model, from GLiDE 9B
or anything better, to serve as a sibling or as a second anchor. Add no paid routes. Inception
Mercury Decide was added as a candidate during the round. The evidence log has the raw counts
(2026-11-13 section).

**Gap at the start** (judge run at 10:33Z):

- `no_independent_anchor` 3,332: Google-produced entries, which the Google anchor cannot judge.
- `no_independent_sibling` 897: mostly Nemotron-produced entries. Once Gemma was excluded beside
  a Google anchor, Nemotron was the only sibling.
- Queued Gemma sibling jobs succeeded 4% of the time (Workers Logs, 2026-11-12 04Z to 11-13
  11:40Z):
  - AI Studio primary: 27 of 697.
  - AI Studio secondary: 28 of 665.
  - NVIDIA: 21 of 35.
  - Failures were mostly upstream 503s, 133 timeouts and 66 invalid replies.

**Free decision models surveyed** (OpenRouter catalog and vendor pages, 2026-11-13):

| Model | Free route | Verdict |
|---|---|---|
| GLiDE 9B / 27B (Fastino) | None. The hosted API serves 27B only, on paid pay-as-you-go plans with no confirmed free tier. No inference provider hosts 9B. | Not available free. 9B fits a 32 GB Mac (about 16 GB bf16), but the owner prefers that machine for ASR. |
| Inception Mercury Decide `:free` | Listed, but with no endpoint | 21 of 21 calls returned 404 "No endpoints found", 11:24Z to 14:19Z over three hours, about 0.15 s each. No 429 or 503 and no rate-limit headers. Not usable now. |
| Perplexity Decider V1.3 `:free` and Flash `:free` | OpenRouter `/api/alpha/decisions`, price 0, 262k context | Qualified (see the replay table). Qwen3.8-27B base, so family `qwen`. |
| Parallel decisions-fast `:free` | OpenRouter | Excluded: web-grounded by design. |
| Respan span-01-lite `:free` | OpenRouter | Excluded: yes/no behaviour scoring only. Returned 400 on our questions. |
| Other decision models (Gemini Decision on OpenRouter, JEV 1.13/1.14, others) | Paid | Not called. |

**Replay.** The fixed sample was 8 stored Gemini anchor requests and 6 stored JEV requests,
written down before the first call. There were 28 calls. Every call was accepted, none was
rate-limited, and none returned a web annotation. "Agree" means the same side of 0.5 on yes/no
questions; "Opposite" counts answers at opposite extremes.

| Reference vs candidate | Questions | Agree | Opposite | \|diff\| median / p90 | Decisive (cand / ref) | p50 latency |
|---|---:|---:|---:|---|---|---|
| Gemini vs Decider V1.3 | 431 | 86.1% | 3 | 0.081 / 0.326 | 70% / 58% | 1.6 s |
| Gemini vs Decider Flash | 431 | 83.5% | 3 | 0.082 / 0.351 | 63% / 58% | 0.5 s |
| JEV vs Decider V1.3 | 201 | 82.1% | 0 | 0.139 / 0.366 | 77% / 38% | 1.6 s |
| JEV vs Decider Flash | 201 | 83.6% | 0 | 0.126 / 0.342 | 71% / 38% | 0.5 s |

On the same 201 questions, Gemini and JEV agree 82.6%. Decider V1.3 is therefore as close to JEV
as Gemini is, and it is a qualified candidate. This measures agreement, not accuracy.

**What shipped (in shadow):**

- **Gemma 4 31B left `judge:sibling`.** Its stored judgments keep their identity.
- **Pending markers for a model the lane no longer lists are dropped.** A queued pending marker
  of a model the sibling lane no longer lists is dropped, as #2659 did for JEV (`_retired_role`,
  counter `retired_sibling_pending_dropped`). An unreadable marker waits.
- **Qwen3.8-27B (Groq, family `qwen`) is now active**, in slot `secondary` behind Nemotron
  (`primary`). Slots are tried in sorted name order, so Qwen judges only what Nemotron cannot:
  Nemotron-produced entries. It also takes a headroom share of rule subjects.
- **New `judging.max_outstanding_per_sibling` caps Qwen at 40 outstanding packets.** Its quota is
  about 200k tokens a day, against 800 for the purpose. Its packet ceiling is 4,500 estimated
  tokens and 10 items (the Groq minute budget is 7,000).
- **No new route.** Qwen uses the existing `groq_qwen_3_8_27b_primary`, which no other lane uses.

Qwen still has to re-qualify in shadow; review/49 lists the steps.

**Update 2026-12-22: Perplexity Decider V1.3 joined Qwen as a second sibling.** Qwen's Groq quota is
about 200k tokens a day, and its queue stood at 42 against its 40-packet limit in every `judge` run
checked from 2026-12-21 05:04Z to 2026-12-22 18:33Z, while the adjudicator queue stood at 9 to 15 of
66. Capacity still needs profiling: how many Nemotron-produced entries arrive a day, how many each
pool member finishes, and how close the lane runs to its daily job limit (806 of 837 at 18:33Z).

The Decider was scored against the 146 usable human labels of the #3246 cohort, stratum-reweighted.
At a tag vote threshold of 0.22 (the best fit on the strict labels, so optimistic): tags (n=102) 0.80
strict and 0.76 lenient, against 0.77 and 0.76 for Qwen; Nemotron-produced tags (n=17) 0.71 and 0.79,
against 0.63 and 0.63. At 0.5 the lenient figure falls to 0.67. Moments (threshold 0.5, all labelled
acceptable or better): 21 of 23 supported and 21 of 21 publishable, against 17 and 14 for Qwen. The
labels held no bad moment, so no moment threshold could be fitted. Recheck the tag threshold on new
labels.

GLM 5.3 Flash and DeepSeek V4.1 Flash also tied Qwen on tags, but they are the two adjudicators, so
using them as siblings would leave such an entry only one adjudicator. Gemini Decision 1 has the most
spare capacity but cannot be a sibling under the current anchor order: it is the first anchor, and
where it is not, the producer is a Google model.

**If more sibling capacity is needed, add Karpo (9B or 12B).** Both are independent of Nemotron and
Gemini (9B is family `qwen`, 12B `gemma`) and answer the same typed questions. It takes code:
`KarpoBackend.build`, the queued path's Karpo check in `compute/llm.py` and `explicit_batch_route`
all accept `judge:anchor` only, and it needs a vote threshold of its own. It runs as a delayed batch
(one launch per model per UTC day), answers only first-tier yes/no tag and moment questions, and
draws on the Karpo monthly budget (review/59).

**Second anchor (recommendation, issue
[#2674](https://github.com/BashfulBits/city-meeting-podcasts/issues/2674)).** Perplexity Decider
V1.3 would cover the Google-produced entries. The Worker cannot reach it today, for two reasons:

- **The AI Gateway slug cannot reach the decisions path.** The `openrouter` slug maps to
  `https://openrouter.ai/api/v1`, and both `/alpha/decisions` and `/api/alpha/decisions` through it
  returned 404. A custom gateway provider is needed (an owner step).
- **The judging code assumes one anchor.** It keys every anchor decision on one primary model, so
  a per-entry anchor choice is needed.

The request shape is JEV's `systemone` body with `decisions`-style key mapping. Size the route at
about 200 requests/day: the OpenRouter 1,000 RPD is shared with production's free routes, which
used 120 to 300 requests a day from 2026-11-10 to 11-13.

**Queued Worker jobs.** The Worker checks lane membership only at enqueue and at retry admission,
not at claim, so Gemma's already-queued sibling jobs (142 outstanding at 10:33Z) keep dispatching
on the Gemma routes. Their answers are no longer collected. The jobs are not harmful, but they
waste Gemma route attempts and DO rows. Cancelling them is optional. If the owner wants to cancel
them, do it as for JEV (evidence log, 2026-11-13 01:33Z):

1. List `state/llm_deferred_index/pending/google/gemma-4-31b-it/`.
2. Read the job ids.
3. Send them to `/v2/jobs:cancel-batch`.

That is an owner-approved production write, and this round did not do it.

### 12.7 Adjudicator after DeepSeek V4.1 on NVIDIA

**Where V4.1 Flash is served, and how well** (AI Gateway, 7 days to 2026-11-13; Workers Logs,
2026-11-12 04Z to 11-13 11:40Z):

| Provider route | Free | Result |
|---|---|---|
| NVIDIA `deepseek-ai/deepseek-v4.1-flash` | yes | Adjudicator: 2 of 4 calls succeeded, p50 598 s. Chapter-locator, from queued pre-WP8 jobs: 0 of 58, mostly 720 s timeouts. Gateway: 5 x 200 and 2 x 500. |
| BeatAPI `deepseek-v4.1-flash-free` (two accounts, `tier: backup`) | yes | Gateway: 47 x 200, 2 x 524, 2 x 429, 1 x 503. p50 95 s, p90 246 s. Workers Logs: 1 of 1 adjudicator call. |
| OpenRouter, Kilo (`deepseek-v4.1-flash`, `-1017`) | paid only | Not used. |
| Airforce `deepseek-v4.1-flash` | listed today; 1 rpm for the whole account | No route. Not probed: production does not route through Airforce, but a 1 rpm account is too small to carry a lane. |
| SiliconFlow V4.1 | free tier needs Chinese real-name verification | Not usable. |

**Providers are retiring V4 Flash.** NVIDIA retired v4-flash-0731 and v4-pro in September and now
lists only V4.1. BeatAPI `deepseek-v4-flash-0731-free` returned 404 four times this week. OrcaRouter
still serves V4 (1,155 x 200) but has no V4.1.

**Decision (shipped).** DeepSeek V4.1 Flash stays the second adjudicator:

- The NVIDIA leg is stood down (`rpd: 0`, dated). Restore it after a rate-probe run shows it
  answering.
- The two BeatAPI legs carry the model. JEV, which they used to yield to, is retired.
- V4.1 Flash is now used only by `judge:adjudicator`; `remedy:p3` is closed.

No replacement was forced, because BeatAPI V4.1 is healthy at adjudication volume: 66 outstanding
at most, about 60 to 120 packets a day.

**Queued V4.1 jobs.** No cancellation is needed. A queued V4.1 job is pinned to the model, not to
the route, so with the NVIDIA route paused it claims a BeatAPI route instead.

**Comparison left to the lead.** If BeatAPI V4.1 degrades, a replacement must come from a family
other than `zai` (GLM, adjudicator 1) and `nvidia`/`qwen` (siblings). The free candidates are
GPT-OSS-120B on Groq (family `openai`) and MiniMax. Choosing between them needs a small replay on
their production routes, which this round may not call:

1. Take the fixed sample of about 20 stored contested-plus-calibration adjudicator packets.
2. For each candidate, measure:
   - acceptance and quote-check pass rate;
   - agreement with GLM on the same packets;
   - p50 and p90 latency;
   - 429 and timeout rates.
3. Pick the candidate with the higher quote-check pass rate, and use latency to break a tie.

### 12.8 Decisions API for tagging (recommendation)

Not now. Issue [#2675](https://github.com/BashfulBits/city-meeting-podcasts/issues/2675) has the
full reasoning and an offline experiment. In short:

- **No evidence span.** A decision call returns probabilities only. Tag candidates need an
  evidence span and timestamp, which the judges quote-check, so a span finder would have to follow
  each call.
- **Multi-select means 38 questions.** A `choice` question returns one letter, so multi-select
  needs one yes/no question per taxonomy tag. That is about 4,300 tokens of questions per chapter.
- **It competes with the anchor.** The two Gemini Decision projects are the anchor's routes. Our
  estimate, not a measurement: 800 meetings x about 8 chapters x about 10,000 tokens is about 64M
  tokens a day, roughly 45% of the two projects' combined minute budget.
- **No independence gain.** The tagger's primary is already Google.

The useful variant is a decision model as a **pre-filter** that narrows the 38 tags per chapter
before the chat tagger. It would cut tagger tokens without changing who produces a tag. Test it
offline on a free decision endpoint that production does not use, and do not use Gemini Decision.

### 12.9 Free decision models as judges: Mercury Decide, Perplexity Decider, sibling capacity

#### Mercury Decide: no provider serves it

The id and the path are right; OpenRouter has no endpoint behind them.

- **Catalog.** On 2026-11-13 23:2xZ and again on 11-14 09:2xZ, `inception/mercury-decide` is in
  neither `/api/v1/models` listing. `GET /api/v1/models/<id>/endpoints` returns `endpoints: []` for
  `inception/mercury-decide:free`, for the paid `inception/mercury-decide`, and for the dated
  `inception/mercury-decide-20260930:free`.
- **Calls** (one tiny synthetic request each, no transcript text):

  | Id | Path | Status and body |
  |---|---|---|
  | `inception/mercury-decide:free` | `/api/alpha/decisions` | 404 "No endpoints found for inception/mercury-decide:free." |
  | same | `/api/v1/chat/completions` | 400 "…is a decisions model and cannot be used with the chat/completions endpoint. Use the /api/alpha/decisions endpoint instead." |
  | `inception/mercury-decide-20260930:free` | `/api/alpha/decisions` | 404, the same message (the dated id resolves to the free id) |
  | same | `/api/v1/chat/completions` | 400, the same message |
  | `inception/mercury-decide:free` (11-14 09:21Z) | `/api/alpha/decisions` | 404, unchanged |

  The chat path recognizing it as a decisions model proves the id is valid; the 404 means no
  provider is listed. It is not a data-policy filter on our key: the paid listing is empty too, and
  the error carries none of OpenRouter's privacy-setting wording. With the 21 calls of 12.6 it has
  failed every time for about 22 hours.
- **Elsewhere.** Inception's own API serves only chat models (and is winding down, ending
  2026-12-28). Baseten serves Mercury Decide, paid only, so it is out of scope.
- **Owner action.** None now; no account setting would change this. Re-probe the endpoint listing
  if OpenRouter lists a provider again; the wiring below would take it with one more route.

#### Perplexity Decider V1.3: wired as the second anchor, paused until one owner step

**Why the custom provider.** The AI Gateway `openrouter` slug maps to `https://openrouter.ai/api/v1`,
and the decisions endpoint is `https://openrouter.ai/api/alpha/decisions`. Through the slug,
`/alpha/decisions` and `/api/alpha/decisions` both return 404 (12.6), there is no
`/api/v1/decisions` alias (404, 2026-11-13 23:20Z), and the Worker sends every
provider through the gateway when one is configured. So the route needs a custom gateway provider.

**Owner step (initial configuration).** Register custom AI Gateway provider `custom-openrouter-api`
with Base URL `https://openrouter.ai/api` (as for `custom-beatapi`). The initial configuration set
`openrouter_pplx_decider_v1_3_free` to `rpd: 40` in `config/provider_limits.yml`, moved
`perplexity/pplx-decider-v1.3` from `eligible_models` to `models` (after Gemini) in
`judge:anchor`, and recompile.

**Enabled 2026-11-14 (owner decision).** The owner registered the gateway provider (custom provider
slug `openrouter-api`, reached as `custom-openrouter-api`; the operations token has no AI Gateway
Edit permission, so this stays an owner step), and the route went to `rpd: 40` with the Decider in
`judge:anchor.models` after Gemini. Mercury Decide was pulled by its provider and is not pursued.

**What is in place.**

- **Worker shape `openrouter_decisions`** (`api_shapes.js`). JEV's `{model, state, questions}` body
  with the `decisions` key map and `noul` criteria dropped, Bearer auth, usage from
  `input_tokens`/`output_tokens`, and every asked answer required. No status rewriting: OpenRouter's
  4xx are ordinary, so the generic classification applies. `classify.js` is unchanged.
- **Current route and quota configuration (2026-11-19).** The free route
  `openrouter_pplx_decider_v1_3_free` uses provider `openrouter`, with route-level overrides for the
  custom gateway slug and decisions endpoint. Its daily allowance comes from the shared
  provider-wide 1,000-RPD pool; the old `openrouter_decisions` provider block and route `rpd: 0` are
  removed. Catalog 2026-11-14: one endpoint (Perplexity), prompt and completion price 0, 262,144
  context.
- **Python.** `DeciderBackend` (JEV's questions and parser, the 45,000-token packet ceiling, output
  reservation 1). Family `qwen`: the Decider is a Qwen3.8-27B checkpoint.
- **Anchor per entry** (`families.anchor_for`). Each entry's anchor is the first active anchor
  model independent of its producers. Gemini keeps every entry it judges today; the Decider takes
  only Google-produced entries. The runner, adjudication and the dirtiness check all use the
  entry's own anchor; siblings and adjudicators exclude that anchor's family. A Google-produced
  entry then has the Decider (`qwen`) as anchor, Nemotron (`nvidia`) as sibling and GLM (`zai`)
  or DeepSeek as adjudicator. A queued packet of either active anchor is kept; the pass counts
  `second_anchor:<model>`.
- **Unchanged.** Independence rules, the shadow mode, per-model statistics (the report keys anchor
  cells by model) and every stored judgment.

**Sizing.** OpenRouter's free models share 1,000 requests a day per account after the qualifying
credit purchase. At the time of the 2026-11-14 decision, route-level ceilings totaled 480 rpd
(including this route's 40); on 2026-11-19 those individual ceilings were removed and replaced by
the provider-wide 1,000-RPD pool, shared with this route. The account had used 179 of 1,000 by
09:2xZ on 11-14. The
Google-produced backlog is about 7,400 subjects, about 310 anchor packets of about 32 items; steady
state is about 2 subjects a day. The anchor lane's ceiling (12.4) is 120 packets a day, which the
Gemini anchor's backlog fills. So the runner packs a later anchor's packets first in each pass
and lets them take at most a quarter of that pass's anchor run cap (`LATER_ANCHOR_SHARE`, counter
`run_cap_share:<model>`): **30 of the 120 packets a day**, which drains the backlog in about ten
days. If the owner prefers, the lane ceiling can instead grow by 30; this PR does not change lane
caps.
**Update 2026-12-26 (maintainer):** the share is replaced by
`judging.later_anchor_packets_per_run: 36`, at most half a pass's anchor room, and the anchor
waiting limit rose from 120 to 160 packets. The shared provider pool admits all OpenRouter calls up to 1,000/day, subject to each route's
RPM, concurrency, and normal provider availability.

**Re-qualification** follows review/49: probes, the 2% stability sample, and agreement with the
Gemini anchor on entries both may judge, before any verdict counts. A decision model is not added
as a sibling: the sibling backend asks for quoted reasons, which a decision model cannot give, and
the Decider shares Qwen's family.

#### Sibling capacity: Qwen keeps up once rule subjects stay out of its slot

The first run after #2678 (00:33Z) sent 78 sibling packets to Nemotron 3.5 Super and 36 to Qwen.
Most of Qwen's were rule subjects: rule subjects balanced across both slots by headroom, so they
filled Qwen's 40-packet room and the Nemotron-produced entries, which only Qwen may judge, waited.
**Fix:** rule subjects now use the first slot with an independent model, like every other entry
(`runner._sibling_pool`), so the `secondary` slot holds only entries no earlier slot can judge.
A subject that already has a judgment or a queued packet from an independent sibling keeps that
sibling, so rule subjects Qwen took before are not asked again of Nemotron.

Producer mix of judge subjects (records snapshot 2026-11-10):

| Producer family | All subjects | Published ≤ 30 d | Published ≤ 90 d | Sibling | Anchor |
|---|---:|---:|---:|---|---|
| rule | 158,783 (94.1%) | 1,163 | 3,473 | Nemotron | Gemini |
| google | 7,383 (4.4%) | 60 | 129 | Nemotron | Decider (none while paused) |
| nvidia | 1,421 (0.8%) | 4 | 32 | Qwen | Gemini |
| deepseek | 1,064 (0.6%) | 11 | 12 | Nemotron | Gemini |

- **Qwen.** Groq allows about 200k tokens a day; a sibling packet is about 6,000 tokens for up to
  10 items, so about 33 packets (330 items) a day. Nemotron-produced entries need about 1,900 items
  (1,421 subjects x about 1.35) for the backlog, about 6 days, then about 0.2 subjects a day.
- **Nemotron** takes all other entries. Its routes ran at 97–98% success (12.6); the sibling lane's
  ceiling (12.4, 130 packets a day) binds before its routes do.
- **No other sibling is needed.** The candidate kept in reserve is MiniMax M3.1 Flash on NVIDIA
  (family `minimax`, 358 of 373 locator calls succeeded), but it shares NVIDIA's 1 rpm with the
  locator.
- **Expected counts.** `no_independent_sibling` about 0: every producer family in the snapshot has
  an independent sibling, and no producer family is unknown. `no_independent_anchor` stays at the
  Google-produced count (3,191 in the 00:33Z run) until the Decider route opens, then about 0.

OpenRouter requests for this package: 6 model calls (5 Mercury, 1 path check at `/api/v1/decisions`), plus catalog,
endpoint and key reads. Evidence: [evidence file, "Free decision models"](evidence/2026-11-11-llm-pipeline-throughput.md#free-decision-models-and-sibling-capacity-2026-11-14-review58-129).

### 12.10 Tag producer stall and the anchor's six-hour block

#### Anchor six-hour block (issue #2672)

**Diagnosis.** Google refuses a request with HTTP 400 "User location is not supported for the API
use." when it arrives from a location the Gemini API does not serve. AI Gateway logs for
`google-ai-studio`, 2026-11-13 00:00Z to 11-14 08:58Z (636 requests), give a clean split: all 19
Google 400s came from the Gateway's HKG colo, and every Google request from HKG got that 400. No
other colo got it. The refusal follows the Cloudflare location the scheduled invocation ran in, not
the key or the model. Both keys failed in the same second each time, because one bundle carries
both routes.

The Worker's Decisions classifier matched "not supported" as a withdrawn model
(`decisions-model-unavailable`, `route_unavailable`). The coordinator then blocked each route for
`ROUTE_UNAVAILABLE_BLOCK_SECONDS` (6 h). So the anchor worked for a few minutes after each block
lapsed, until the next HKG invocation, and then stopped for six more hours. The same refusal on
the chat Gemini routes (Gemma 4 31B, Gemini 3.1 Flash Lite) fell through to the generic 4xx rule and
failed the job as `request_defect`: 6 jobs on 2026-11-13.

**Fix (#2672 PR).** A rule `google-location-unsupported` in `classify.js` matches this message on
any route whose provider is `gemini`, on both API shapes. It is checked before the Decisions
classifier's "not supported" rule and before the generic 4xx fallback. It returns
`upstream_capacity` with scope `route`:

- The attempt is `retryable_error`, and the job requeues on the upstream-capacity budget (8).
- The coordinator gives the route the seconds-scale Google availability cooldown (at most 5 s)
  that Google's 500 and 503 already get, not the saturated 60 s-to-a-day ladder.
- The route health ladder counts it in the capacity class. Two consecutive refusals put the route
  on rung 1 (60 s), and each failed half-open probe climbs to 300 s, 900 s and 3600 s. A success
  clears it.
- A genuine "model not available / not supported to this key" 400 still matches
  `decisions-model-unavailable` and still stands the route down for 6 h.
  `ROUTE_UNAVAILABLE_BLOCK_SECONDS` is unchanged.

**Not fixed here: where the calls leave from.** The repo has no placement hint or egress pin for
any route. Cloudflare runs cron invocations wherever capacity is free, and the earlier Gemma
investigation (`review/evidence/2026-10-23-gemma-availability.md`) reached the same location limit.
Pinning Google traffic to a supported region would remove the refusals rather than absorb them.
That is a Worker-wide placement change for every provider, so it is recommended separately in
issue [#2682](https://github.com/BashfulBits/city-meeting-podcasts/issues/2682).

**What to watch after deploy.**

- `gemini_decision_1_*` claims continue within minutes of a geo 400, with no six-hour gap.
- `bundle_completed` shows the refusal as `upstream_capacity` and `retryable_error`, not
  `route_unavailable`.
- `route_health` escalations for these routes stay on rungs 1 to 2.
- Anchor packets per day: about 100 calls in the 33 h measured, against 2 x 10,000 rpd.

### 12.11 Lane reservations split from the daily row cap by ratio

**Question.** The owner asked that the §12.4 caps adjust on their own as feeds and meetings per
day grow, without a config change each time. A first version (feed-count scaling of the §12.4
meetings/day rule) was replaced on review by a simpler rule: keep the ratios tested in §12.4, but
size the total to what the Worker can admit and execute within the daily row cap, and let lanes
borrow unspent reservation late in the day. Live probes get a small fixed pool.

**Change.** The production lanes no longer state `reserved_write_units`, `daily_write_units` or
`max_queued_jobs`. Each states only a `reservation_ratio`: agenda 10, locator 10, tagger 40,
moments 10, anchor 20, sibling 30, adjudicator 10 (the §12.4 reserved jobs, in the same
proportions). `remedy:p3` is marked `live: true` with ratio 1. A shared `llm_lane_budget` block in
`config/site_config.yml` holds the row model (1.5 rows per write unit, 12 execution rows per job,
1,500 fixed rows a day), `live_reservation_jobs` 100 and `queue_days` 2. The row cap is
`DO_ROWS_ENQUEUE_STOP` in `config/dispatch_tuning.yml` (90,000), read from that one place; a
missing value fails the compile. `citypods/compute/llm_lanes.py` computes:

- live lanes split the 100-job pool by their ratios among themselves (`remedy:p3` alone gets all
  100), and the pool's rows (jobs × rows per job) come off the row budget first;
- for the other lanes, k (jobs per ratio point) solves sum of ratio × k × rows per job = row cap −
  fixed rows − live rows, where rows per job = 1.5 × units per job + 12;
- reserved jobs = floor(ratio × k); `reserved_write_units` = jobs × units per job;
- `daily_write_units` = the sum of all reservations (every lane may borrow up to the whole day);
- `max_queued_jobs` = `queue_days` × the lane's reserved jobs (× the largest lane's if it is 0).

The client (`load_lanes`) and `scripts/compile_llm_lanes.py` share this code. Adding or removing a
lane, or changing a ratio, re-splits every reservation on the next compile; nothing else needs an
edit. A further live lane shares the same 100 jobs. Mixing ratio and stated-cap lanes, `live`
without a ratio, and an all-zero ratio set are rejected.

**Result at 90,000 rows.** Live pool 100 jobs (1,800 rows); k = 33.80; 4,494 jobs, 23,046 units,
~89,997 rows.

| Lane | §12.4 reserved / daily / queue (units) | §12.11 reserved units (jobs) / daily / queue |
|---|---|---|
| chapter-agenda | 60 / 660 / 220 | 2,028 (338) / 23,046 / 676 |
| chapter-locator | 40 / 440 / 220 | 1,352 (338) / 23,046 / 676 |
| topic-tags:tagger | 280 / 4,550 / 1,300 | 9,464 (1,352) / 23,046 / 2,704 |
| r6-moments | 50 / 550 / 220 | 1,690 (338) / 23,046 / 676 |
| judge:anchor | 80 / 480 / 240 | 2,704 (676) / 23,046 / 1,352 |
| judge:sibling | 120 / 520 / 260 | 4,056 (1,014) / 23,046 / 2,028 |
| judge:adjudicator | 40 / 440 / 220 | 1,352 (338) / 23,046 / 676 |
| remedy:p3 (live) | 0 / 800 / 800 | 400 (100) / 23,046 / 200 |

The reserved total goes from 670 to 23,046 units. `remedy:p3` is still closed until
`config/remedy.yml` admits its routes; until then its 400 reserved units are withheld from the
other lanes before 12:00 UTC and released to them by the borrow schedule after.

**Worker clamp and borrowing.** The Worker's admission budget is now
min(`MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY`, reserved total), in `_maxIngressWriteUnitsPerUtcDay`
(`effectiveIngressWriteUnits` in `write_budget.js`). Without it, the ~15,000 units between the
reserved total and the 38,400-unit guard would be first-come and could reach the row stop before
the reserved lanes spent their share. With it, a lane exceeds its reservation only by borrowing:
`_reservationBorrowFraction` releases none of the other lanes' unspent reservations with more
than 12 h left in the UTC day, half with 6 to 12 h left, and all of it in the last 6 h. A map with
no reservations leaves the guard unchanged. The worker tests cover borrowing at 00, 12 and 18 UTC
against the clamped budget.

**Guards.** The compiler still fails if the reserved total exceeds
`MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` or the reserved jobs exceed `MAX_JOBS_PER_UTC_DAY`, and now
also if the rows exceed the row cap or the live pool leaves no rows. Raising
`DO_ROWS_ENQUEUE_STOP` rescales every non-live lane; past about 120,000 rows the 6,000-job guard
fails the compile first.

**What this does not do.** The reserved rows equal the enqueue stop, which also counts execution
rows, so a day that spends every reservation reaches the stop near its end. That is the design:
the stop, not an extra margin, bounds the day. `DO_ROWS_ENQUEUE_STOP` was previously only a code
fallback (it was kept out of Cloudflare vars by the 64-variable limit); it is now declared in
`dispatch_tuning.yml`, compiled into `dispatch_tuning.json`, with the same value.

**Reported in jobs (2026-11-14).** `/v2/stats` `ingress.by_purpose[].daily_quota` used to be the
shared ceiling (`daily_write_units`, the same for every lane) divided by the lane's units per job.
So every lane showed close to the whole day, and the lanes added up to about 40,500 "jobs" against
a plan of 4,494. It is now the lane's own reservation in jobs (`reserved_write_units` ÷ units per
job). `percent_used` is the lane's charged write units over its reserved units, because admission
charges 3 + models per job, which can differ from the planned units per job. A lane past 100% is
borrowing. A new
`ceiling_jobs` gives the most it can reach by borrowing, and `ingress.reserved_jobs_total` is the
sum of the reservations (4,494 with today's config). `write_units` is unchanged. The retired
`topic-tags:prelabeler` and `topic-tags:prelabeler-shadow` lanes still showing in the operator's
desktop widget came from the widget's own hard-coded fallback table, not from the Worker, which
lists only the registered lanes.

### 12.12 Placed egress for Google calls (#2682)

**Problem.** Section 12.10 absorbs Google's HTTP 400 "User location is not supported" (seen only from
the HKG colo, 19 of 636 logged AI Studio requests) but does not stop it; each refused Decisions call
still costs about 15 s and a retry.

**Why a placement hint alone is not enough.** Cloudflare's placement (`placement` in
`wrangler.jsonc`) moves only fetch handler invocations. The dispatch runs in the cron handler,
which runs wherever Cloudflare starts it, and the provider calls leave from there.

**Change.** The Worker gets a placement hint (`gcp:us-east4`) and a service binding to itself
(`PLACED_EGRESS`). For the providers in the `PLACED_EGRESS_PROVIDERS` var (default `gemini`),
`callAiGateway` sends the request to the Worker's own fetch handler on the private path
`/__placed_egress` (`src/placed_egress.js`). That invocation runs at the placed location and makes
the upstream call from there, streaming the reply back unchanged. The hop:

- needs the ingress bearer token in its own header (constant-time check), and answers 404 otherwise;
- forwards only to `gateway.ai.cloudflare.com` or `generativelanguage.googleapis.com` over HTTPS
  (SSRF gate), with `redirect: manual`;
- costs the same one subrequest per call as the direct fetch, and the callee has its own CPU budget;
- logs a `placed_egress` line with route, status, the hop's entry colo and any `cf-placement`
  header. Neither proves where the upstream call left from.

Placement is Worker-wide, so the ingress API (`/v2/*`) also runs near the hint from now on. The
other providers' calls still leave from the cron colo, as before.

**Rollback.** Set `PLACED_EGRESS_PROVIDERS` to empty (stops the hop, keeps placement) or remove the
`placement` block (ingress back to nearest colo). Both are config-only and deploy on merge.

**Verify after deploy.** Cloudflare's docs do not say outright that a self service binding call is
placed, so the deploy is the canary. AI Gateway logs record the colo each request entered the
gateway from (the measure used for #2672): after deploy, Google requests should show only colos near
the hint, with no 400 "User location is not supported". `gemini_decision_1_*` latency and other
providers' latency should be unchanged. If Google requests still come from cron colos, the self
binding is not placed. That is no worse than before (12.10 still absorbs the refusal), and the next
option is a separate placed egress Worker.

### 12.13 Tag producer stall (#2671)

**Symptom.** From the 2026-11-13 01:21Z tag run, the producer queued 0 to 1 tagger jobs per run
and reported 204 errors, against 174 to 251 queued and 37 to 54 errors on 11-11 and 11-12. The
funnel still said about 10,810 `ready`. Two separate things are behind those figures.

**Cause 1: the drop (fixed here).** Every one of the 204 errors is the structural recovery gate's
refusal ("LLM terminal retry limit or structural recovery gate blocks this recipe"). The chain:

- On 2026-11-12 the Worker's oversize reaper (`claim_failed_oversize_jobs`) failed 331 queued jobs
  as `unadmissible`, meaning over every live route's learned ceiling: 60 at 01:17 to 01:32Z, 270 at
  11:59 to 13:01Z, and 1 at 17:14Z.
- The deferred sweep recorded those failures as `structural_blocked` markers. A read of 520 markers
  written 11-12 20Z to 11-13 02Z found 258 tag markers with `terminal_reason: unadmissible`, and all
  258 name a job id from those reaper events.
- The refused tag requests were 120,063 to 185,560 estimated input tokens (median 174,145). That is
  above the tagger's batch target for its primary, Gemini 3.5 Flash Lite: 218,875 tokens at ratio
  2.15 is 101,802, and 93% of that is 94,676. The producer still admitted them because the
  Nemotron routes' static ceiling (249,027 at ratio 1.0) fits them. The Worker sizes with learned
  values: admission ratios, size exclusions, and an OrcaRouter DeepSeek V4 Flash prompt-cap
  estimate of 69,855 in the 11-11 stats cache. By those values no live route took them.
- The reaper's comment says the producer then re-plans the work smaller. The tagger did not. Its
  batches are deterministic, so every run rebuilt the same recipes. The producer's own recovery
  context still found a fitting route generation unchanged, so the gate refused every one.

**Fix.** `llm_tag_suggestions` catches the backend's refusal. If the recipe's marker records
`structural_blocked` / `unadmissible`, it re-plans instead of raising:

- Several chapters split at the chapter boundary nearest the middle of their transcript text.
- A single chapter's timestamped segments are halved. Each half keeps the chapter id, title and
  agenda evidence.
- Each part goes out under a new child recipe, `<recipe>-replan-<i>-<digest>`. A part that is
  refused again splits again. A single segment that is still refused is a `payload-too-large`
  (oversized) deferral, not an error.
- Results merge to one suggestion per chapter and tag: the most confident part's, with the other
  parts' evidence appended up to eight items.
- Other gate refusals, such as an exhausted retry budget, still raise.
- The marker is read only after a refusal, so a normal submission makes no extra storage read.

The marker's own `recovery_disposition` already reads `await_eligible_generation_or_rebatch`, and
the judge runner re-plans the same way (Slice 3a). Nothing in the Worker, the lane caps or
`compile_llm_lanes.py` changes.

**Cause 2: the `ready` figure (not changed here; issue
[#2686](https://github.com/BashfulBits/city-meeting-podcasts/issues/2686)).** The about 10,810
`ready` episodes are not work the stage skips by mistake today, and they did not cause the drop:
the same figure (10,816) stood on 11-11 and 11-12, while those runs queued normally.

- In the 2026-11-10 record snapshot, 10,681 episodes with chapters carry a stored tag fingerprint
  computed under the lane's previous primary, Gemini 3.1 Flash Lite. The primary changed in
  0deb798e on 11-04.
- The census and the lane prefilter recompute the fingerprint with the current route, so they say
  `ready`. The global queue held 19,451 and 19,428 candidates.
- The tags completion marker hashes the stored fingerprint, so it stays clean. Those runs skipped
  19,196 episodes as `completion-cache`.

Whether a primary-model change should re-tag the catalog (about 10,700 jobs) or be treated as
throughput only is an owner decision, set out in #2686.

*Resolved 2026-11-14 (owner) and implemented 2026-11-16:* a primary-model change is throughput
only. `tag_inputs_current` is now the one question the census, the lane prefilter and the stage's
triage ask, and it accepts a stored fingerprint computed under any of the lane's models or a
retired primary (`TAG_RETIRED_PRIMARY_ROUTES`). The ~10,800 episodes read `reused`, so the tag
`ready` figure falls to genuinely new work (episodes with chapters and no resolved recipe). The
judge census had the same defect: it called every episode with candidates `ready` for all three
roles (~16,200 each) while a pass visits only episodes `judge_episode_dirty` selects (~900). It now
asks that same question; an episode without a transcript is `blocked`.

**Deploy.** Python only. Merging does not deploy the Worker, and nothing needs a production
action: the blocked markers stay as the audit record, and the producer routes around them.

**What to watch.**

- On the first tag run after merge, `errors` falls from about 204 toward the 37 to 54 of 11-11 and
  11-12. Those are gate refusals of recipes whose retry budget is `exhausted`, which this PR leaves
  alone.
- `queued` rises by up to about 200 jobs, now under `-replan-` child recipes.
- `tag-llm-oversized` rises by the parts that cannot split further.
- No new `claim_failed_oversize_jobs` events for `-replan-` recipes. If some appear, the
  next run splits those parts again.

### 12.14 `/v2/stats` lists only what can be scheduled

**Symptom.** `claim.last_empty_diagnostics.candidate_frontiers` still carried
`typesafe/jev-1.13` at a 2026-11-11 position, `model_aliases` still named the stood-down JEV and
GLM routes, and a route that stopped being called kept the request count of its last day.

**Causes.**

- The claim's scan cursor is per model, and it is cleared only when a scan reaches the end of that
  model's queue. A model whose every route is stood down (`rpd: 0`, the catalog's paused-route
  convention) is never scanned, so its cursor stayed in memory and was written to the scheduler row
  by every claim. The last empty claim's diagnostics are also persisted, so a route paused after
  that claim stayed in them until the next empty one.
- `_canonicalModelAliases` added every route's names, stood down or not.
- `routes.all[].rpd_count` returned the ledger value without comparing its `rpd_day_key` to the
  route's current day (the pacing code does compare).

**Change (`coordinator.js`, no schema or config change).**

| Output | Rule |
|---|---|
| Claim: the cursor map | Drops a model with no route that is neither stood down, deleted nor under a route or provider pause. Costs one scan restart at the head of that model's queue when a route returns, which "reached the end" already does |
| `claim.last_empty_diagnostics`, `claim.last_diagnostics` (`?detail=1`) | Read through the same rule: cursors by model, `routes.route_concurrency`, `route_capacity` and `route_health` by route, `provider_concurrency` by provider. Aggregate `rejections` stay. A pause hides the entries while it lasts and resuming brings them back |
| `model_aliases` | A stood-down route contributes none of its names; a declared alias is dropped when the model it resolves to (following chains) has no route left that is not stood down. Follows the configuration only, so a probe pause does not flap the list. Scheduling does not read this list |
| `routes.all[].rpd_count` | 0 when `rpd_day_key` is not the current day in the route's reset timezone; `rpd_day_key` stays the ledger's own value |

On the compiled catalog the only model without a schedulable route is `typesafe/jev-1.13`, and
the alias list loses 7 names (JEV's three, and the route ids of the three other stood-down
routes). `routes.all` still lists every ledger row, stood-down and `in_catalog: false` ones
included, because it is the inventory used to find them; those rows now carry the corrected count.
The plain and `?pending=1` stats differ only in the per-lane `pending` counts, and both carry the
filtered claim diagnostics and aliases; `routes.all` is served by `?routes=1` and `?detail=1`.

**Tests.** `test/stats-route-hygiene.test.js` (all six fail on the old code). **Deploy.** Merging
deploys the Worker. **Revert.** Revert the commit; nothing else changed.

## 2026-11-30 queue-floor reconciliation

The operator widget showed `judge:sibling`, `judge:adjudicator` and `chapter-locator` pending at a
20–30 floor. `/v2/stats` matched the stored rows exactly (65 queued = 26 + 21 + 18; per-model
sums agreed), so the counts were right and the work was genuinely stuck. Four separate causes:

1. **A late daily 429 spent a shared pool for a whole day.** `own_rpd` in `authorizeRetry` raises
the route's `rpd_count` to the provider's pool size and blocks the pool until the next reset. An
   OrcaRouter request already in flight when 2026-11-30 rolled answered at 00:00:00.5 UTC with a
   daily-class 429, so the new day's ledger opened at `rpd_count 800/800` after 12 claims and
   `blocked_until 2026-12-01T00:00:05Z`, blocking GLM and every sibling OrcaRouter route
   (DeepSeek V4 Flash, HY3) for 24 h. A daily 429 inside the first ten minutes of the reset is now
   read as the previous window's answer: it applies a bounded retry (`min(retry-after, 10 min)`)
   and leaves the day's ledger alone. A later daily 429 still spends the pool.
2. **The NVIDIA GLM route was compiled but unreachable.** `nvidia_z_ai_glm_5_3_flash` declared
   `model: z-ai/glm-5.3-flash` with no `model_key`, so the compiler keyed it under a model
   (`z-ai/glm-5.3-flash`) that no lane policy names; every lane asks for
   `zai/glm-5.3-flash`, whose list held only OrcaRouter and the two stood-down BeatAPI legs. The
   route was in `routes_by_id`, free, healthy and unusable. It now carries
   `model_key: zai/glm-5.3-flash`, so adjudicator and tagger traffic can fall back to NVIDIA
   (rpm 1, concurrency 1, `reasoning_effort: low`). A new test fails any compiled route that is on
   no model's route list. One compiled consequence: with the model now grouping routes that verify
   different methods (`json_object` on OrcaRouter, `json_schema` on NVIDIA), the model-level method
   no longer applies and the two unverified, stood-down BeatAPI GLM routes resolve to BeatAPI's
   provider default, `prompt_only`. Re-verify that method before either route is served again.
3. **Rows whose lane dropped their model were immortal.** 26 `judge:sibling` jobs on
   `google/gemma-4-31b-it` dated from before 2026-11-13, when the lane removed Gemma. Ingress
   rejects such a job today, but the model still has live catalog routes, so
   `_reconcileUnroutableJobs` correctly left it alone and no claim spent the lane's budget on it.
   `_reconcileRetiredLaneModels` now fails those rows (`terminal_reason: retired_lane_model`, at
   most hourly, one 500-row page) so the producer rebuilds the work under Nemotron/Qwen.
4. **A job whose every route refuses it had no backstop.** Fixes 1–3 remove the causes of this
   stall, not the next one: a job whose lane is intact and whose models are compiled can still be
   unclaimable forever when every route it fits is blocked, cooling or at its daily cap — exactly
   the `chapter-locator` rows on `deepseek/deepseek-v4-flash` (OrcaRouter blocked by cause 1, the
   only BeatAPI V4 Flash leg cooling after 404s). `_reconcileUnroutableJobs` only handles a job
   with no route at all, and no producer re-plans a job it believes is still being worked, so the
   row waited forever. The claim now fails it (`terminal_reason: route_stranded`) once every route
   it fits has refused it for `ROUTE_STRAND_AFTER_SECONDS` (604800, one week; `0` disables).
   The interval is `jobs.stranded_since`: written by the first claim that observed every route
   refusing the job and cleared by any claim that can route it again, so it measures continuous
   refusal rather than queue age. Queue age alone is explicitly not enough — a job queued behind
   real work for a week has proven nothing about its routes, and failing it on the day they reach
   the day's cap would cancel work for the backlog alone. The check rides on the routes and
   per-route gates the claim has already computed, so it reads no extra rows; a model the capacity
   ranking drops entirely (every route at its cap, so its jobs are never read) is probed at the
   head of its queue on an hourly cadence that other lanes' candidates cannot postpone.

Not changed: DeepSeek V4 Flash and V4.1 Flash are distinct logical models. The aliases only map
provider-prefixed spellings to a canonical name (`orcarouter/deepseek-v4-flash` →
`deepseek/deepseek-v4-flash`); nothing maps V4 Flash to V4.1 Flash, so the locator's V4 Flash jobs
cannot use the BeatAPI V4.1 routes. Its headroom is OrcaRouter (shared 800/day pool) plus one
BeatAPI V4 Flash leg, which was cooling after 404s at the time of the reading.

**Evidence.** `?detail=1` claim diagnostics at the reading: `candidate_jobs 29`, `chosen_jobs 0`,
`rejections.route_capacity 52`, gates `wait:route_blocked` on the two Gemma routes, and
`oldest_queued_age_ms` 23.5 days. **Deploy.** Merging deploys the Worker; the 26 Gemma rows retire
on the first claim after that. **Revert.** Revert the commit; the retirement leaves typed failed
rows, and no schema changed.

## 2026-12-02 OrcaRouter daily-429 corroboration

**Symptom.** Six `r6-moments` jobs sat queued for 8.4 h while
`orcarouter_zai_glm_5_3_flash_free` read `rpd_count 800/800` in a day that had ingested 191 jobs
across all lanes. The derived pool total also gated `orcarouter_deepseek_v4_flash_free` on
`wait:provider_requests_per_day`, so one route's counter had stood down all three OrcaRouter
routes until the next UTC reset.

**The 800 was not a request count.** `authorizeRetry`'s `own_rpd` case assigns
`rpd_count = max(route.rpd, provider pool limit)` — 800 either way — to mean "the shared pool is
spent" (`coordinator.js`, `case "own_rpd"`). The day's real OrcaRouter traffic was 9 successful
calls and 2 failures across the three routes (GLM 3 + 1, DeepSeek V4 Flash 3, HY3 3 + 1). A
one-token request to `z-ai/glm-5.3-flash-free` on the project key answered 200 at 18:04:43Z with
no `retry-after` and no rate-limit headers; a genuinely spent daily pool answers
`free_rate_limited` with a wait to 00:00 UTC, as it did on 2026-11-09.

**Cause.** One 429 at 09:48:50Z. `orcarouter-daily-window` matched on `free_rate_limited` plus
`retry-after > 120` alone, so any long wait — a capacity or size refusal, or a response about a
different window — spent the pool. The 2026-11-30 grace window only covers the ten minutes after
a reset, and 09:48Z is outside it. The 429's own wait is not exposed by any stats endpoint, so
whether it pointed at the reset is unknown; the Durable Object's ledger check below holds either
way, because 4 of 800 requests had been made on the shared pool.

**Change (`classify.js`, `coordinator.js`; no schema or config change).**

| Piece | Rule |
|---|---|
| `orcarouter-prompt-cap-size` | `free_rate_limited` with the `err_free_prompt_cap` metadata reason, real size wording in the message (a size noun with "too long/large", a "prompt/context/input length" phrase, or an exceeded maximum — not any message that happens to say "prompt"), or an input at/above the route's learned cap is `request_defect` **regardless of Retry-After**. Previously a cap 429 carrying a header fell through to the daily rule |
| `orcarouter-daily-window` | `own_rpd` only when the wait corroborates. Where the caller knows our own share of the pool it decides: that share must be at its limit. Otherwise (the executor's edge call, which has no ledger) the Retry-After must land within 15 min of the next 00:00 UTC |
| `orcarouter-minute-window` | `own_rpm` for a wait of 1–120 s (unchanged class, now explicit) |
| `orcarouter-prompt-cap` | The original headerless cap signal (`free_rate_limited` with no `Retry-After`), unchanged |
| `orcarouter-unconfirmed-wait` | Any remaining `free_rate_limited` (a long wait that misses the reset, with our pool far from its limit) is `own_rpm`: bounded route buffer, no pool spend |
| `authorizeRetry` `own_rpd` | For a provider with a shared pool, the ledger is the veto: when `providerDailyUsed` is below the pool limit the route takes the same bounded retry as the reset-straggler path and the day's ledger is left alone. Providers without a pool (Gemini's per-model daily quota, whose message names the daily metric) are unchanged |

**Residual risk, not fixed.** The executor classifies at the edge (`index.js`), where the ledger is
not available, so a midnight-aligned 429 is still read as daily there; the Durable Object's veto is
what protects the pool. OrcaRouter traffic outside this Worker (same key, other tooling) stays
invisible, so a genuine shared-pool exhaustion caused by another consumer now costs bounded
retries and route buffers — growing with `throttle_streak` — instead of a day-long stand-down of
every sibling route. That is the intended trade: the false positive costs three routes a day; the
false negative costs a few probes. Each probe is an ordinary attempt result, so it spends the head
job's transient retry allowance: a pool genuinely spent by another consumer can therefore fail that
job instead of deferring it to the reset. Making a vetoed probe a deferred outcome that does not
spend the allowance is the follow-up (the executor decides the outcome, not `authorizeRetry`), and is
deliberately not part of this fix.

**Evidence.** `?routes=1` at 18:01Z: GLM `rpd_count 800 / rpd 800`, `capacity 0`,
`blocked_until null`; DeepSeek `rpd_count 5`; `route_failures` GLM `own_rpd` count 1 at
09:48:50Z. **Tests.** `test/classify.test.js` (reset-aligned daily, unaligned long wait, pool
corroboration and veto, cap-with-header both by message and by input size) and
`test/coordinator.test.js` (OrcaRouter `own_rpd` with an empty pool share keeps `rpd_count` and
takes a bounded wait; with the share at its limit it spends the day). **Deploy.** Merging deploys
the Worker; a route already pinned at 800 stays pinned until the next reset, so the rows blocked
by the 2026-12-02 event clear at 00:00 UTC. **Revert.** Revert the commit; no schema changed and
the ledger values written by the old rule are ordinary rows.

**Update 2026-12-27: Kimi K3.2 Flash joins the `secondary` sibling pool.** Qwen's daily token cap
(179,755 of 180,000 used when checked, 101 Qwen jobs queued) left queued judge questions waiting for
days. Candidates were asked the 158 labelled questions of the second #3246 set directly, with the
stack's own prompt and schema; stored answers served for the current judges. Stratum-weighted
accuracy, lenient / strict label cut:

| Judge | Accuracy | Bad items caught | Differs from Gemini |
|---|---|---|---|
| Kimi K3.2 Flash | 0.86 / 0.82 | 0.98 / 0.78 | 0.18 |
| Nemotron (primary sibling) | 0.82 / 0.81 | 0.89 / 0.75 | 0.17 |
| Qwen3.8 (137 answered) | 0.75 / 0.70 | 0.70 / 0.58 | 0.24 |

Kimi against Qwen: +0.10 lenient (95% interval -0.01 to +0.23) and +0.11 strict (0.00 to +0.24);
against Nemotron about even. Limits of the test: only the 60 tag questions separate judges much
(nearly all moment items are good), the calls did not go through the dispatcher, and the route had
no production history. Kimi left 21 of 160 questions unanswered on the first pass and answered all
on one re-ask. Qwen stays in the pool. The pool still judges only what Nemotron cannot, and subjects
that already have a recorded or pending sibling keep it, so queued Qwen packets are not moved.
Also tried, and not added: Reflection Beam (strict 0.69, daily limit used by chapter locator),
Intellect-4 (rate-limited); DeepSeek V4.1 Flash and GLM 5.3 Flash are the adjudicators. MiniMax M3.1
Flash and Step 5 timed out, and Mistral Large 4, Ling 3.2 Flash, ERNIE 5.5 Flash and Hy4 Flash were
refused as retired or not free.
