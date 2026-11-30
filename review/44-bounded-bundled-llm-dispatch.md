# review/44 — Bounded bundled LLM dispatch with Durable Objects

**Maturity: L3 dev-ready · authored 2026-08-17, matured to L3 2026-08-17 · proposed parallel
successor to the R10 Worker**

Owner: dispatch Worker maintainers. Scope: a new `workers/llm-dispatch-v2/` deployment, the
`citypods.compute` dispatch client, and GitHub workflow configuration. The existing
`workers/llm-dispatch-proxy/` remains the production transport until this design meets its canary
and parity gates.

## Demand model

This design exists because the dispatch Worker was invoked ~126,000 times on 2026-08-17. That
figure needs unpacking before it can drive any capacity decision, because taken at face value it
implies a scale of problem this design doesn't actually solve.

- **~126k is Worker HTTP invocations, not LLM calls.** Real LLM calls that same day, per Cloudflare
  AI Gateway: **~2,600 measured by 18:00** (~18 hours in), extrapolating to roughly **3,000–3,500/day**
  at that pace — and Worker invocations crossed the 100,000/day Workers Free ceiling within that
  same ~18-hour window. The acute breach happened fast, driven by submission rate, not a full day's
  accumulation.
  - **Inferred cause (needs confirmation against Workers Logs before being treated as fact): a
    backfill.** `reset-agenda-chapter-state.yml`
    ([f54e4d9](https://github.com/BashfulBits/city-meeting-podcasts/commit/f54e4d9)) clears
    `agenda_text_artifact_key`-less records so the pipeline rediscovers agendas and chapter lanes
    "submit their normal Mistral and Gemini jobs" again — almost certainly the backfill in
    progress. Combined with v1's ingress path — one synchronous POST per `InferenceJob` — a bulk
    rebuild of chapter/tag records plausibly explains the ~126k/~2,600 gap.
  - **Correction from review/43's own measured request-shape model: don't assume it's all
    ingress.** review/43's production request-shape table (`enqueue`/`dispatch`/`poll` at a given
    jobs/day rate) found polling — not enqueue — is the dominant share of Worker-request volume at
    scale: **~60% of the request budget at 50,000 jobs/day**, from the existing ~2.5-polls-per-job
    `JobHandle` reconciliation sweep (automated, run as part of normal pipeline operation — distinct
    from ad hoc manual/interactive polling). The Workers Logs breakdown in Verification must
    therefore split invocations by `enqueue-batch` vs. `poll-batch` vs. cron-dispatch, not assume
    ingress is the whole story. This directly changes Phase 1's scope below: batching enqueue alone
    may not resolve the incident if reconciliation polling turns out to be the larger share.
- **Steady-state dispatch target: ~5,000 LLM calls/day** (near-max sustained submission rate at
  today's usage). This is **not the real provider-side ceiling** — see below — it's a working
  planning number for how much this design needs to *reliably sustain*, not the most it could ever
  need to admit.
- **Real aggregate free-route capacity is abundant, not scarce.** Summing `config/provider_limits.yml`:
  29 free routes with an explicit `rpd` total **66,620 requests/day**; a further 8 free Mistral
  routes carry only `rpm` (no daily cap encoded — nominally hundreds of thousands/day at full
  utilization). review/41's narrower 4–6-route mental model is stale; the catalog now spans 9
  providers (Gemini/Gemma, Mistral, Groq, SambaNova, SiliconFlow, Z.AI, OpenRouter, Kilo, OpenCode).
  **Routes are not the constraint on growth toward more cities.** This independently corroborates
  review/43's own 2026-08-14 measurement of **66,120/day** aggregate free-tier capacity (~46/minute)
  against which it found "provider rate limits are roughly 23x from binding" — two separate analyses
  landing on the same number, ~5 days apart, as the route catalog grew slightly.
- **The real Free-tier bottleneck is Cloudflare's own per-invocation Worker CPU limit (10ms) and
  the shared DO SQLite row-write/request budget (100,000/day)**, both of which scale with jobs
  actually dispatched — independent of whether cron-pull or a Queue triggers the dispatch. This is
  why "Why cron pull, not Queue" below is reasoned from CPU/SQLite cost, not from provider capacity.
  review/43 derived the equivalent v1 ceiling precisely: **Worker requests (100,000/day) bind around
  ~20,000 jobs/day "at today's request shape"** — i.e. before batching enqueue/poll — which is
  consistent with why a backfill submitting jobs one-at-a-time blew past the daily ceiling in hours,
  not days.

This reframes what "success" means for this design: it is not trying to raise LLM throughput toward
providers' real ~66,620+/day ceiling. It is trying to (a) stop v1's un-batched ingress path from
generating one Worker invocation per job created, which is what actually broke the Free-tier request
ceiling today, and (b) sustain a paced ~5,000/day dispatch rate reliably within Cloudflare's Worker
CPU and DO SQLite budgets, with a documented, numbered trigger for when those Free-tier budgets —
not provider quota — become the limiting factor.

## Decision

Build an opt-in, cron-pull Durable Object (DO) scheduler. Each existing one-minute Worker cron asks
the DO for one paced dispatch window. The DO atomically leases up to four LLM jobs and returns a
route-local plan with a safe relative `wait_ms` and auditable absolute `not_before_at` for each. The
Worker waits without busy-polling, starts every request whose planned time falls in the next 25
seconds, stores its results in B2, and reports every actual provider attempt in one completion call.
It uses stable provider idempotency keys where available and makes an unsupported provider's
post-start crash state explicit. R2 and Cloudflare Queues are not used by v2.

The design has two goals, in order:

1. Stay within every Workers Free daily ceiling with explicit configuration guards while getting
   useful parallel LLM throughput from each executor invocation.
2. Reduce race-prone coordination to one serialized scheduler and a small, fenced protocol.

This is a maintainer-directed parallel design deviation from review/43's staged "B2, batch API,
then choose Paid Workers or a DO" sequence. It does not accelerate or alter the legacy transport.
It creates an independently deployable v2 path, allowing selected GitHub workflows to migrate and
to roll back future submissions without losing accepted v2 jobs.

**2026-08-26 maintainer-directed admission correction.** Cross-model FIFO and an arbitrary queue
lookahead optimize fairness, not useful Free-tier throughput: a Mistral backlog can hide work for
an independent, healthy model pool. V2 therefore materializes each job's canonical allowed-model
membership (including an explicit model with no configured route yet), ranks model pools from the
small live route ledger, and probes only a bundle-sized candidate set from each. The benefit is that
the DO's expensive exact token/lane calculation runs
only where capacity is likely available; the cost is one or more small SQLite index writes per job
at enqueue and their removal at lease. The configured 5,000-job/day ingress cap retains write
headroom for that trade-off. This does **not** adopt V1's `model_routing` fallback: model membership
comes only from the caller's own `allowed_models` after aliases are resolved.

**2026-08-26 review fixes.** Code review of the admission correction above found three gaps,
fixed before merge:

- *Oversized-job starvation.* `_modelsForQueuedJob` now omits a canonical model from a job's index
  membership when every one of that model's currently configured routes has a smaller
  input/output context limit than the job's own token estimates (checked independent of live
  RPM/RPD/TPM/`blocked_until` state, which fluctuates and must never exclude a job from the
  index). Without this, a handful of oversized jobs land at the head of that model's bounded
  `MAX_JOBS_PER_MODEL_CLAIM` candidate window and stay there forever — `routesEligibleFor`'s live
  check always returns empty for them, so `claimDispatchWindow` re-reads the exact same unclaimed
  rows every tick, and a smaller, perfectly dispatchable job queued behind them is never even
  read. A job left with no fitting model at all falls through to the existing `__unroutable__`
  sentinel, exactly like a malformed/unknown-model policy already does.
- *Stale indexed priority.* A `trg_jobs_priority_sync` SQLite trigger now propagates a direct
  `jobs.priority` edit into `job_models.priority`. `job_models.priority` was otherwise set once, at
  enqueue/backfill time; the documented operator recovery/testing path above ("a direct edit
  through Cloudflare's dashboard Data Studio or `wrangler dev`'s Local Explorer SQL Studio") would
  otherwise silently never change admission order, since the index row already exists and backfill
  never revisits an already-indexed job.
- *Repeated queue-head migration work.* `claimDispatchWindow` captured the maximum SQLite
  `jobs.rowid` at rollout, then advanced `scheduler.job_models_backfill_cursor` only through that
  finite range, instead of the former `NOT EXISTS` queue-head scan, which could repeatedly revisit
  repaired rows as a large historical backlog drained. Both this and the legacy `retryable`-state
  recovery migration completed in production and their code was retired 2026-08-28 — see "Retired:
  the rollout compatibility migrations" below.

## Why cron pull, not Queue or a queue object

The initial v2 design used a Queue for a durable DO-to-Worker handoff. That is unnecessary when the
existing Worker cron is retained: its next invocation is already the bounded, independent execution
event. The DO neither starts a Worker nor waits for model latency.

The Worker must not claim work by deleting or overwriting a B2 queue object. A DO update after a
Worker reads a manifest but before it invalidates it could discard a newer ready set—the same
lost-work shape as the earlier agenda race. The DO's SQLite transaction is the sole claim point.

There is therefore no B2 queue-manifest read or write. A Worker performs one `claimDispatchWindow`
RPC; B2 is only prompt/result storage. The DO ranks the small set of model pools by live free
capacity and asks an indexed model queue for only a bundle-sized candidate set, so a blocked route
prefix cannot hide later eligible work or force an unbounded read of the global queue.

### Cron pull vs. a Cloudflare Queue push, reasoned from the actual bottleneck

This tradeoff was reopened and re-closed with numbers, because it's tempting to assume a Queue
would raise the achievable dispatch ceiling. It doesn't, and the reasoning matters enough to spell
out rather than assert:

- **What a Queue would need to buy:** either more successfully-dispatched LLM calls/day, or relief
  on Worker/DO request budget.
- **What it can't buy:** more calls than providers will accept — moot here, since real aggregate
  route capacity (~66,620+/day, see Demand model) is already roughly 15x the ~5,000/day target.
  Provider throughput was never the limit.
- **What it also can't buy: relief on the actual binding costs.** DO SQLite row-writes (lease,
  `attemptStarted`, `completeBatch`, cleanup) and Worker CPU-per-invocation are incurred per
  dispatched job under *either* transport — a Queue-triggered executor invocation does the same
  JSON/route work and writes the same rows as a cron-triggered one. A Queue's separate 10,000-op/day
  allowance doesn't touch either ceiling.
- **What it costs instead:** a new product surface, at-least-once delivery semantics layered on top
  of the fencing already built for cron-pull, a DO→Queue write that isn't atomic with the DO's own
  SQLite transaction (an outbox problem — bounded by the existing lease-reap fallback, but still
  added surface), and DLQ handling.

Cron-pull's ceiling (`MAX_BUNDLE_JOBS × 1,440 ticks/day`) is not route-constrained; it's
Worker-CPU- and DO-write-constrained, and a Queue doesn't relieve either constraint. **Decision:
keep cron-pull.** The `MAX_BUNDLE_JOBS=4` / `MAX_BUNDLES_PER_UTC_DAY=1,000` values below were chosen
conservatively, not derived from real route pacing — e.g. Gemma routes at 30 RPM could pace ~12
calls into one 25-second dispatch window; the config allows 4 — because they may instead be close
to a real Worker-CPU ceiling per invocation (review/43 measured v1 at ~8ms CPU for a single-job
dispatch against the 10ms Free-tier limit). v2 offloads most of that per-job bookkeeping into the
DO's own SQLite transaction — a separate CPU budget from the executor Worker's — so the executor's
CPU should be materially lower than v1's per-job cost, but this must be **profiled on the actual v2
code**, not assumed (see the profiling gate under "Bounded initial configuration").

**review/43's superlinearity finding is a signal to profile for, not an assumption to import
unchanged.** review/43 profiled v1's batch concurrency directly and found cost **superlinear above
N≈2**: N=1→N=2 followed the predicted ~0.90ms/operation rate, but N=2→N=3 cost ~2.8ms/op — three
times the rate — and N=3 ended up *worse per-request* than N=2, from GC/live-set pressure of holding
multiple resident canonical records **simultaneously**. That mechanism is specific to how v1
processes a batch — with the whole batch's records resident together — and does not automatically
transfer to v2's architecture, where **all queueing and pacing is handled by the DO's claim plan,
not by the executor holding a bundle in memory at once**. Unit 6's executor reads each job's B2
payload *after* that job's paced `wait_ms` elapses, one at a time within its route lane; across
lanes, peak resident-payload count at any instant is bounded by the number of *concurrently active
lanes*, not by `MAX_BUNDLE_JOBS` itself, if each lane releases a job's payload/response references
before starting its next paced job. This is a real architectural difference from v1's measurement,
and it's still worth checking, not assuming either way: profile `MAX_BUNDLE_JOBS = 4, 8, 12` **as a
function of both total bundle size and route diversity** (e.g. 8 jobs across 2 routes vs. 8 jobs
across `MAX_CONCURRENT_ROUTE_LANES` routes) to see whether GC pressure tracks peak concurrent
residency or total bundle size within the lane-count ceiling below — if it's the former, v2 may have
materially more headroom than v1's N≈2-3 wall suggests for `MAX_BUNDLE_JOBS` *itself* (many jobs per
lane, sequenced), even though the number of *concurrently active lanes* is now a hard platform
ceiling, not a free variable (see immediately below). This does not change the decision to keep
cron-pull either way; the real target is ~5,000/day, comfortably reachable even at a modest bundle
size across 1,440 daily ticks.

> **Superseded 2026-10-23 (maintainer-approved deviation): `MAX_CONCURRENT_ROUTE_LANES` is now 6.**
> The one-slot margin below is replaced by an explicit gate: `scheduled()` starts dispatch and
> cleanup together, but cleanup (one connection at a time -- its two B2 deletes are sequential)
> waits until dispatch has fewer than six lanes open, i.e. until the first lane settles when
> dispatch runs all six. `validateConfig` now rejects only more than 6. Cleanup ticks (every
> `CLEANUP_INTERVAL_MINUTES`) therefore start later when six lanes run; they never queue behind
> them. Unproven: whether a Worker-to-DO call counts toward the 6, which this gate also covers
> for cleanup's DO calls but not for in-lane `attemptStarted`/`authorizeRetry` calls.

**Cloudflare's per-invocation connection limit hard-caps route diversity per bundle — this is a
platform fact, not a profiling variable.** Every Worker invocation — Free and Paid alike, this does
not improve with a plan upgrade — may have **at most six outbound connections simultaneously waiting
for response headers** (`fetch()`, KV, Cache, R2, Queues, TCP sockets, and — treated conservatively
here since Cloudflare's docs don't explicitly confirm or exclude Durable Object binding calls from
this accounting — DO RPCs too). [Workers limits
docs](https://developers.cloudflare.com/workers/platform/limits/). A seventh concurrent connection
attempt is **queued, not rejected**, until a slot frees — so this cannot crash a request, but it
silently reorders execution relative to what the DO's claim plan assumed: the whole reason
`claimDispatchWindow` computes a precise `wait_ms`/`min_inter_request_gap_ms` per route lane is to
respect each route's real RPM pacing, and a platform-level connection queue that delays a lane's
start past its planned time defeats that precision exactly when route diversity is highest — the
case the paragraph above hoped would give v2 more headroom. **Fix at the source, in Unit 4, not with
a second concurrency limiter bolted onto Unit 6:** cap the number of *distinct routes* (lanes)
`claimDispatchWindow` selects into one bundle at a new `MAX_CONCURRENT_ROUTE_LANES` (initial value
**5, not the full 6**). Unit 6's `scheduled()` is structured so `claimDispatchWindow` fully resolves
*before* the lanes start and `completeBatch` only starts *after* `Promise.allSettled` resolves every
lane — so, strictly by that sequencing, those two boundary DO calls provably never share the
connection budget with a lane, and 6 concurrent lanes would fit today. The margin isn't there to
cover that; it's there for two things sequencing alone doesn't cover: (a) Cloudflare's docs don't
confirm whether a Worker→DO binding call is accounted identically to `fetch()` for this limit — if
it's held open even slightly differently than a plain `fetch()`, 6 lanes plus an in-flight
`attemptStarted`/`authorizeRetry` call within one of them could momentarily touch 7; and (b) a future
change to Unit 6 (a retry path, a diagnostic call) that doesn't perfectly preserve "one connection
per lane at a time" fails safe into unused headroom instead of straight into the platform's
queue-not-error behavior, which is easy to ship without noticing since it degrades pacing precision
rather than throwing. The cost of the margin is one fewer lane per bundle, spread across 1,440 daily
ticks — negligible against the ~5,000/day target; the cost of being wrong at the literal ceiling is a
silent, hard-to-diagnose pacing regression. `MAX_BUNDLE_JOBS` can still profile higher than
`MAX_CONCURRENT_ROUTE_LANES` — extra jobs on an already-selected route queue *behind* that route's
own lane (via `MAX_JOBS_PER_ROUTE_PER_BUNDLE`, still just 1 concurrent connection per lane, sequenced
same as today) rather than opening a new concurrent lane. This is a **correction to Unit 4's
selection algorithm**, applied there in this revision — see the guardrail added to that unit.

**Documented growth trigger.** When profiled Worker-CPU or DO SQLite-write usage approaches 75% of
its Free-tier ceiling at the then-current dispatch volume, the next step is **Workers Paid
($5/mo)** — which raises the CPU-per-invocation limit from 10ms to 30s and the subrequest-per-invocation
ceiling from 50 to 10,000 — not a Queue. A Queue adds complexity without relieving the constraint
that's actually binding; Workers Paid relieves it directly. **The six-simultaneous-connection limit
is the one Free-tier ceiling that Workers Paid does *not* lift** — it is identical on both plans — so
`MAX_CONCURRENT_ROUTE_LANES` stays load-bearing even after a plan upgrade; only the *subrequest
count* ceiling (50 → 10,000/invocation) and CPU time improve with Paid.

```mermaid
flowchart LR
    GH["GitHub workers"] --> IN["v2 ingress Worker"]
    IN --> B2["B2 immutable payloads and results"]
    IN --> DO["one scheduler DO"]
    CRON["one-minute v2 Worker cron"] --> DO
    DO --> PLAN["leased paced dispatch plan"]
    PLAN --> EX["v2 executor Worker"]
    EX --> GW["Cloudflare AI Gateway"]
    EX --> B2
    EX --> DO
    DO --> AL["lease/retry cleanup alarm"]
```

The scheduler is intentionally one deterministic DO instance, for example
`LLM_SCHEDULER.getByName("global-v2")`. A global per-route/provider ledger needs one serialization
point; sharding it would reintroduce the race this design removes. The DO stores only compact
control data and never prompt or response bodies.

### Components and responsibilities

- **Ingress Worker:** authenticates and validates a batch, calls `enqueueBatch`, and serves batched
  status reads. It never selects routes, reserves capacity, or touches B2 (see "Cloudflare
  connection and subrequest limits" below — B2 payload staging belongs to the caller, which already
  holds B2 credentials for every other artifact type it writes).
- **Scheduler DO:** owns job/route state, leases, the ledger, pacing plan, attempt-start records,
  retry authorization, estimate calibration, and cleanup index. It never reads B2 payloads, starts a
  Worker, or awaits model calls.
- **Cron/executor Worker:** calls `claimDispatchWindow`, follows the returned route-local waits,
  reads B2, calls AI Gateway, writes B2 results, and reports every actual attempt in one completion
  batch. It never selects routes or mutates the ledger directly.
- **B2:** holds immutable request/result payloads and recoverable deleted versions. It never
  coordinates state or conditional admission.

## Bounded initial configuration

All values are Worker environment configuration with validation at startup. The initial values below
are deliberately conservative and become a tested capacity model, not tuning by convention.

| Setting | Initial value | Purpose |
| --- | ---: | --- |
| `MAX_BUNDLE_JOBS` | 4 | Maximum LLM calls claimed by one Worker cron |
| `MAX_JOBS_PER_MODEL_CLAIM` | 4 | Maximum indexed candidates read for one capacity-ranked model; equal to one bundle, so exact token/lane admission never evaluates an arbitrary global-queue prefix |
| `MAX_JOBS_PER_ROUTE_PER_BUNDLE` | 4 | Allows a paced same-route sequence when it fits |
| `MAX_CONCURRENT_ROUTE_LANES` | 5 (6 since 2026-10-23) | Hard cap on distinct routes (concurrent lanes) per bundle — stays under Cloudflare's 6-simultaneous-connection-per-invocation ceiling (identical on Free and Paid; see "Cloudflare connection and subrequest limits" below) |
| `DISPATCH_WINDOW_SECONDS` | 25 | Latest planned provider-call start after a cron tick |
| `CRON_TICK_SECONDS` | 60 | Existing Worker dispatch cadence; bounds new-work latency |
| `MAX_ACTIVE_BUNDLES` | 2 | Bound for partially completed or abandoned dispatch plans |
| `MAX_IN_FLIGHT_LLM_CALLS` | 8 | Separate global cap; avoids one slow bundle serializing all work |
| `MAX_BUNDLES_PER_UTC_DAY` | 1,000 | Hard admission cap, below the 1,440 daily cron ticks |
| `MAX_JOBS_PER_UTC_DAY` | 12,000 | Secondary raw-job circuit breaker; it limits runaway job creation but is not the primary DO-write guard |
| `MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` | 30,000 | Primary ingress budget. It conservatively charges the job row, model-index rows, purpose ledger, and scheduler counter, retaining lifecycle/cleanup headroom below the DO daily write ceiling |
| `INGRESS_PURPOSE_RESERVATIONS` | deployed JSON map | Per-purpose daily write budgets and reserved write units, so one bulk workload cannot consume the capacity retained for another purpose |
| `ENQUEUE_BATCH_MAX` | profiled gate (target: low hundreds to low thousands of jobs/call) | Jobs accepted per single `enqueue-batch` RPC — sized so reaching `MAX_JOBS_PER_UTC_DAY` takes tens of calls, not thousands |
| `POLL_BATCH_MAX` | profiled gate (target: enough to cover the largest single reconciliation sweep in one call — see note below) | Statuses/results returned per single `poll-batch` RPC |

The `MAX_QUEUED_JOB_MODEL_BACKFILL_PER_CLAIM`/`MAX_LEGACY_RETRYABLE_RECOVERY_PER_CLAIM`/
`MAX_MIGRATION_WRITE_UNITS_PER_UTC_DAY`/`MAX_MIGRATION_ROWS_SCANNED_PER_UTC_DAY` knobs that used to be
documented here governed the two rollout compatibility migrations; both completed in production and
their code was retired — see "Retired: the rollout compatibility migrations" below.

**`POLL_BATCH_MAX` covers two different traffic shapes; size it for the larger one.** There are two
distinct poll use cases, not one: (a) the automated `JobHandle` reconciliation sweep that runs as
part of normal pipeline operation — review/43 measured this at ~2.5 polls/job in v1's current
unbatched shape, which is why it identified polling as ~60% of Worker-request volume at scale, not
a minor share — and (b) manual/interactive research or GitHub-issue-response polling, low-volume
(~100/day) by nature. Batching (a) into one `poll-batch` call per reconciliation run (Phase 1) is
what actually relieves request-count pressure; (b) was never the concern. Confirm the actual
enqueue/poll split for today's incident (Verification) before finalizing this value.
| `MAX_RESPONSE_SECONDS` | 720 | Shared response deadline; leaves finalization margin below 15 min |
| `FINALIZATION_RESERVE_SECONDS` | 90 | Time retained for B2 persistence and `completeBatch` |
| `LEASE_DURATION_SECONDS` | 840 | Covers deadline; stays below cron duration |
| `MAX_429_RETRIES` | 1 | Bounded same-route retry attempts inside one executor bundle |
| `MAX_429_BACKOFF_SECONDS` | 60 | Upper bound for no-hint 429 fallback; never caps upstream delay |
| `MAX_5XX_RETRIES` | 1 | One durable outer retry after AI Gateway has exhausted its own fast retry series |
| `MAX_5XX_BACKOFF_SECONDS` | 300 | Five-minute ceiling for the 60-second exponential durable 5xx delay |
| `UNKNOWN_ATTEMPT_POLICY` | hold | Unsupported-provider crash after send; never silently reissue |
| `ESTIMATE_MARGIN` | profiled gate | Conservative route/model/prompt-family reservation floor |
| `MAX_BUNDLE_PAYLOAD_BYTES` | profiled gate | Required cap before v2 deployment |
| `MAX_BUNDLE_RESULT_BYTES` | profiled gate | Required cap before v2 deployment |
| `MAX_B2_SUBREQUESTS` | profiled gate | Bounds I/O below connection ceiling |
| `COMPLETED_RETENTION_DAYS` | 38 | Bounded availability; matches deferred-handle horizon |

**2026-09-02 Airforce start margin.** The Airforce Mistral Medium route remains paced from request
start, not response completion: production Gateway logs contain successful pairs less than 60 seconds
apart measured from the prior response. Its 1 RPM interval therefore has a two-second start-time
margin (62 seconds total) to absorb clock skew, and provider/route concurrency is one so a slow call
cannot overlap a second Airforce call. This affects scheduling only; no pipeline version or artifact
backfill is involved.

The scheduler rejects a deployment configuration whose projected usage exceeds 75% of a relevant
daily ceiling before retry and maintenance headroom. Scheduled invocations happen whether or not
there is work, so their fixed daily cost is accounted for separately:

| Free resource | Conservative daily use | Included daily limit |
| --- | ---: | ---: |
| Cron/executor Worker requests | 1,440 ticks | 100,000 |
| Scheduler DO requests | 1,440 claim + <=4k start + 1k finish + <=4k retry | 100,000 |
| DO SQLite row writes — dispatch-lifecycle | under 45,000 plus bounded cleanup (lease + `attemptStarted` + `completeBatch` + cleanup; profiled gate — scales with `MAX_BUNDLE_JOBS`/`MAX_BUNDLES_PER_UTC_DAY`) | shares the 100,000 total below with ingestion |
| DO SQLite row writes — ingestion/index | one job insert plus one or more canonical-model index inserts per admitted job; the selected job's index rows are removed at lease time. `MAX_JOBS_PER_UTC_DAY=5,000` protects dispatch headroom | shares the 100,000 total below with dispatch-lifecycle |
| DO SQLite row writes — combined total | dispatch-lifecycle + ingestion/index, held under the 75% admission-rejection threshold | 100,000 |
| Queue operations | 0 | 10,000 |
| R2 operations from v2 | 0 | shared R2 allowance |
| LLM calls | up to 4,000 (see Demand model — this is the Free-tier-budget-driven ceiling, not a provider-capacity one; real aggregate route capacity is ~66,620+/day) | provider- and Gateway-limited |

Ingress and status requests share the Workers and DO limits, so the caps leave substantial request
headroom. Cloudflare counts DO alarm invocations and RPC sessions as DO requests, and each
`setAlarm()` as a SQLite row write. See
[DO pricing](https://developers.cloudflare.com/durable-objects/platform/pricing/).

**Key cost clarification: one executor cron tick = one Worker invocation, containing multiple
subrequests.** The 1,440 daily cron ticks consume 1,440 Worker invocations (Workers Free limit:
100,000/day). Within each invocation, the executor may call the DO twice (claim + complete, counted
as DO requests, not Worker invocations), read and write multiple payloads to B2 (subrequests, not
Worker invocations), and make multiple AI Gateway calls (also separate from Worker invocations but
counted against your AI Gateway quota). Similarly, each ingress `enqueueBatch` or `poll-batch` is one
Worker invocation — see below for why it does *not* scale its own B2 subrequest count with batch
size. The Worker **invocation** count (100k/day) is the outer loop; **DO requests** (100k/day),
**subrequests per invocation**, and **AI Gateway requests** (provider-governed) are separate budgets.

**Cloudflare connection and subrequest limits (verified against current docs, 2026-08-17).** Two
distinct per-invocation ceilings apply, and both are identical on Free and Paid unless noted:

| Limit | Free | Paid | Behavior when exceeded |
| --- | ---: | ---: | --- |
| Simultaneous connections waiting for response headers | 6 | 6 (unchanged) | Queued, not rejected, until a slot frees — see the route-lane-count fix above |
| Total subrequests per invocation (`fetch()`, KV, R2, Cache, D1) | 50 | 10,000 | Hard per-invocation ceiling |

[Workers limits docs](https://developers.cloudflare.com/workers/platform/limits/). This is why
`ENQUEUE_BATCH_MAX`/`POLL_BATCH_MAX` can safely target "low hundreds to low thousands" per call even
on Free: **the ingress Worker's own subrequest cost per `enqueue-batch`/`poll-batch` call is O(1) —
one DO RPC — never O(batch size)**, because B2 payload I/O for both endpoints belongs to the caller,
not the Worker (see "Ingress and status APIs" below). If a future change ever made the ingress
Worker do one B2 op per job in a batch, a "low hundreds" batch would blow straight through the
50-subrequest Free ceiling on the very first oversized call — this is a correctness constraint on
the *architecture*, not just a tuning knob.

**Ingestion admission is bounded on both ends, not just at the DO.** A DO-side admission cap
(`MAX_JOBS_PER_UTC_DAY`) alone still lets a runaway GitHub workflow hammer the ingress Worker with
rejected-but-still-counted requests — exactly today's failure mode (see Demand model). Client-side
throttling in `citypods/compute/llm.py`, and/or GitHub Actions `concurrency`/rate-limiting on the
calling workflows, must keep callers from making the request at all once known headroom is
exhausted, not merely handle the rejection after the fact.

The AI Gateway request is a separate product request. It is not a second Worker invocation, but its
provider quotas and its own rate limits remain authoritative. In particular, Cloudflare-managed
Unified Billing has a 200-request-per-60-second-per-gateway limit; BYOK does not use that specific
limit. See [AI Gateway limits](https://developers.cloudflare.com/ai-gateway/reference/limits/).

**There is no binding shortcut that avoids the AI Gateway subrequest.** Workers AI's own
`@cf/*`-model binding (`env.AI.run(...)`) can call Cloudflare-hosted models without a `fetch()`
subrequest, but none of v2's routes are Workers AI models — all nine providers (Gemini/Gemma,
Mistral, Groq, SambaNova, SiliconFlow, Z.AI, OpenRouter, Kilo, OpenCode) are third-party,
BYOK-authenticated providers reached through AI Gateway's HTTP proxy endpoint, which is always a
genuine outbound `fetch()` subrequest and counts toward both limits in the table above. There is no
way to avoid this subrequest for these providers.

**BYOK against Google AI Studio's free tier is confirmed working — this project already does it in
production.** v1's proxy Worker
([`workers/llm-dispatch-proxy/src/index.js`](../workers/llm-dispatch-proxy/src/index.js)) sends
`Authorization: Bearer <GEMINI_API_KEY>` (our own free-tier key, via
`config/provider_limits.yml`'s `gemini.accounts[].api_key_env`) through AI Gateway's
`google-ai-studio` slug against Google's OpenAI-compatible endpoint, unconditionally for any route
where `usesGateway` is true — there is no per-provider carve-out that falls back to a direct,
gateway-bypassing call. The `gemini_*` free routes in `provider_limits.yml` (`rpd: 500`, `rpm: 15`,
matching Google AI Studio's actual free-tier ceiling) are live, dispatched routes today, per the
Demand model's ~2,600–3,500 real LLM calls/day. v2 should reuse this exact mechanism unchanged.

## Data model and protocol

### SQLite tables

The DO creates SQLite-backed tables in its constructor. Payload bytes are excluded by design.

- **`jobs`:** `id`, unique `idempotency_key`, stable provider idempotency key, state, policy
  metadata, prompt family, conservative input/max-output token estimates, `payload_key`,
  `result_key`, `transient_retry_count`, and `priority` (`0` =
  admit/dispatch first, `1` = default); one compact control row per LLM job.
- **`routes`:** `route_id`, paced availability, full token-bucket budget, provisional reservations,
  settled usage, cost, and 429 state; the per-route/account ledger and adaptive buffer.
- **`bundles`:** `bundle_id`, state, lease expiry, active-call count, and dispatch-window end; the
  fenced Worker execution lease and its compact route-lane plan.
- **`attempts`:** job/attempt id, planned time, actual start/end time, observed usage, start state,
  and outcome; compact audit rows used to settle a provisional reservation from actual execution.
- **`estimates`:** route/model/prompt-family conservative margin, sample count, and bounded recent
  observed usage summary; it cannot lower a reservation below `ESTIMATE_MARGIN`.
- **`scheduler`:** UTC bundle count, cleanup cursor, next maintenance alarm; small singleton state.
  The table retains the columns the two rollout compatibility migrations wrote (one-time completion
  flags, a fixed backfill high-water mark/cursor, per-job model-offset continuations, and UTC
  migration read/write counters) on already-migrated instances, but no code reads or writes them
  any more — see "Retired: the rollout compatibility migrations" below.

Job states are `queued`, `leased`, `unknown_attempt`, `completed`, `retryable`, `failed`, and
`purge_pending`. `retryable` was only ever written by pre-fix deployments and is no longer produced
by current code; nothing recovers a row already stuck in it (the migration that did so completed
and was retired). A job lease
carries an opaque `lease_token`; an executor must present that exact token to settle it. A bundle
has a separate execution token, preventing overlapping cron invocations from issuing duplicate
provider calls.

### Ingress and status APIs

The public Worker, not the DO, exposes authenticated endpoints. **It never performs B2 I/O, for any
endpoint** — see "Cloudflare connection and subrequest limits" above for why: an ingress endpoint's
own subrequest cost must stay O(1) regardless of batch size, and B2 credentials for every artifact
type the pipeline writes already live in the calling Python client
(`citypods/storage/s3.py`'s `b2_from_env()`), not the Worker.

- **`POST /v2/jobs:enqueue-batch`:** accepts up to `ENQUEUE_BATCH_MAX` jobs, each already carrying a
  `payload_key` the *caller* wrote directly to B2 before assembling the batch, and makes one
  `enqueueBatch` RPC. Each job may set an optional `priority: 0|1` (default `1`) — this is the only
  supported way to set priority; there is deliberately no separate API to edit priority on an
  already-queued job after the fact (that's a recovery/testing operation, not production traffic —
  Cloudflare's dashboard Data Studio and `wrangler dev`'s Local Explorer SQL Studio both support
  browsing and writing SQLite-backed DO storage directly, so a bespoke endpoint isn't needed; see the
  note under the ordering pass below).
- **`POST /v2/jobs:poll-batch`:** returns up to `POLL_BATCH_MAX` statuses in one DO RPC —
  `result_key` only, never an inlined result body. A caller that needs a specific job's full result
  fetches it directly from B2 itself (same `b2_from_env()` credentials), exactly once, only for the
  job(s) it actually needs — not proactively for every completed job in a reconciliation sweep.
- **`POST /v2/jobs:terminal-feed`:** returns one bounded, keyset-paginated stream of changed
  `completed`/`failed` rows (`updated_at,id`). The deferred sweep owns the cursor and uses its
  job-id pointer index to read only canonical records named by that page; it does not poll or
  download the full pending v2 registry.
- **`POST /v2/jobs:cancel-batch`:** retires queued work whose consumer became inapplicable before
  it reaches a provider. It never cancels `leased`/`unknown_attempt` work, because only the normal
  fencing/settlement path can safely resolve an attempt that may already be executing.
- **`POST /v2/jobs/{id}:schema-retry`:** preserves schema-correction semantics with a new payload
  and idempotency namespace; the caller writes the corrected payload to B2 first, same as
  `enqueue-batch`, and supplies its digest and updated input estimate because the ingress cannot
  read B2. The coordinator clones the completed source's policy and output budget transactionally.
- **`POST /v2/jobs:resolve-unknown-batch`:** an authenticated, bounded operator/GitHub-worker
  action that acknowledges `unknown_attempt` records and creates explicit retry job identities.
- **`GET /healthz`:** does no B2 or DO work; used only for routing health.

The existing Python client batches all enqueue and poll operations available in a GitHub run. This
removes the old one-request-per-`JobHandle` correlation. Each handle records whether it belongs to
the legacy or v2 transport, so reconciliation never queries the wrong system.

The caller preassigns each job id, writes its B2 payload directly (its own credentials, not
proxied through the ingress Worker), then makes one `enqueueBatch` RPC with the resulting
`payload_key`s. A failed or losing idempotency race can therefore leave an unreferenced payload
object, which is safe and is deleted by the bounded cleanup path. The DO validates an immutable
request digest with the idempotency key, so a reused key with different contents fails loudly
rather than corrupting an earlier job.

### Implemented refinement (2026-09-02): fallback-only chapters, ingress reservations, and terminal feed

The historical `MAX_JOBS_PER_UTC_DAY=5,000` cap was a coarse pre-batching safety valve. V2 now
keeps a secondary raw-job circuit breaker, but makes the admission decision against
`MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY`: a conservative count of the job row, all model-index rows,
and purpose-ledger work. `INGRESS_PURPOSE_RESERVATIONS` holds purpose-specific daily budgets and
reserved write units, so bulk `chapter-agenda` ingress cannot consume capacity reserved for tag,
moment, or locator work. The deployed 30,000-unit budget remains below the DO daily-write ceiling
with lifecycle/cleanup headroom; it is not an unlimited ingress setting.

Generated agenda/location work is now strictly a fallback for episodes without provider
`source_chapters`. A provider-marked episode clears its generated overlay and cancels a queued v2
agenda request in a bounded batch; a leased request is fenced to completion but is no longer
eligible to alter rendered chapters. This intentionally does not bump the chapter recipe or
trigger a catalog-wide fallback reprocessing.

The deferred-index repair marker is version 2. Operators must run `llm_deferred_sweep.py
--repair-index` once after deploying this change; until every canonical record has been indexed,
the sweep keeps the existing safe full-list fallback. V1 receives no new submission and is retained
only for its legacy records while its idle backlog finishes.

### Claim, ordering, pacing, and execution flow

1. `enqueueBatch` inserts compact queued jobs in one SQLite transaction. It updates the next
   maintenance alarm only for expired leases, retry eligibility, or cleanup; an alarm cannot wake a
   Worker and is not a dispatch mechanism.
2. At each one-minute cron tick, the executor calls `claimDispatchWindow(now, 25 seconds)`. The DO
   limits the plan by remaining bundle and in-flight-call capacity; it may return a partial plan. If
   a cap prevents admission, it returns an empty plan promptly.
3. In one transaction, the DO reads the live ledger for its small static model catalog and scores
   each model pool by the RPD-weighted mean of its routes' free-capacity fractions. A route's
   fraction is the minimum of its RPM, RPD, and refillable-TPM fractions; a paused `rpd: 0`, an
   in-window buffer, or any live `blocked_until` (including 402 backoff) is zero. It visits nonzero model pools from
   highest score to lowest, reads at most `MAX_JOBS_PER_MODEL_CLAIM` jobs from that model's indexed
   queue, and runs the exact per-job RPM/RPD/TPM/lane check only for those candidates. Thus the
   coarse score chooses where to look, never overrides the final safety gate. This deliberately
   favors maximum current dispatch throughput over cross-model FIFO: a later Gemini job may run
   before an earlier Mistral job when Gemini has more free capacity. `priority=0` remains ahead of
   `priority=1` and `created_at` remains the ordering inside a model pool. The existing distinct
   route-lane and per-route bundle caps still apply. `priority` is set once, at `enqueueBatch` time (see the ingress API above); an
   operator changing it on an already-`queued` job for recovery/testing is a direct edit through
   Cloudflare's dashboard Data Studio or `wrangler dev`'s Local Explorer SQL Studio (both support
   browsing and writing SQLite-backed DO storage — [Access Durable Objects
   Storage](https://developers.cloudflare.com/durable-objects/best-practices/access-durable-objects-storage/)),
   not a bespoke API endpoint — this is a low-volume recovery operation, not production traffic. A
   job already `leased` is unaffected by a later priority edit; the next claim transaction picks up
   the new value for anything still `queued`.
4. For every chosen job, the DO tests both sides of the full dispatch window. Its conservative
   request/token reservation must be valid at the planned start; if an earlier same-route job starts
   late, the route lane must either remain valid at its shifted start or safely return the later job
   as `deferred_late`. It returns no job whose normal safe start is after the window deadline.
5. The DO may include several jobs from one route. It returns each route lane in strict sequence
   with `wait_ms`, `not_before_at`, a minimum inter-request gap, and the bundle deadline.
   `wait_ms`, measured from receipt of the RPC response, is the execution guard; the absolute time
   is for audit and diagnostics. A one-way network delay therefore makes a call late, never early.
6. The transaction creates job leases and a bundle execution token. It advances each selected
   route's provisional reservation, increments the UTC bundle count, and returns
   `{bundle_id, execution_token, jobs[]}`. Each job contains only its payload key, lease token,
   route id, conservative token reservation, and route-lane timing.
7. The Worker runs route lanes independently. Immediately before an outbound call, a route with
   provider idempotency receives the job's stable idempotency key. A route without it first calls
   `attemptStarted`; the DO fences and persists that attempt record before the Worker sends bytes to
   the provider. Within a lane the Worker starts each request no earlier than
   the returned `wait_ms`, its predecessor's actual start plus the minimum gap, and any retry
   barrier. If that safe time is after the bundle deadline, it submits no provider call and reports
   the job as `deferred_late`; routes not sharing that lane continue unaffected.
8. The Worker waits for all started requests or the shared `MAX_RESPONSE_SECONDS` deadline. For
   each response received, it writes a deterministic
   `results/<job-id>/<lease-token>.json` B2 key before finalization.
9. The Worker calls one `completeBatch` RPC with every job's lease token and every attempt's planned
   time, actual start/end time, observed usage, status, response key, and bounded diagnostics. The
   DO applies matching fenced completions in one transaction and settles provisional reservations
   from actual execution. A stale completion is a no-op.

The DO never pulls a future reservation forward merely because an earlier call used fewer tokens or
started late. It records the difference, releases only safely unconsumed capacity, and advances the
route's next-safe time after a late actual start. This protects already admitted plans from an
optimistic ledger correction while allowing later windows to recover capacity.

The estimated token reservation is the maximum of the client-provided conservative estimate, the
configured floor, and the route/model/prompt-family calibrated margin from completed attempts. The
calibrator is bounded and can only increase protection automatically; reducing a margin is a
measured configuration change. This makes estimate error visible without allowing a brief run of
small responses to over-admit future work.

`MAX_ACTIVE_BUNDLES` protects incomplete plans while `MAX_IN_FLIGHT_LLM_CALLS` permits a second cron
to make progress while an earlier bundle waits on a slow model response. Increasing either requires
a measured capacity review; neither changes the one serialized admission transaction. Standard cron
gives at-most-one-minute normal dispatch latency. See
[Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/) and
[DO alarms](https://developers.cloudflare.com/durable-objects/api/alarms/).

The startup validator requires:

```text
DISPATCH_WINDOW_SECONDS + MAX_RESPONSE_SECONDS + FINALIZATION_RESERVE_SECONDS
  <= LEASE_DURATION_SECONDS < CRON_EXECUTION_LIMIT_SECONDS
```

Thus a healthy Worker has time to persist results and settle its lease, while a stalled Worker is
eventually reaped. The DO alarm is scheduled for that explicit lease expiry.

### Gateway, timeout, 429, and 5xx behavior

The executor owns bounded request-level waiting only:

- It creates one abort controller per provider request and a shared bundle deadline.
- AI Gateway's configured retry series happens *inside* that one outbound `fetch()`. The executor
  receives only its eventual response after the Gateway has exhausted those short attempts, or a
  transport/abort error; it does not see or independently account for individual Gateway tries.
- A first `429` asks the DO for `authorizeRetry` before sleeping or retrying. This rare RPC records
  the actual first attempt and either returns a fenced retry time that fits the shared deadline or
  declines the retry. It does not pre-reserve every successful job's second request.
- An authorized retry becomes a route-lane barrier. It postpones only not-yet-started jobs on that
  route; other route lanes continue. A job shifted past the bundle deadline is `deferred_late` and
  returns to the DO instead of violating the route's rate limit.
- A final Gateway 5xx gets at most one **durable** outer retry: `completeBatch` returns the job to
  `queued`, restores its normal indexed model membership, and briefly sets the failed route's
  `blocked_until` (60 seconds, capped at five minutes if the outer-retry budget is raised). The next
  cron therefore uses the usual indexed claim and can select another healthy model/account while
  this route recovers. The retry cap prevents a Gateway outage from multiplying requests indefinitely.
- Timeout, transport, malformed-response, and result-write failures are ambiguous without a
  provider idempotency guarantee. They are surfaced as `failed` after completion rather than being
  silently left as `retryable`; operators/callers can make an explicit replay decision.
- A normal upstream 429 never causes an uncontrolled Worker retry or a second cron admission.
- The DO treats a missing executor after its lease expires conservatively: it does not refund an
  already-admitted provider request. It requeues with backoff and a new lease, preventing a crash
  from causing rate-limit oversubscription.

There is one additional failure state between `attemptStarted` and result persistence. For a route
that supports provider idempotency, a re-admission reuses the job's stable idempotency key. For a
route without that capability, an expired started attempt becomes `unknown_attempt`. The initial
`hold` policy does not automatically reissue it: batched status exposes the attempt id and Gateway
correlation id for reconciliation, after which an authenticated explicit retry creates a new job
identity. A future route may opt into `retry_after_ttl`, accepting duplicate-call risk explicitly;
the default never hides that choice.

`routes` records a `throttle_streak`, last provider status, and `blocked_until` per route/account.
Repeated 429s increase an additive route buffer, capped by configuration; successes decay that
buffer. A throttled Mistral account therefore does not delay Gemini or a different Mistral account.

**2026-09-02 Airforce retry-after correction.** A provider-supplied `Retry-After` or parsed
"guaranteed response" window is an authoritative lower bound, not an input to symmetric jitter.
The scheduler records that complete window in `blocked_until`, even when it exceeds the bounded
adaptive buffer or current 25-second dispatch window. The same-job retry, when it fits, may add a
small positive jitter *after* that floor; it can never retry sooner. This prevents a subsequent
cron tick from bypassing Airforce's global-capacity guarantee while retaining bounded exponential
fallback behavior for 429s that provide no delay.

A job whose conservative estimate is larger than the ordinary TPM rate is not automatically
unserviceable. The route ledger models a refillable full token budget and may hold claims until that
budget recovers. A job is terminally quota-unserviceable only when it exceeds the configured route
burst/request capacity, not merely because it requires an otherwise quiet route to refill first.

## B2-only payload storage and bounded cleanup

v2 uses a separate B2 prefix, for example `llm-dispatch-v2/`, with a dedicated least-privilege
application key. It uses the existing SigV4 approach; there is no R2 binding, R2 API call, B2 queue
manifest, or B2 scheduler-control record in v2. **Only the caller (Python client) and the executor
Worker hold this key — the ingress Worker never does** (see "Cloudflare connection and subrequest
limits" and "Ingress and status APIs").

- **`payloads/<job-id>/request.json`:** written by the caller; retained until terminal job cleanup.
- **`results/<job-id>/<lease-token>.json`:** written by the executor Worker; retained for
  `COMPLETED_RETENTION_DAYS`, or until a consumption ack retires the job sooner (see below).

The scheduler indexes terminal rows by `updated_at` (`idx_jobs_state_updated`). An hourly bounded
maintenance request, gated by `CLEANUP_INTERVAL_MINUTES` (run from the executor Worker's own
`scheduled()` handler, which already holds B2 credentials), asks the DO for at most
`PURGE_BATCH_LIMIT` `purge_pending` jobs, deletes their B2 payload/result keys, and calls
`confirmPurge` to remove the corresponding SQLite rows. The operation is idempotent: a crash after
B2 deletion merely repeats a delete -- `purgePendingBatch` re-lists a row still stuck in
`purge_pending` from an interrupted prior run before it lists any newly-eligible one, so nothing
orphans permanently. It never performs an unbounded B2 or DO list. B2's existing version-retention
backstop keeps accidental deletions recoverable for its configured window.

`PURGE_BATCH_LIMIT` (and `ORPHAN_SWEEP_LIMIT` below) must stay well under the per-invocation
subrequest ceiling (50 Free / 10,000 Paid; see "Cloudflare connection and subrequest limits") --
each purged/swept job costs up to *two* B2 delete subrequests (payload and result keys), not one,
and this cleanup shares its invocation's subrequest budget with `claimDispatchWindow`'s own
concurrent dispatch traffic. `validateConfig` enforces this bound; see the 2026-08-27 retrospective
for the incident this generalizes from (`bundles`/`attempts` retention hit the analogous DO
rows-read budget, not the Worker subrequest one, but the "size every bounded knob against its real
ceiling, not an assumed one" lesson is the same).

A separate cursor-based orphan sweep examines at most `ORPHAN_SWEEP_LIMIT` old B2 payload keys per
run. It deletes a key only after the DO confirms its preassigned job id was never accepted. This
recovers ingress-before-DO failures without a catalog-wide B2 list.

### Failed-job retirement and sampled idle diagnostics (#1844 P5/P6, 2026-11-28)

`retire-batch` also takes `{id, state: "failed", payload_key}` (poll statuses now return
`payload_key` for failed rows). The deferred sweep calls it only after
`discard_terminal_failure` has written the audit marker and removed the pending handle, then
deletes the payload and retires the row if it is still `failed` with that key. Prerequisite
verified: schema correction (`schemaRetry`) requires a `completed` source, `terminalFeed` and
`pollBatch` read status only, and `resolveUnknownBatch` reads attempt rows, so no path re-reads a
failed job's payload. A later poll of a retired id reports it missing, which the sweep clears
without spending a retry. Idle recovery checks are held in memory and written with the claim
outcome every ten minutes, so `claim.*`, `reason_counts_today`, `empty_count_today` and
`recovery` are sampled; admission reads none of them.

### Consumption ack (added 2026-08-27)

The retention window above is a *backstop*, not the intended trigger. The precise moment a job's DO
row and its B2 objects stop being needed is when the client has fetched the result, validated it,
and durably written it to the deferred registry — `write_deferred` in
`citypods/compute/llm_deferred.py`. Until 2026-08-27 nothing communicated that: `delete_dispatched_ref`
is a **v1-only** path (it DELETEs `/v1/requests/{id}` against `dispatch_url`), and v2 had no
equivalent, so a completed job sat in SQLite and B2 for the full `COMPLETED_RETENTION_DAYS` (38)
regardless of having been consumed minutes after it completed.

`POST /v2/jobs:ack-batch` closes that gap. The client calls it once per poll chunk — not per job —
after `write_deferred` succeeds, and the DO moves those jobs straight to `purge_pending` so the
existing hourly cleanup releases the row and both B2 objects on its next run. This collapses
effective retention from 38 days to ~1 hour, which keeps `jobs` small (smaller indexes, fewer rows
read) and returns B2 storage 38x sooner.

**Ack only after durable consumption.** A job whose result failed structured-output validation must
not be acked until the sweep has staged and durably accepted its one schema-correction clone: the
correction path (`retry_malformed_dispatched`) still needs the original while it builds the new
payload. Once the clone and the replacement deferred record plus correction marker exist, the
malformed source can be acked safely. The time-based purge remains the backstop for anything never
acked — a client that crashed between fetch and ack, or a registry record pruned before its sweep.

### Bookkeeping-table retention

`bundles` and `attempts` are the two tables with no B2 counterpart and no client-side reader, so
they need no handshake at all and age out entirely inside the DO. See the 2026-08-27 retrospective
below for why they must also be *indexed* for that pruning, and why nothing in this design may
assume a per-tick statement is cheap without measuring it.

## Implementation plan

Sequenced as a priority-ordered DAG, not five same-weighted steps: Phase 1 is what actually stops
today's incident and should land first; Phase 2 depends on it; Phase 3 is the exit condition for
running two dispatch systems at once; Phase 4 is real but non-blocking follow-up.

### Phase 1 — Stop the ingest flood (highest priority) · *Implemented in [PR #1253](https://github.com/BashfulBits/city-meeting-podcasts/pull/1253)*

This alone removes the flood that broke today's 100,000/day Workers request ceiling — **provided it
covers polling, not only enqueue.** v1's ingress path did one synchronous POST per `InferenceJob`,
and the dominant volume driver (chapter/tag lanes, per the `reset-agenda-chapter-state.yml`
connection in the Demand model) was creating jobs one at a time — but review/43's own measured
request-shape model found the automated `JobHandle` reconciliation sweep (~2.5 polls/job) is
typically the *larger* share of Worker-request volume, ~60% at scale, not enqueue. The Workers Logs
breakdown in Verification must confirm the actual enqueue-vs-poll split for today's incident before
this phase is considered complete — if polling dominates, batching enqueue alone won't resolve it.
Dispatch capability is **not** required for this phase to relieve the incident — jobs can sit
`queued` in the DO.

> **Revision note (2026-08-17): this phase's scope changed after verifying Cloudflare's real
> connection/subrequest limits — check any already-written code against this before calling Phase 1
> done.** The ingress Worker must **never** perform B2 I/O itself, for any endpoint, at any batch
> size — see "Cloudflare connection and subrequest limits" above. If the current implementation has
> the `enqueue-batch` or `poll-batch` handler writing/reading a B2 object per job in the batch (a
> natural first draft, and what earlier language in this doc implied), **that breaks on the very
> first batch over ~45 jobs on Free tier** (50-subrequest-per-invocation hard ceiling) and silently
> queues/slows down well before that even on Paid. The fix is two-directional and was already
> mostly in scope here (see the `citypods/compute/llm.py` bullet below), so this is a narrower change
> than it might sound: (1) `enqueue-batch` must not write B2 payloads — the caller (Python client)
> writes each job's payload directly to B2 with its own existing credentials
> (`citypods/storage/s3.py`'s `b2_from_env()`, the same mechanism already used for every other
> artifact type) *before* assembling the batch, and passes only `payload_key` references; (2)
> `poll-batch` must not inline B2 result bodies — return `result_key` only, and have the caller fetch
> a specific job's result directly from B2 only when it actually needs the bytes, not proactively for
> every completed job in a sweep. `src/b2.js` (below) should not exist in the ingress Worker at all
> under this correction — there is no B2 credential or SigV4 logic needed there once neither endpoint
> touches B2.

> **Revision note (2026-08-18): the Python client's payload write/read did not honor this design as
> shipped, and it silently blocked every v2 submission in production.** `enqueue_batch`/`poll_batch`
> (`citypods/compute/llm.py`) wired their `storage.put_cas`/`get_bytes` calls through whatever
> `LiteLLMBackend` was constructed with — in production, `citypods.storage.routing.RoutingStorage`
> (B2 primary + R2 coordination) — instead of the plain `b2_from_env()` client this design called
> for above. `RoutingStorage`'s `COORDINATION_PREFIXES` correctly excludes `payloads/`/`results/`
> (they aren't R2 coordination state), so it routed those keys to its B2 primary and then, correctly
> per its own invariant, refused the call outright — B2 is deliberately marked non-`cas_capable`
> there. Every enqueue attempt raised `NotImplementedError` before ever reaching the Worker over
> HTTP: `citypods-llm-dispatch-v2` and its Durable Object saw zero traffic even after wiring
> `LLM_DISPATCH_V2_URL` into every `queue_only` call site (the fix for the initial 2026-08-18
> incident report), because the exception was swallowed per-item by `TagsStage`'s existing error
> handling and every call kept falling through to v1. Fixed in `_storage_client()` by reaching past
> the router to its `.primary` B2 backend directly whenever `self.storage` is a `RoutingStorage` —
> `S3CompatibleStorage.put_cas`/`get_bytes` never gated on the `cas_capable` flag themselves, only
> the router's wrapper did, and `enqueue_batch`'s write was already unconditional (no
> `if_match`/`if_none_match` — `job_id` is a fresh UUID per call). Regression test added in
> `tests/test_compute_llm_dispatch_v2.py` using the real `RoutingStorage`, not the flat mock the
> rest of that suite uses (which doesn't reproduce the prefix-routing gate and is why this shipped
> untested against the real topology in the first place).

- Create `workers/llm-dispatch-v2/` as a separate Worker deployment with a SQLite DO class and a
  separate B2 prefix. Keep the existing v1 Worker unchanged.
  - Extract only pure route-catalog selection and response-normalization helpers from v1; do not
    fork provider credential logic without tests.
  - Add `src/protocol.js` for validated ingress and completion message shapes (claim-plan/attempt
    shapes land in Phase 2).
  - Add `src/coordinator.js` with, at minimum, the `jobs` and `scheduler` SQL schema and the
    `enqueueBatch` RPC (the rest of `coordinator.js` lands in Phase 2).
  - Do **not** add a B2 module to the ingress Worker — see the revision note above.
    `workers/llm-dispatch-proxy/`'s existing SigV4 B2 approach only needs to exist on the *executor*
    Worker (Phase 2, for reading claimed payloads and writing results), never on ingress.
  - Add migrations using `new_sqlite_classes`; use RPC methods rather than public DO fetch routes.
- Implement **both** `POST /v2/jobs:enqueue-batch` and `POST /v2/jobs:poll-batch` (ingress Worker)
  in this phase, including the `MAX_JOBS_PER_UTC_DAY` admission cap and `ENQUEUE_BATCH_MAX`/
  `POLL_BATCH_MAX` per-call limits from day one — not deferred to a later phase, and not enqueue
  alone, since review/43's request-shape data says polling is plausibly the larger share of the
  volume this phase needs to fix. Neither endpoint touches B2 (revision note above); each is a
  validate-then-single-DO-RPC pass-through, so their own subrequest cost is O(1) regardless of
  `ENQUEUE_BATCH_MAX`/`POLL_BATCH_MAX`.
- Batch the dominant-volume call site on **both** its enqueue and its reconciliation-poll paths:
  restructure enqueue from "submit one job, get a handle back immediately" to "accumulate a batch,
  submit once," and restructure the `JobHandle` reconciliation sweep from one poll per outstanding
  handle to one `poll-batch` call per run, against new client methods in `citypods/compute/llm.py`.
  Those new client methods are also where each job's B2 payload write (and any on-demand result
  read) now lives, using the existing `citypods/storage/s3.py` `b2_from_env()` credentials — this
  was already the natural place for it even before the revision note above, so most of this bullet's
  scope is unchanged. Cut that call site's new-job submission and reconciliation over to v2 as soon
  as both land.

  > **Revision note (2026-08-18, later the same day; fixed in [PR
  > #1262](https://github.com/BashfulBits/city-meeting-podcasts/pull/1262)): this bullet's
  > "accumulate a batch, submit once" was never actually implemented, at this or any other call
  > site.** Confirmed by reading
  > production Cloudflare Worker logs for the chapter-agenda/chapter-locator lane after the six
  > hotfixes below finally got a real `enqueue-batch` round trip working: every POST body had an
  > identical single-job `content-length`, and direct code reading of
  > `AgendaChapterCandidatesStage.process()`'s per-episode loop confirmed why — it called
  > `run_inference`/`enqueue_batch([job])` once per episode inside the loop, never accumulating
  > jobs across episodes first. The protocol, DO, and Python client (`enqueue_batch`/`poll_batch`)
  > were all fully batch-capable up to 1000 jobs/call the whole time; nothing on the caller side
  > ever used that capacity, so the dominant call site was still making one Worker request per
  > episode — exactly the per-job request-volume pattern this phase's own text above describes
  > fixing. Fixed by adding a shared `dispatch_job_batch()` helper (`citypods/compute/llm.py`) that
  > submits a whole run's jobs in one `enqueue_batch` call (falling back to per-job retry only if
  > the batch call itself raises, since `enqueue_batch` raises for the *whole* call on a single
  > job's `idempotency_conflict` rejection) and gives any still-pending v2 handle one immediate
  > `poll_batch` reconcile pass — then restructuring `AgendaChapterCandidatesStage`,
  > `ChapterBoundaryLocatorStage` (`citypods/stages.py`), and `citypods/tournament.py`'s
  > pairwise-judge comparison phase into build-then-batch-dispatch passes. `poll_batch` already
  > filters to `backend == "llm-dispatch-v2"` handles internally, so the shared helper needs no
  > separate v1/v2 guard beyond what bug 2 below already fixed. `citypods/tags.py`'s own
  > model-generation dispatch (`llm_tag_suggestions`) and the transcribe/align call sites are
  > deliberately left one-job-at-a-time in this pass — see Phase 4 below.

- Add client-side throttling (in `citypods/compute/llm.py` and/or GitHub Actions
  `concurrency`/rate-limiting on the calling workflows) so callers self-limit *before* making a
  request once known headroom is exhausted, not just get rejected after — a DO-side cap alone still
  lets a runaway workflow hammer the ingress Worker with rejected-but-still-counted requests.

### Phase 2 — Bring up DO-driven paced dispatch (second priority) · *Dispatch pipeline implemented in [PR #1254](https://github.com/BashfulBits/city-meeting-podcasts/pull/1254)*

Implement one transactional claim plan before provider calls, and the executor that consumes it.
This is what lets v2 begin draining jobs ingested in Phase 1 across multiple routes.

> **Status note: the dispatch pipeline (`claimDispatchWindow`, `attemptStarted`/`authorizeRetry`,
> `completeBatch` + calibration, the paced executor, B2 SigV4 client, AI Gateway request
> construction, bounded cleanup) is implemented and tested — see the first two bullets below. The
> shadow-mode validation gate and the split-cap coexistence cutover (the third and fourth bullets)
> are operational steps against real recorded v1 traffic and real production config, not something
> that ships as code in this pass — they still need to happen, in order, before this phase is
> complete and before v2 carries any real dispatch traffic.**

- Fenced admission (`claimDispatchWindow`): enforce bundle, per-route, active-bundle, in-flight-call,
  and UTC daily caps. Materialize canonical allowed-model membership at enqueue, rank those model
  pools by live aggregate free capacity, and read at most one bundle's worth of indexed candidates
  from each nonzero pool. Treat a 402 block, paused route, or exhausted route capacity as zero, but
  retain RPM/RPD/TPM/lane computation as the exact per-job final gate. This maintainer-directed
  correction explicitly favors useful current dispatch over cross-model FIFO; priority and
  submission time remain ordering only within a model pool. Calculate route-lane waits from RPM,
  rolling TPM estimates, full-bucket recovery, route buffer, and 429 state; reserve the maximum of
  input/max-output, calibrated margin, and configured floor. Test normal, late, and late-429 timing
  before returning a bundle. Reserve only the initial call before returning a bundle —
  `authorizeRetry` makes a separate, fenced reservation only after an actual 429; retain admitted
  reservations after an ambiguous executor loss. Return an empty plan rather than a future plan when
  the first safe start is outside the dispatch window.
- Executor and 429 adaptation: implement the cron handler as one bounded paced `Promise.allSettled`
  operation. Ask the DO for one plan and return immediately for no work. Run route lanes
  independently; honor relative `wait_ms`, actual predecessor start, retry barriers, and the
  dispatch deadline before each provider call. Send the stable idempotency key only through provider
  adapters that explicitly support it; for all others, obtain a fenced `attemptStarted` record
  before outbound submission. Read payloads before starting Gateway calls, and enforce profiled
  aggregate byte and B2 subrequest caps. Write results before `completeBatch`; detect an existing
  deterministic result after an executor retry or restart. Implement deadline aborts, bounded
  retry-after sleep, and structured failure records. Add per-route 429 buffers and success decay in
  the DO. Validate the lease-duration inequality at startup and schedule its exact expiry.
- **Shadow-mode validation gate, before any real v2 dispatch traffic:** run `claimDispatchWindow` in
  shadow mode — persist no leases, send no provider request — and compare its route choice, timing,
  token reservation, and cap decision against recorded v1 work. Require a shadow report for normal,
  Worker-late, and 429-retry-late scenarios showing a late route lane cannot start a later same-route
  job too early, age promotions remain bounded, and calibration never makes a reservation less
  conservative.
- **Split-cap coexistence, in effect for as long as this phase runs concurrently with v1's still-
  draining backlog:** v1 and v2 run *independent* rate-limit ledgers against the same underlying
  provider accounts — each stays under what *it* thinks the limit is, but neither knows about the
  other's concurrent usage, so combined real usage could exceed the provider's actual RPM/RPD.
  Configure v1's `dispatch_limits.json`-derived limits and v2's DO route-ledger initial values at
  50% of each shared route's real `provider_limits.yml` rpm/rpd/tpm for every route both systems
  could dispatch against, so worst-case combined usage stays under 100% of the real limit even if
  both are maximally active at once. This overlay is temporary configuration, not a permanent
  architecture change — removed at the Phase 3 exit gate.

  **Approval recorded (maintainer, 2026-08-17).** This is a rate-ledger semantics change to v1, and
  review/43's own Decision gates require explicit sign-off before changing rate-ledger semantics
  (the same discipline recorded for its Step 1/Step 3 changes) — so state precisely what was
  approved, per that same convention: halving v1's `dispatch_limits.json`-derived rpm/rpd/tpm for
  every route v2 could also dispatch against, for as long as Phase 2/3 coexistence runs, then
  restoring v1's values to 1x at the same moment v2 flips to 1x and v1 is retired (Phase 3) — so the
  halving window and v1's own remaining lifetime are the same window, not a separate one to track.
  Approved specifically to simplify the migration story: it replaces a bespoke v1→v2 pending-record
  migration tool (rejected — see Phase 3) with a configuration-only change on both sides, at the
  cost of running v1 at half its normal throughput while it drains. No cost cap or correctness
  invariant is weakened by this — the actual per-request idempotency/CAS guarantees on both sides
  are unaffected — it only lowers the two systems' independent admission ceilings so their sum stays
  safe.
- Once shadow validation passes, cut the split-capped dispatch live and begin draining Phase 1's
  ingested jobs.

### Phase 3 — Exit coexistence

- Monitor the v1 **client registry** via `citypods.compute.llm_deferred.list_pending_deferred`
  (backed by `DEFERRED_INDEX_PENDING_PREFIX`) until it returns empty, but do not mistake it for the
  whole legacy Worker queue: historical v1 requests can exist only in R2 after their producer has
  switched to v2. `scripts/recover_v1_llm_dispatch_results.py` is the bounded, manual bridge for
  that temporary provenance gap. It lists v1 `requests/` directly in R2, joins completed records
  first to exact `job_ref`s retained by the resumable agenda and locator stage state, then rebuilds
  only unfinished agenda/locator prompts from durable source bytes. The latter path requires one
  exact normalized prompt plus recorded response-schema-shape match; zero or multiple owners, or
  one candidate matching multiple historical R2 records, are report-only. It validates the
  recorded structured response and writes the resulting `JobResult` to B2's normal deferred
  registry. Pending, failed, malformed, unavailable-input, unowned, and
  multiply owned records are report-only; the importer neither guesses ownership nor creates B2
  pending handles. It deliberately retains the R2 object because the v1 Worker has no verified
  DELETE endpoint and B2 persistence alone does not prove downstream consumption. This importer is
  a removal candidate once v1 is empty.
- Flip v2's route ledger from the 50% split-cap back to 1x.
- Retire v1's cron trigger and Worker.
- On a v2 enqueue timeout during this window, retry v2 with the same idempotency key. Do **not**
  automatically submit the same unknown request to legacy v1; that could purchase duplicate model
  calls. Rollback (if needed before this phase completes) means routing *future* submissions back to
  v1 while v2 continues to drain and serve the v2 handles it already accepted.
- No legacy-pending-record migration tooling is needed: v1's own backlog drains under its own
  ledger (now halved per Phase 2) until empty, at which point it's retired outright. This
  deliberately does **not** rely on `reset-agenda-chapter-state.yml` as a migration mechanism — that
  script only covers the agenda/chapter flow, and v1 has other dispatch clients
  (`citypods/tournament.py`, `citypods/audit_remedy.py`, ad hoc `TagsStage` calls outside the agenda
  path) whose pending v1 jobs it doesn't know about; reusing it generally would risk silently
  orphaning those clients' work.

### Phase 4 — Follow-up (non-blocking)

- **Done (2026-08-18, follow-up to Phase 1, [PR
  #1262](https://github.com/BashfulBits/city-meeting-podcasts/pull/1262)):** the chapter-agenda/chapter-locator stages
  (`citypods/stages.py`) and `citypods/tournament.py`'s pairwise-judge comparison phase now
  accumulate a whole run's jobs and submit them via one `enqueue_batch`/`poll_batch` round trip
  each, through the shared `dispatch_job_batch()` helper — see the Phase 1 revision note above for
  why this was still outstanding after Phase 1 "shipped."
- **Implemented (2026-09-03): run-batched tournament and R5-benchmark dispatch.** Both built a
  fresh `LiteLLMBackend` inside their innermost loops, so every contestant's candidate generation
  and every pairwise comparison was its own Worker request, and the backend's per-instance
  daily-ingest throttle state was discarded on each call. A shared `PerModelBatchingBackends`
  collector now holds one backend per model for the whole run and submits one bounded
  `enqueue_batch` per model. The tournament's per-run budget also comes from its lane config
  instead of a hard `min(args.samples, 2)` clamp. See "Lane registry and throughput reconciliation
  (2026-09-03)" below.
- Batch the remaining lower-volume call sites the same way: the transcribe/align paths in
  `citypods/stages.py`, `citypods/audit_remedy.py`. (`citypods/discovery/classify.py` is out of
  scope — it already sets `require_direct=True` per review/41 and never dispatches through the
  Worker.)
- **Implemented (2026-08-22): run-batched topic-tag dispatch.** `BatchingDispatchBackend` wraps
  the real v2 `LiteLLMBackend` only while the global enrich queue runs `TagsStage`. It immediately
  returns an ordinary pending handle to each per-episode caller, preserving the existing worker
  pool, recursive chapter-window splitting, and incremental `reserve_tag_dispatch`/
  `settle_tag_dispatch` cap. At the end of the tag passes, it flattens every newly created
  queue-only tagger/prelabeler job into `dispatch_job_batch()`'s bounded 1,000-job enqueue/poll
  groups.
  Already-completed and already-pending deferred records still pass straight through, while direct
  and v1 calls delegate unchanged. A failed per-job submission is recorded against its exact
  recipe rather than left as a provisional deferral; the normal next run can resubmit it. This
  changes only transport request shape: no tag recipe, candidate schema, pipeline version, or
  backfill behavior changes.
- **Corrected (2026-09-04): checkpointed topic-tag dispatch.** The original topic-tag collector
  deferred its sole `flush()` until both tag passes completed. A 165-minute Actions step timeout
  therefore discarded its entire in-memory collection before a single `enqueue-batch` request,
  despite the configured 2,000 tagger jobs/run and 1,250 pre-labeler jobs/run. The runner now
  enforces the pre-labeler's independent producer cap and flushes accumulated tag jobs before each
  durable record checkpoint. A hard kill can strand only work prepared after the latest checkpoint;
  accepted jobs retain their normal deferred-record recovery. The Worker remains the authority for
  per-day quota admission. No recipe, artifact, pipeline version, or backfill behavior changes.
- **Implemented (2026-08-22): run-batched chapter dispatch and complete deferred-sweep polling.**
  The chapter-agenda and chapter-locator lanes now use the same run-scoped collector around their
  existing per-episode finalizers. Each stage prepares the global queue, flushes bounded
  1,000-job enqueue/poll groups, then replays only accepted jobs against the real durable handle
  or result; a failed batch submission replaces the provisional `batch-pending:` reference with a
  durable per-episode error and remains eligible next run. The dependent locator pass follows the
  agenda flush/replay. `LiteLLMBackend.poll_batch()` also partitions every caller's v2 status
  request at the Worker limit, and `llm_deferred_sweep.py` now treats a successful bulk poll's
  pending result as authoritative instead of immediately issuing one singleton poll per handle.
  A whole-request terminal or malformed response uses the bounded second-attempt policy below;
  known per-item failures remain attached to their own handles.
  No artifact schema, recipe, pipeline version, or backfill behavior changes.
- **Implemented (GH#1318): mixed-result recovery and bounded second attempts.** The Python client
  now returns per-job/per-handle outcomes for mixed enqueue and poll responses, so accepted,
  replayed, completed, and still-pending siblings remain authoritative when another item fails.
  Known per-item rejections remain errors without pointless resubmission. Unknown outcomes get one
  recovery round: more than five are retried in a second batch, while five or fewer are isolated;
  a second failed batch does not recurse. Payload-free structured events report batch, retry,
  singleton-fallback, and schema-retry counts. No artifact schema, recipe, pipeline version, or
  backfill behavior changes.
- **Implemented (2026-08-30): batch-only deferred-sweep recovery and bounded observation.** The
  sweep's v2 pass is stricter than the normal interactive client: every real v2 handle receives one
  bulk poll and, when necessary, one bulk recovery poll; an absent or unknown second outcome is
  recorded as unobserved and left for the next cadence, never sent through `reconcile()` for a
  singleton Worker read. Legacy queue-only capsules are rebuilt into `InferenceJob`s and sent via
  bounded `enqueue_batch()` calls before their first poll. Start/end JSON summaries split the
  client-owned deferred registry into v1-dispatched, v2-dispatched, v2-deferred, and direct-deferred
  work; the four-times-daily sweep requests one authenticated `GET /v2/stats?detail=1` snapshot
  to add the coordinator's independent queue, route, and failure diagnostics. Frequent producer
  telemetry retains the default constant-cost `/v2/stats` snapshot, rather than repeating those
  historical reads for every worker invocation.
  V1 intentionally gains no R2 ledger, endpoint, or scan: it remains on its existing temporary
  singleton reaping path while its backlog drains. **Deviation, maintainer-approved 2026-08-30:**
  the scheduled pass is raised from 30 minutes within a 40-minute Actions timeout to 90 minutes
  within 105 minutes. The observed legacy B2 registry needs materially more time after snapshot and
  maintenance work to poll and durably consume already-finished v1 results; a 15-minute teardown
  margin prevents GitHub from cancelling that verified completion. This increases scheduled runner
  time temporarily, but does not enumerate unknown R2 records or change dispatch rate. Revert to a
  shorter pass when the client-owned v1 registry is empty. **Production follow-up:** the first
  bounded run was killed at the 40-minute job limit without a summary because snapshot construction
  still issued serial B2 reads before its first log or deadline check. Snapshot loading now emits a
  flushed start event, reads at most 16 records concurrently, records listed/loaded/omitted counts,
  and stops admitting new reads at the deadline so the remaining tail waits for the next six-hour
  pass. No artifact schema, recipe, pipeline version, or backfill behavior changes.
- Round out the bulk client API and observability beyond Phase 1's minimum: retain the `JobHandle`
  public contract with `backend="llm-dispatch-v2"` explicit in every v2 handle; emit one structured
  event per ingress batch, claim plan, paced provider start, actual attempt, retry authorization,
  completion batch, lease reaping, and cleanup batch; track remaining Free-plan headroom (cron
  ticks, admitted bundles, DO requests/rows split by ingestion vs. dispatch-lifecycle, Worker
  requests, active bundle/call count, planned-versus-actual starts, token-estimate error, route
  gaps/buffer state, unknown-attempt count/age, lease deadline, calibration margin, aging
  promotions) without logging request payloads or provider credentials.
- Migrate remaining GitHub workflows to v2 by configuration, one workflow/task/route family at a
  time, once Phase 1's dominant-site cutover and Phase 2/3 have proven stable.

## Rollout incident retrospective (2026-08-18) — read before building Phase 2–4

Phase 1 (PR #1253) and Phase 2's dispatch pipeline (PR #1254) both landed with passing code review
and passing tests. Production stayed broken through **six sequential hotfixes** before a single
`enqueue-batch` call ever completed a real round trip against `citypods-llm-dispatch-v2`. Each bug
below independently passed its own review and its own test suite; none would have been caught by
reading the diff harder. They needed **live traffic against the real Cloudflare binding, secrets,
and Workers Logs surface** — something no test in this repo (or in the incident's own local repro
attempts) exercises. List order is discovery order, not severity: **later bugs were masked by
earlier ones** — a real request had to clear bug *N* before bug *N+1* could even manifest, so each
fix "worked" (no error, or a different error) right up until the next one blocked it.

1. **`RoutingStorage`'s `cas_capable` gate silently blocked every B2 payload write ([PR
   #1256](https://github.com/BashfulBits/city-meeting-podcasts/pull/1256)).** `enqueue_batch`/
   `poll_batch` (`citypods/compute/llm.py`) wrote/read job payloads through `self.storage` directly.
   In production that's `citypods.storage.routing.RoutingStorage` (B2 primary + R2 coordination);
   its `COORDINATION_PREFIXES` allow-list correctly excludes `payloads/`/`results/` (they're
   B2-resident by design, not R2 coordination state), so those keys routed to the B2 primary and
   `RoutingStorage.put_cas`/`get_bytes` then, correctly per their own invariant, refused the call —
   B2 is deliberately marked non-`cas_capable` there. Every write raised `NotImplementedError`
   before the batch ever reached the Worker over HTTP, silently swallowed by the caller's own
   per-item error handling. **Missed because:** the client-side test suite
   (`tests/test_compute_llm_dispatch_v2.py`) used a flat `MockStorage` with `cas_capable = True`
   everywhere — it doesn't reproduce prefix-based routing, so it can't fail this way no matter what
   the code does. **Guard for later phases:** any new client-side storage access for job
   payloads/results must go through `_storage_client()` (which now reaches past the router to its
   `.primary` backend) — never a raw `self.storage` call — and any test exercising it needs a real
   `RoutingStorage` instance, not a flat mock, or it proves nothing.

2. **`_chapter_job_result` re-polled the entire stale v1 backlog on every run ([PR
   #1257](https://github.com/BashfulBits/city-meeting-podcasts/pull/1257)).** It called
   `backend.reconcile()` on *every* `JobHandle` `run_inference` returned, including a pre-existing
   deferred handle from before `LLM_DISPATCH_V2_URL` was even configured (`backend !=
   "llm-dispatch-v2"`). v1 never had a poll-batch endpoint, so reconciling one meant one `GET
   /v1/requests/{id}` Worker invocation per stale episode, on *every* chapter-agenda/chapter-locator
   run, with no staleness cutoff short of `llm_deferred.py`'s 38-day TTL — measured at ~1980 such
   polls in under 10 minutes against the real backlog, all returning `202` (still pending), zero
   progress. **Guard for later phases:** never inline-reconcile a handle whose `backend` isn't the
   current dispatch generation's own value; leave all cross-generation reconciliation to the
   deferred sweep's own (batched-where-possible, far less frequent) cadence. This will recur for
   the *next* backend generation too if a future migration doesn't repeat this exclusion.

3. **Workers Logs (dashboard observability toggle) isn't config-as-code by default ([PR
   #1257](https://github.com/BashfulBits/city-meeting-podcasts/pull/1257)).** Logs were enabled by
   hand in the dashboard to diagnose the incident and reverted to disabled on the very next
   `wrangler deploy`, because `wrangler.jsonc` never declared `observability.enabled`. **Guard:**
   every dashboard-settable deploy-relevant setting this project relies on (observability, cron
   triggers, anything else added in Phase 2–4) must be declared explicitly in `wrangler.jsonc`, not
   left as an assumed-persistent out-of-band toggle — an undeclared setting resets to wrangler's
   default on every deploy, silently.

4. **`dispatch_v2_url`/`dispatch_v2_auth_token` were never wired into every backend construction
   site ([PR #1258](https://github.com/BashfulBits/city-meeting-podcasts/pull/1258)).**
   `LLMBackendConfig` (`citypods/compute/llm.py`) has no env-reading `__post_init__` — a field
   omitted from a manual `LLMBackendConfig(...)` call is `None`, period, regardless of what's set in
   the environment. `citypods/run.py`'s `tag_backend` (the actual backend the tag lane uses) and
   `citypods/tournament.py`'s `_backend()` both hand-rolled only `dispatch_url`/
   `dispatch_auth_token` and were never updated when v2 shipped, so every `queue_only=True` policy
   from those two fell straight through to the legacy v1 branch — regardless of secrets, env vars,
   or any other fix being correct. Only `_chapter_llm_backend` (`citypods/stages.py`) and
   `scripts/llm_deferred_sweep.py` built from `LLMBackendConfig.from_env()`, the complete source of
   truth, and were therefore ever correctly wired. **Guard for later phases:** every
   `LiteLLMBackend`/`LLMBackendConfig` construction site must build from `.from_env()` via
   `dataclasses.replace()`, overriding only the fields that specific call site actually owns — never
   hand-copy a subset of env vars into a fresh `LLMBackendConfig(...)` call. This closes the bug
   class for any *future* field added to `.from_env()` too, not just today's.

5. **`BEARER_TOKEN` was unset on the deployed Worker (operational, not code).** `validateConfig(env)`
   runs before any routing, so every request — including unauthenticated `/healthz` — failed with
   `"Invalid config: BEARER_TOKEN must be set"`. This produced literally zero Durable Object activity
   (the DO was never reached) while looking, from the Worker's invocation count alone, like traffic
   was landing. **Guard:** `/healthz` (or an equivalent auth-free, DO-free endpoint) is the fastest
   possible live-signal check whenever "the DO shows nothing" is reported — it isolates
   config/secrets problems from RPC/binding/application problems in one request, with no auth token
   needed to run it.

6. **`console.error("x failed", err)`'s second argument never reaches Workers Logs ([PR
   #1259](https://github.com/BashfulBits/city-meeting-podcasts/pull/1259)).** Cloudflare's exported
   Workers Logs reliably capture only `console.error`'s first **string** argument — an `Error`
   object passed alongside it is dropped entirely, even after adding a custom Logs field in the
   dashboard, and the Durable Object's own RPC-transport trace for the same call can report
   `outcome: "ok"` even when the *caller* is about to throw, so there was no error detail anywhere
   to recover without a code change. **Guard:** every `console.error`/`errorResponse` in this
   Worker must render a thrown value into a string (`describeError()`-style: name + message + stack,
   or `String(err)` as a fallback) before logging or returning it — never pass a bare `Error` as a
   second argument and assume it'll show up somewhere.

7. **`LLMSchedulerDO` never extended `DurableObject` — the actual root cause of the entire day ([PR
   #1260](https://github.com/BashfulBits/city-meeting-podcasts/pull/1260)).** `index.js`'s
   `getCoordinator()` calls `env.LLM_SCHEDULER.getByName("global-v2")` — Cloudflare's
   named-Durable-Object RPC binding style, which requires the class itself to `extend DurableObject`
   (from `"cloudflare:workers"`) to support RPC method calls at all. `LLMSchedulerDO` never did this,
   from Phase 1's very first deploy. Every `enqueueBatch`/`pollBatch`/`resolveUnknownBatch` call
   failed with ``TypeError: The receiving Durable Object does not support RPC, because its class was
   not declared with `extends DurableObject` `` — invisible until bug 6's fix surfaced the real
   message, and invisible to every local repro attempt because **this repo's own test suite
   constructs `new LLMSchedulerDO(...)` directly and calls its methods directly**, bypassing the
   real binding/RPC layer this bug lives in entirely. Bugs 1–4 above were all real, independently
   necessary fixes — none of them could ever matter until a request reached a *working* RPC call,
   and none of them ever did, because this was broken underneath all of them the whole time. Fixed
   with a dynamic `import("cloudflare:workers")` (falling back to a plain class under Node, since
   that module only exists in the real Workers runtime) and a regression test asserting
   `LLMSchedulerDO.prototype`'s chain extends something other than plain `Object` — a guard against
   the exact failure mode recurring, not a way to exercise the real platform requirement under
   `node --test`.

**Before shipping any new `coordinator.js` RPC method in Phase 2–4** (`claimDispatchWindow`,
`attemptStarted`, `authorizeRetry`, `completeBatch`, and anything added later): a green `node --test`
run proves the SQL/business logic works, and nothing more — it does **not** prove the method is
reachable at all through the real binding. Deploy to a real Cloudflare account (even a throwaway
one) and drive it with a real authenticated HTTP request before considering any new RPC method
done, and confirm the call shows up in the DO's own `jsrpc` trace (not just "the client saw no
error" — see bug 1, where the client saw no error for a different reason).

A related, non-review/44 operational gotcha hit repeatedly while testing this rollout: cancelling a
`chapter-agenda`/`chapter-locator` GitHub Actions run mid-flight does not run its
`finally: maintenance_lease.release()` cleanup (`citypods/run.py`) — GitHub Actions' hard-kill on
cancel doesn't give Python's `finally` a chance to execute — leaving
`maintenance-leases/agenda-chapter-reset.json` held for its full 6-hour TTL
(`MAINTENANCE_LEASE_TTL_SECONDS`, `citypods/ops/maintenance_leases.py`). Deleting that R2 object
directly is exactly equivalent to the lease never having been taken (`acquire()` treats a missing
object as free) and is the fastest unblock short of waiting out the TTL. This is a pre-existing
property of the maintenance-lease mechanism itself, not something Phase 1/2 introduced — noted here
only because it repeatedly interrupted testing this rollout and is easy to mistake for a v2 dispatch
problem when it happens mid-incident.

## Durable Objects rows-read overage retrospective (2026-08-27) — read before adding any DO query

A second production incident, unrelated to the 2026-08-18 rollout bugs but sharing their defining
property: it could not be found by reading the diff, every test in this repo passed throughout, and
the code involved had been reviewed and shipped as correct.

### What happened

`LLMSchedulerDO` exhausted the Workers Free plan's **5,000,000 Durable Objects rows-read/day**
budget. Once spent, every `jsrpc` call into the DO threw `Exceeded allowed rows read in Durable
Objects free tier.` (153 of 2,000 sampled Workers Logs entries), so the cron dispatch tick,
`enqueueBatch`, and `pollBatch` all failed until the daily reset.

The metrics graph carried the diagnosis in plain sight: **rows read climbing steadily all day while
rows written stayed flat at ~21k**. Reads that grow while writes do not means per-tick read cost is
a function of *accumulated state*, not of workload — and a steadily rising line means the
accumulation is still going.

### Root cause

`claimDispatchWindow` ran two statements against `bundles` on **every** cron tick — the
lease-expiry sweep `UPDATE ... WHERE state='active' AND lease_expires_at < ?` and the
`SELECT active_call_count ... WHERE state='active'` admission check. Two independent defects
compounded:

1. **`bundles` carried only its `bundle_id` primary key.** Both statements filter on `state`, so
   both planned as `SCAN bundles`.
2. **Nothing in the codebase ever deleted from `bundles`.** One row accumulated per claimed bundle,
   forever, bounded only by `MAX_BUNDLES_PER_UTC_DAY` per day.

So **rows read per tick = 2 x |bundles|**, growing without bound. Instrumenting the real coordinator
(wrapping `sql.exec`, running an actual `claimDispatchWindow` against a seeded DB) attributed
**6,400 of a tick's 6,424 rows read — 99.6% — to exactly those two statements** at 3,200 accumulated
bundles. Back-solving from the observed ~6,667 rows/min at one tick per minute gives the same
~3,200, consistent with ~355 bundles/day since Phase 2 went live on 2026-08-18.

`attempts` had the same never-deleted property. It escaped the incident only because no query
scans it — a latent storage problem, not a read problem.

### Two wrong theories that cost a cycle each — and why

Worth recording, because both were plausible, both were argued from the code, and both were wrong.

1. **"The per-model candidate fan-out is reading the queue."** `claimDispatchWindow` queries up to
   32 models per tick. But each query is `LIMIT MAX_JOBS_PER_MODEL_CLAIM` (4), so the ceiling is a
   few hundred rows — an order of magnitude short of the observed number. **Arithmetic against the
   configured bounds ruled this out before any code changed; it should have been the first step.**
2. **"The `job_models JOIN jobs` claim query drives from the wrong table."** The theory was that
   `jobs.state = 'queued'` is satisfiable by `idx_jobs_state_priority_created`, so the planner
   *might* scan `jobs` and probe `job_models` per row. Reproducing it against `node:sqlite` —
   uniform and skewed distributions, up to 50k rows, with and without `ANALYZE` — **never once
   produced that plan**; SQLite consistently drove from `job_models` as intended. A rewrite based
   on this theory was committed and then reverted. The real amplification risk in that query is
   different and milder: the planner walks the *correct* index but must keep walking past rows
   filtered out by `jobs.state`, which only bites if stale `job_models` rows accumulate — and they
   do not, because they are deleted at lease time.

**Guard:** a hypothesis about query cost is worth nothing until it is *measured*. Both wrong
theories survived careful code reading and died within minutes of a real SQLite harness. Build the
harness first.

### Fix

- **`bundles (state, created_at)`.** Both statements become index seeks over the `active` rows only
  — a population `MAX_ACTIVE_BUNDLES` already bounds — so `lease_expires_at` is deliberately *not*
  in the key. `created_at` is, because it also makes the terminal-bundle prune an ordered seek.
  Same tick, same table sizes: **6,424 -> 30 rows read**.
- **Retention for `bundles` and `attempts`** (`BUNDLE_RETENTION_DAYS`/`ATTEMPT_RETENTION_DAYS`,
  default 7) on a bounded per-tick delete budget. Neither table has a B2 counterpart or a
  client-side reader, so unlike `jobs` both age out entirely inside the DO with no coordination. A
  bundle is removed only once terminal, past retention, **and** past its lease, so no late
  `completeBatch` or `authorizeRetry` can lose one it could still legitimately settle. `attempts`
  gains a `created_at` index so pruning is itself a bounded seek rather than the scan it exists to
  prevent.
- **`purgePendingBatch`/`confirmPurge` wired up.** Both shipped with Phase 2 *with tests* but were
  called from nothing, so terminal `jobs` rows and their B2 payload/result objects were never
  released. They now run from `scheduled()` on an hourly cadence.

### The trap inside the fix

Wiring up `purgePendingBatch` naively would have **reintroduced the same bug**. Its query filters
`state IN ('completed','failed') AND updated_at < ?`, but the only index was
`(state, priority, created_at)` — so it could seek on `state` and then had to read *every* terminal
row to filter and sort on `updated_at`: **60,189 VDBE ops at 6,000 terminal jobs**, versus 367 with
a `jobs (state, updated_at)` index.

This is the subtle form of the bug class and the reason the guard below needs two invariants: the
query plan says `SEARCH`, not `SCAN`, so it *reads* as correctly indexed while costing
`O(history)`.

### Follow-up: split terminal state ranges (2026-09-20)

The ordered index removed the original state-only filter cost but did not remove every form of
history-dependent work. SQLite still built a temp B-tree when `purgePendingBatch` combined
`completed` and `failed` with one global `ORDER BY updated_at`, so an hourly cleanup could read
roughly the full terminal history before returning its small batch (about 18,000 rows in the
observed case).

`purgePendingBatch` now performs separate `completed` and `failed` seeks, each ordered by
`(updated_at, id)`, and merges at most `2 * limit` rows in memory. Bundle pruning applies the same
pattern to `completed` and `expired` rows ordered by `created_at`. The whole-surface guard now
rejects temp B-trees used for ordering on growable tables, and the functional tests verify that
the two terminal states remain globally age-ordered without changing the batch limit. This is an
implementation-only fix: no schema migration, pipeline-version bump, or backfill is required.

### Standing guard: `workers/llm-dispatch-v2/test/rows-read.test.js`

Per-query plan assertions only protect the queries someone thought to assert on. The guard asserts
two invariants over the **whole RPC surface**, so a new method with the same defect fails without
anyone remembering to extend the file:

1. **No statement may `SCAN` a table that grows with traffic** (`jobs`, `job_models`, `bundles`,
   `attempts`). `routes` and `scheduler` are exempt: both are bounded by static config.
2. **Scale invariance** — the same operations against 10x the accumulated history must read about
   the same number of rows. This catches what (1) cannot, including the `SEARCH`-shaped trap above.

The estimator is a *scale-sensitivity probe, not a billing meter*: exact for the unbounded-scan
class, conservative elsewhere. It attributes the real matching row count to any seek whose only
constraint is `state=?` (however the predicate is written, `=` or `IN`), and assumes the whole table
when it cannot parse the predicate.

**It was validated by mutation testing, not assumed.** Dropping `bundles(state, created_at)`,
`jobs(state, updated_at)`, `attempts(created_at)`, or
`job_models(model, priority, created_at, job_id)`, or reverting the candidate lookup to a queue-head
scan, each fails at least one invariant. Two gaps surfaced only because of that exercise: the
estimator originally matched `state = 'x'` but not `state IN (...)` (so the purge trap escaped
both invariants), and the fixture originally seeded only terminal history (so `job_models` never
grew and its index was uncovered). **Any change to this guard must be re-validated the same way — a
guard test that has never been seen to fail is not evidence of anything.**

### Retired: the rollout compatibility migrations (2026-08-28)

Phase 2's `claimDispatchWindow` shipped with two bounded, cron-tick-throttled compatibility
migrations, both now retired from the codebase:

- **`job_models` backfill.** Historical `jobs` rows written before `job_models` existed had no
  index entry, so a forward-only cursor walked a fixed rowid high-water mark set at rollout,
  indexing each one's allowed models in bounded per-tick batches (`_backfillQueuedJobModels`,
  `MAX_QUEUED_JOB_MODEL_BACKFILL_PER_CLAIM`).
- **Legacy `retryable` recovery.** Deployments before the final-5xx durable-retry fix left some
  jobs stuck in a `retryable` state that current code never reads. A second bounded pass
  (`_recoverLegacyRetryableJobs`, `MAX_LEGACY_RETRYABLE_RECOVERY_PER_CLAIM`) recovered them into
  `queued`, sharing a daily read/write-unit budget with the backfill above
  (`MAX_MIGRATION_WRITE_UNITS_PER_UTC_DAY`/`MAX_MIGRATION_ROWS_SCANNED_PER_UTC_DAY`).

Both completions latch permanently in `scheduler.job_models_backfill_complete` and
`scheduler.legacy_retryable_recovery_complete`, so once set they short-circuit their own migration
on every later tick regardless of the throttle knobs' values. A 2026-08-28 Data Studio query against
the live production instance (`f1bb60c9b364...`) confirmed both flags read `1` — both migrations had
already finished — so the migration methods, their static write-unit constants, their config knobs
(`_maxQueuedJobModelBackfillPerClaim`, `_maxLegacyRetryableRecoveryPerClaim`,
`_maxMigrationWriteUnitsPerUtcDay`, `_maxMigrationRowsScannedPerUtcDay` and the matching
`validateConfig`/`wrangler.jsonc` entries), and their per-tick state threading through
`claimDispatchWindow` and `_rollUtcDayIfNeeded` were all removed as dead code, along with the tests
that only existed to exercise them.

The `scheduler` columns those migrations wrote (`job_models_backfill_complete` and its siblings,
listed in "Data model" above) were deliberately **not** dropped from the live table — an unused
column on a single-row table costs nothing, and `ALTER TABLE ... DROP COLUMN` against production
data is an unnecessary risk for zero benefit. `_initSchema()`'s `CREATE TABLE IF NOT EXISTS` no
longer declares them, so a genuinely fresh DO instance is created without them; `_ensureColumn` no
longer retrofits them either, since every instance that needed the retrofit already has it.

`jobs.state`'s `retryable` value and the `job_models` index-only-queue behavior it depended on
(`claimDispatchWindow` deletes a job's `job_models` rows the moment it is leased, so a completed
historical backlog can never make a later model lookup walk terminal rows) are both unaffected by
this removal — current code simply never writes `retryable` any more.

## Implementation spec (build-unit handoff)

The sections above establish *what* and *why*; this section adds the *how* at a level literal
enough to hand one build unit at a time to a smaller model without it needing to make a design
decision — every type, RPC signature, and algorithm step is spelled out rather than described in
prose. This is a build-time reference, not a maturity level: this project's doc lifecycle
(`review/11` §3) has no rung above **L3 Dev-ready**, and this spec doesn't invent one — review/44
stays L3. Each unit below states its file, its exact contract, and what it must *not* do. Cross-
reference the prose sections above for rationale; this section states behavior only.

**Working order:** build and unit-test each unit against the pseudocode and table schemas below
*before* wiring it into the Phase 1/2 sequencing above. A unit that passes its own contract tests in
isolation (fake DO storage, fake B2, fake clock) is safe to integrate; do not skip straight to
integration testing.

### Unit 1 — SQL schema (`src/coordinator.js`, DO constructor; Phase 1 creates `jobs`+`scheduler`, Phase 2 adds the rest)

All tables are created with `CREATE TABLE IF NOT EXISTS` in the DO constructor, guarded by
`migrations` with `new_sqlite_classes` per the wrangler config. On cold start, the constructor first
checks the required tables, compatibility columns, one-time model migration, clustered table
shapes, and query-critical indexes/triggers through read-only catalog queries. A current schema
skips DDL and data migrations; an incomplete schema uses the initializer below, which logs the
specific phase if a storage operation fails. Timestamps are Unix milliseconds (`INTEGER`), not
ISO strings — comparisons and arithmetic must stay in integer ms throughout every unit below. No
table stores payload or response bytes.

```sql
CREATE TABLE IF NOT EXISTS jobs (
  id                          TEXT PRIMARY KEY,
  idempotency_key             TEXT NOT NULL UNIQUE,
  request_digest              TEXT NOT NULL,        -- hash of the normalized request body; see Unit 2
  provider_idempotency_key    TEXT,                  -- NULL unless the route's provider supports one
  state                       TEXT NOT NULL CHECK (state IN
                                 ('queued','leased','unknown_attempt','completed','retryable',
                                  'failed','purge_pending')),
  priority                    INTEGER NOT NULL DEFAULT 1 CHECK (priority IN (0,1)),
  policy_json                 TEXT NOT NULL,         -- opaque to the DO; passed through to the executor
  prompt_family                TEXT NOT NULL,
  input_token_estimate        INTEGER NOT NULL,
  max_output_token_estimate   INTEGER NOT NULL,
  payload_key                 TEXT NOT NULL,         -- B2 key, set at enqueue
  result_key                  TEXT,                  -- B2 key, set at completion
  lease_token                 TEXT,
  lease_route_id              TEXT,
  lease_expires_at            INTEGER,
  bundle_id                   TEXT,
  attempts                    INTEGER NOT NULL DEFAULT 0,
  transient_retry_count       INTEGER NOT NULL DEFAULT 0,
  created_at                  INTEGER NOT NULL,
  updated_at                  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_state_priority_created
  ON jobs (state, priority, created_at);   -- the ordering pass in Unit 4 scans this index

CREATE TABLE IF NOT EXISTS routes (
  route_id                TEXT PRIMARY KEY,
  rpm_window_start        INTEGER NOT NULL DEFAULT 0,
  rpm_count                INTEGER NOT NULL DEFAULT 0,
  tpm_window_start         INTEGER NOT NULL DEFAULT 0,
  tpm_reserved             INTEGER NOT NULL DEFAULT 0,
  full_token_budget        REAL NOT NULL DEFAULT 0,     -- refillable bucket; see Unit 4 step 4c
  token_budget_updated_at  INTEGER NOT NULL DEFAULT 0,
  provisional_reservation  INTEGER NOT NULL DEFAULT 0,
  settled_usage             INTEGER NOT NULL DEFAULT 0,
  cost_accumulated          REAL NOT NULL DEFAULT 0,
  throttle_streak           INTEGER NOT NULL DEFAULT 0,
  last_provider_status      INTEGER,
  blocked_until             INTEGER,
  buffer_seconds            REAL NOT NULL DEFAULT 0      -- adaptive 429 buffer; see Unit 6
);

CREATE TABLE IF NOT EXISTS bundles (
  bundle_id            TEXT PRIMARY KEY,
  execution_token      TEXT NOT NULL,
  state                TEXT NOT NULL CHECK (state IN ('active','completed','expired')),
  lease_expires_at     INTEGER NOT NULL,
  active_call_count    INTEGER NOT NULL DEFAULT 0,
  dispatch_window_end  INTEGER NOT NULL,
  created_at           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
  attempt_id              TEXT PRIMARY KEY,
  job_id                  TEXT NOT NULL,
  route_id                TEXT NOT NULL,
  planned_at               INTEGER NOT NULL,
  actual_start_at          INTEGER,
  actual_end_at            INTEGER,
  observed_input_tokens    INTEGER,
  observed_output_tokens   INTEGER,
  start_state              TEXT NOT NULL CHECK (start_state IN ('planned','started','unknown')),
  outcome                  TEXT CHECK (outcome IN
                              ('success','retryable_error','terminal_error','deferred_late')),
  provider_status_code     INTEGER,
  gateway_correlation_id   TEXT,
  created_at               INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS estimates (
  key                      TEXT PRIMARY KEY,   -- "<route_id>:<model>:<prompt_family>"
  margin_tokens             INTEGER NOT NULL,
  sample_count              INTEGER NOT NULL DEFAULT 0,
  recent_observed_summary   TEXT,               -- bounded JSON array, see Unit 5
  updated_at                INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduler (
  id                          INTEGER PRIMARY KEY CHECK (id = 1),  -- singleton row, always id=1
  utc_day                     TEXT NOT NULL,     -- "YYYY-MM-DD"
  bundle_count_today          INTEGER NOT NULL DEFAULT 0,
  jobs_ingested_today         INTEGER NOT NULL DEFAULT 0,
  cleanup_cursor               TEXT,
  next_maintenance_alarm_at    INTEGER
);
```

An already-migrated instance's `scheduler` row also still carries the columns the two rollout
compatibility migrations wrote (`job_models_backfill_complete`, `job_models_backfill_high_watermark`,
`job_models_backfill_cursor`, `job_models_backfill_pending_rowid`, `job_models_backfill_model_offset`,
`legacy_retryable_recovery_complete`, `legacy_retryable_recovery_job_id`,
`legacy_retryable_recovery_model_offset`, `migration_rows_scanned_today`,
`migration_write_units_today`) — left in place rather than dropped, since an unused column on a
single-row table costs nothing and `ALTER TABLE ... DROP COLUMN` against live production data is an
unnecessary risk for zero benefit. `_initSchema()`'s `CREATE TABLE IF NOT EXISTS` above is what a
brand-new instance actually creates today; see "Retired: the rollout compatibility migrations" below.

**Do not** add a `payload` or `response` column to any table above — B2 is the sole store for those
(see "B2-only payload storage"). **Do not** use `AUTOINCREMENT` ids — every id (`jobs.id`,
`attempts.attempt_id`, `bundles.bundle_id`) is a caller-supplied UUID/ULID so retries are
idempotent by construction; a DB-assigned id would make a retried insert non-idempotent.

### Unit 2 — `enqueueBatch` RPC (`src/coordinator.js`; Phase 1)

```
enqueueBatch(jobs: EnqueueJobInput[]) -> EnqueueBatchResult

type EnqueueJobInput = {
  id: string                       // caller-supplied UUID, becomes jobs.id
  idempotency_key: string
  request_digest: string           // sha256 of the normalized request body, hex
  policy_json: string
  prompt_family: string
  input_token_estimate: number
  max_output_token_estimate: number
  payload_key: string              // B2 key the CALLER already wrote the payload to, directly,
                                    // before assembling the batch -- not the ingress Worker; see
                                    // "Cloudflare connection and subrequest limits"
  priority?: 0 | 1                 // default 1 if omitted
}

type EnqueueBatchResult = {
  accepted: { id: string }[]
  rejected: { id: string, reason: 'daily_cap_exceeded' | 'idempotency_conflict' }[]
}
```

Algorithm (one SQLite transaction for the whole batch — do not open a transaction per job):

1. Roll `scheduler.utc_day` forward if the current UTC date differs from the stored one, resetting
   `bundle_count_today` and `jobs_ingested_today` to 0 in the same write.
2. For each input job, in array order:
   a. If `scheduler.jobs_ingested_today + (count accepted so far in this call) >=
      MAX_JOBS_PER_UTC_DAY`, add it to `rejected` with reason `daily_cap_exceeded` and continue to
      the next job — **do not** abort the whole batch; partial acceptance is correct.
   b. Look up `idempotency_key` in `jobs`. If a row exists:
      - If its `request_digest` matches, add its existing `id` to `accepted` (idempotent replay —
        this is not a new job) and continue.
      - If its `request_digest` differs, add to `rejected` with reason `idempotency_conflict` — this
        is a reused key with different content, and must fail loudly per the ingress API's stated
        contract, never silently overwrite.
   c. Otherwise, `INSERT` a new `jobs` row: `state='queued'`, `attempts=0`,
      `created_at=updated_at=now()`, `priority = input.priority ?? 1`, all other columns copied
      from the input. Add `id` to `accepted`.
3. Increment `scheduler.jobs_ingested_today` by the number of newly-inserted rows (not replays, not
   rejections).
4. Commit. Return `{ accepted, rejected }`.

**Do not** call `attemptStarted`, touch `routes`, or perform any B2 I/O inside this RPC — the DO
never reads B2 payloads (see "Components and responsibilities"). The *caller* writes the B2 payload
directly, with its own credentials, before calling `enqueueBatch` — not the ingress Worker, and not
this RPC — per the "Ingress and status APIs" ordering. **This keeps `enqueueBatch`'s own cost at one
SQLite transaction regardless of batch size** — no B2 subrequest anywhere in this RPC or its calling
HTTP handler — which is what lets `ENQUEUE_BATCH_MAX` safely target low hundreds to low thousands of
jobs per call without approaching the Free-tier 50-subrequest-per-invocation ceiling (see "Cloudflare
connection and subrequest limits").

### Unit 3 — `pollBatch` RPC (`src/coordinator.js`; Phase 1)

```
pollBatch(ids: string[]) -> PollBatchResult

type PollBatchResult = {
  statuses: {
    id: string
    state: JobState                 // the jobs.state enum value
    result_key: string | null       // present once state === 'completed'
    error: string | null            // present once state === 'failed'
    attempts: number
  }[]
}
```

Single `SELECT id, state, result_key, error_json, attempts FROM jobs WHERE id IN (...ids)`, one
query for the whole batch — **do not** loop one query per id. An id not found returns no entry in
`statuses` (the caller distinguishes "not found" from every real state by absence, not a sentinel
state string). The ingress Worker's `poll-batch` HTTP handler returns this RPC's `result_key`s
**unresolved** — it does not read the referenced B2 objects itself. Neither the DO nor the ingress
Worker ever reads B2 in this path; a caller that wants a specific job's full result reads that one
B2 object directly, itself, only when it actually needs the bytes (see "Ingress and status APIs").
This keeps `pollBatch`'s HTTP handler at one DO RPC regardless of `POLL_BATCH_MAX`, for the same
reason `enqueueBatch`'s handler stays O(1) — see "Cloudflare connection and subrequest limits."

### Unit 4 — `claimDispatchWindow` RPC (`src/coordinator.js`; Phase 2) — admission, ordering, pacing

```
claimDispatchWindow(now: number, windowSeconds: number) -> ClaimResult

type ClaimResult = {
  bundle_id: string | null          // null iff jobs is empty
  execution_token: string | null
  jobs: {
    id: string
    payload_key: string
    lease_token: string
    route_id: string
    token_reservation: number
    wait_ms: number                 // relative to RPC response receipt — see "execution flow" step 5
    not_before_at: number           // absolute, audit-only
    min_inter_request_gap_ms: number
  }[]
}
```

One SQLite transaction for the whole call. Pseudocode (variable names match the table columns
above):

```
function claimDispatchWindow(now, windowSeconds):
  if scheduler.bundle_count_today >= MAX_BUNDLES_PER_UTC_DAY: return empty ClaimResult
  if count(bundles WHERE state='active') >= MAX_ACTIVE_BUNDLES: return empty ClaimResult
  if sum(bundles.active_call_count WHERE state='active') >= MAX_IN_FLIGHT_LLM_CALLS:
    return empty ClaimResult

  # Each enqueue writes one job_models row per canonical allowed model, including one with no route
  # yet. A later route-catalog addition then makes the existing job searchable without a migration.
  # (The one-time rollout backfill that indexed pre-index historical rows into job_models completed
  # and was retired -- see "Retired: the rollout compatibility migrations" below.)
  model_pools = rankModelsByCapacity(routes ledger, catalog, now, windowSeconds)
  chosen = []
  seen_routes = {}
  for model_pool in model_pools ordered by capacity_fraction DESC:
    if len(chosen) >= MAX_BUNDLE_JOBS: break
    candidates = SELECT jobs.* FROM job_models JOIN jobs
                 WHERE model=model_pool.model AND jobs.state='queued'
                 ORDER BY priority ASC, created_at ASC LIMIT MAX_JOBS_PER_MODEL_CLAIM
    for job in candidates:
      if job already chosen: continue       # a multi-model policy appears in one pool per model
      # Prefer the highest-score route of this model, opening a new route lane before reusing one.
      for route in routesEligibleFor(job, model=model_pool.model) ordered by route_fraction DESC:
        is_new_lane = route.route_id not in seen_routes
        if is_new_lane and len(seen_routes) >= MAX_CONCURRENT_ROUTE_LANES: continue
        if routeAlreadyHasNJobsInThisBundle(route, chosen) >= MAX_JOBS_PER_ROUTE_PER_BUNDLE: continue
        if not routeHasCapacityFor(route, job, now, windowSeconds): continue  # exact final gate
        chosen.append({job, route})
        seen_routes[route.route_id] = true
        break

  if chosen is empty: return empty ClaimResult

  bundle_id = uuid()
  execution_token = uuid()
  INSERT INTO bundles (bundle_id, execution_token, state='active',
                        lease_expires_at=now+LEASE_DURATION_SECONDS*1000,
                        active_call_count=len(chosen), dispatch_window_end=now+windowSeconds*1000,
                        created_at=now)

  result_jobs = []
  for route_id, route_group in groupBy(chosen, 'route_id'):
    lane_time = now   # each route lane sequences its own jobs independently
    for {job, route} in route_group (in the order selected above):
      wait_ms, not_before_at, reservation = computeRouteLaneWait(route, job, lane_time, now)
      if not_before_at + estimatedCallDurationCeiling > dispatch_window_end:
        continue    # "returns no job whose normal safe start is after the window deadline"
      lease_token = uuid()
      UPDATE jobs SET state='leased', lease_token=lease_token, lease_route_id=route.route_id,
                       lease_expires_at=bundles.lease_expires_at, bundle_id=bundle_id,
                       updated_at=now WHERE id=job.id
      applyProvisionalReservation(route, reservation, not_before_at)   # advances route's ledger
      result_jobs.append({id, payload_key, lease_token, route_id, token_reservation=reservation,
                           wait_ms, not_before_at, min_inter_request_gap_ms})
      lane_time = not_before_at + min_inter_request_gap_ms   # next job in this lane starts from here

  scheduler.bundle_count_today += 1
  return { bundle_id, execution_token, jobs: result_jobs }
```

`routeHasCapacityFor` and `computeRouteLaneWait` implement the RPM-gap / rolling-TPM / full-bucket /
buffer / `blocked_until` reasoning from "Claim, ordering, pacing, and execution flow" steps 3–5 —
write these as pure functions over a `routes` row plus `now`, so they're unit-testable without a
DO transaction around them. `token_reservation = max(job.input_token_estimate +
job.max_output_token_estimate, configured floor, estimates table's calibrated margin for
route_id:model:prompt_family)` — never lower than any of the three.

**Do not** let `wait_ms` be computed from `now` at claim time and then reused verbatim by the
executor — the "execution flow" section is explicit that `wait_ms` is measured *from RPC response
receipt*, so the executor (Unit 6) must apply it relative to when its own `fetch` to the DO
resolves, not relative to `now` inside this function.

**Do not** remove or raise the `MAX_CONCURRENT_ROUTE_LANES` cap in pass 1/pass 2 above without
re-verifying Cloudflare's simultaneous-connection limit (see "Cloudflare connection and subrequest
limits") — it exists so Unit 6's executor never needs more concurrent outbound connections than the
platform allows per invocation. `MAX_BUNDLE_JOBS` may still profile higher than
`MAX_CONCURRENT_ROUTE_LANES`; extra jobs sequence behind an already-open lane
(`MAX_JOBS_PER_ROUTE_PER_BUNDLE`) rather than opening a new one.

### Unit 5 — `completeBatch` RPC (`src/coordinator.js`; Phase 2)

```
completeBatch(bundle_id: string, execution_token: string, results: AttemptResult[]) -> void

type AttemptResult = {
  job_id: string
  lease_token: string
  attempt_id: string
  planned_at: number
  actual_start_at: number | null    // null iff never started (deferred_late)
  actual_end_at: number | null
  observed_input_tokens: number | null
  observed_output_tokens: number | null
  outcome: 'success' | 'retryable_error' | 'terminal_error' | 'deferred_late'
  provider_status_code: number | null
  gateway_correlation_id: string | null
  result_key: string | null         // B2 key, present iff outcome === 'success'
}
```

One transaction. First: `SELECT execution_token FROM bundles WHERE bundle_id=?`; if it doesn't
match the caller's `execution_token`, or the bundle row doesn't exist, **return silently as a
no-op** (stale completion — see "Timeout and 429 behavior"). Otherwise, for each `AttemptResult`:

1. `INSERT INTO attempts` with all supplied fields.
2. `SELECT lease_token, state FROM jobs WHERE id=job_id`. If `lease_token` doesn't match, skip this
   job (stale/duplicate completion for an already-settled job) — do not error the whole batch.
3. Map `outcome` to the job's new `state`: `success -> 'completed'` (set `result_key`),
   `retryable_error -> 'retryable'`, `terminal_error -> 'failed'`, `deferred_late -> 'queued'`
   (return it to the pool, clear `lease_token`/`bundle_id`, **do not** increment `attempts` for a
   `deferred_late` outcome — it was never actually started).
4. Settle the route's provisional reservation: if `observed_input_tokens`/`observed_output_tokens`
   are present, replace the provisional reservation for this attempt with the observed usage;
   otherwise leave the conservative estimate as the settled usage. **Never** move the route's
   next-safe-time earlier than what an already-admitted later job in the same lane assumed — only
   release capacity forward, per "The DO never pulls a future reservation forward."
   `actual_end_at - actual_start_at` beyond the estimate is fine to note for calibration (Unit 7)
   but must not retroactively shrink another job's already-issued `wait_ms`.
5. Mark `bundles.state='completed'` once every leased job for this bundle has a terminal or
   requeued state.

### Unit 6 — Executor (`workers/llm-dispatch-v2/src/index.js` scheduled handler; Phase 2)

```
async function scheduled(event, env, ctx):
  plan = await coordinator.claimDispatchWindow(Date.now(), DISPATCH_WINDOW_SECONDS)
  if plan.jobs.length === 0: return   # no B2 access, no further DO calls — "no-work cron ticks
                                        #  have no B2 access" from the test plan
  received_at = Date.now()             # wait_ms is relative to THIS instant, not plan-build time

  lanes = groupBy(plan.jobs, 'route_id')
  results = []
  await Promise.allSettled(lanes.map(async (lane_jobs) => {
    predecessor_actual_start = null
    for job in lane_jobs (in the order the DO returned them):
      target_time = received_at + job.wait_ms
      if predecessor_actual_start !== null:
        target_time = max(target_time, predecessor_actual_start + job.min_inter_request_gap_ms)
      if target_time > plan.bundle deadline (received_at + DISPATCH_WINDOW_SECONDS*1000):
        results.push({...deferred_late fields, job_id: job.id, lease_token: job.lease_token,
                       outcome: 'deferred_late'})
        continue   # skip; do not sleep past the window
      await sleepUntil(target_time)
      payload = await b2.getJson(job.payload_key)   # read AFTER the wait, not before
      attempt_id = uuid()
      if routeSupportsProviderIdempotency(job.route_id):
        idempotency_header = job.provider_idempotency_key   # from the job's own stored key
      else:
        await coordinator.attemptStarted(job.id, job.lease_token, attempt_id, Date.now())
      actual_start = Date.now()
      predecessor_actual_start = actual_start
      response = await callAiGateway(job, payload, idempotency_header, abortSignal)
      actual_end = Date.now()
      if response.status === 429:
        auth = await coordinator.authorizeRetry(job.id, job.lease_token, attempt_id, Date.now())
        if auth.authorized: continue-this-lane-with-retry-barrier(auth.retry_not_before)
        else: results.push({...terminal_error from this 429})
        continue
      if response.ok:
        result_key = `results/${job.id}/${job.lease_token}.json`
        await b2.putJson(result_key, response.body)   # write BEFORE completeBatch
        results.push({job_id: job.id, lease_token: job.lease_token, attempt_id, outcome: 'success',
                       result_key, actual_start_at: actual_start, actual_end_at: actual_end,
                       observed_input_tokens, observed_output_tokens, provider_status_code: 200})
      else:
        results.push({...terminal_error or retryable_error per status code})
  }))

  await coordinator.completeBatch(plan.bundle_id, plan.execution_token, results)
```

**Do not** start any lane's first request before its `wait_ms` has elapsed *from `received_at`*, and
**do not** let one lane's `await` block another lane — `Promise.allSettled` over independent lane
loops, never a single sequential loop across lanes. **Do not** call `b2.getJson` for any job before
its computed `target_time` — reading the payload early doesn't save time (the wait is about provider
pacing, not I/O) and complicates the "no B2 access on a no-work tick" invariant if the wait is later
aborted.

**`Promise.allSettled` over all of `lanes` is safe here — no separate concurrency limiter needed in
this unit — only because Unit 4 already caps the number of distinct routes (lanes) `chosen` at
`MAX_CONCURRENT_ROUTE_LANES` at claim time.** Within one lane, every step is sequential (`await`
chained), so a lane never holds more than one outbound connection open at once; across lanes,
`Promise.allSettled` runs at most `MAX_CONCURRENT_ROUTE_LANES` of them concurrently, which is why
that constant is set with headroom under Cloudflare's 6-simultaneous-connection-per-invocation limit
(see "Cloudflare connection and subrequest limits"). **Do not** add a client-side semaphore/worker-pool
around this `Promise.allSettled` as a "fix" if profiling ever shows more than
`MAX_CONCURRENT_ROUTE_LANES` lanes in a plan — that would silently defer jobs the DO's ledger already
reserved provisional capacity for, past their planned `wait_ms`, without the DO ever finding out; fix
it at the source, in Unit 4's selection cap, not here.

**This just-in-time-per-lane read pattern is also what the "Cron pull vs. a Cloudflare Queue push"
profiling note above is counting on:** because a job's payload/response references aren't held past
its own step in its lane's loop, peak resident-payload count at any instant is bounded by concurrent
*lane* count (now hard-capped at `MAX_CONCURRENT_ROUTE_LANES`, not just softly bounded by GC
behavior), not by `MAX_BUNDLE_JOBS`. Do not "optimize" this into a bulk pre-fetch of every job's
payload at the top of `scheduled()` — that would recreate v1's whole-batch-resident shape and the
GC pressure that came with it, defeating the reason this pattern is worth profiling separately.

### Unit 7 — Calibration (`estimates` table; Phase 2, folds into `completeBatch`)

After step 4 of Unit 5, when `observed_input_tokens + observed_output_tokens` exceeds the current
`estimates` row's `margin_tokens` for that `route_id:model:prompt_family` key: `UPDATE estimates SET
margin_tokens = observed total, sample_count = sample_count + 1, updated_at = now`. **Never**
decrease `margin_tokens` from this path — the only way a margin goes down is a separate, explicit
configuration change (per "The calibrator is bounded and can only increase protection
automatically"). Insert a new row (`margin_tokens = ESTIMATE_MARGIN` floor) the first time a
route:model:prompt_family key is observed.

### Unit 8 — HTTP contracts (ingress Worker `src/index.js`; Phase 1)

All bodies are JSON, all responses `application/json`. Every endpoint requires the existing
authentication mechanism already used by v1 (reuse, do not reinvent).

```
POST /v2/jobs:enqueue-batch
  body:     { jobs: EnqueueJobInput[] }        // see Unit 2; each job's payload_key already points
                                                // to an object the CALLER wrote directly to B2;
                                                // length <= ENQUEUE_BATCH_MAX or 400
  200 body: EnqueueBatchResult                  // see Unit 2
  400:      { error: 'batch_too_large' | 'invalid_job', detail: string }

POST /v2/jobs:poll-batch
  body:     { ids: string[] }                   // length <= POLL_BATCH_MAX or 400
  200 body: { statuses: PollBatchResult['statuses'] }
            // result_key ONLY -- never inlined result bytes. The caller reads a specific job's
            // result directly from B2 itself, only when it actually needs it (see Unit 3).
  400:      { error: 'batch_too_large' }

POST /v2/jobs/{id}:schema-retry
  body:     {
               corrected_payload_key: string,
               corrected_request_digest: string,
               corrected_input_token_estimate: number
             }                                // CALLER already wrote this to B2, directly
  200 body: { id: string, idempotency_key: string }   // new job under the schema-retry namespace
  404:      { error: 'not_found' }

POST /v2/jobs:resolve-unknown-batch
  body:     { attempt_ids: string[] }
  200 body: { resolved: string[], not_found: string[] }

GET /healthz
  200 body: { ok: true }                          // no B2 or DO work — routing health only
```

**Do not** add any endpoint beyond these five to the public Worker, and do not add B2 I/O to any of
them. Route selection, ledger mutation, and B2 reads/writes never happen in the ingress Worker at
all — every endpoint above is validate-then-single-DO-RPC, so its own subrequest cost is O(1)
regardless of batch size (see "Cloudflare connection and subrequest limits"). The Worker never holds
B2 credentials.

### Unit 9 — Startup validator (`src/index.js` module scope, run once per isolate)

```
function validateConfig(env):
  assert(env.DISPATCH_WINDOW_SECONDS + env.MAX_RESPONSE_SECONDS + env.FINALIZATION_RESERVE_SECONDS
         <= env.LEASE_DURATION_SECONDS)
  assert(env.LEASE_DURATION_SECONDS < env.CRON_EXECUTION_LIMIT_SECONDS)
  assert(env.MAX_BUNDLES_PER_UTC_DAY < env.CRON_TICK_SECONDS's implied 1440 ticks/day)
  # Cloudflare's simultaneous-connection ceiling is 6/invocation on every plan (Free and Paid) --
  # this does NOT relax with a plan upgrade, unlike CPU time and subrequest count below. Fail closed
  # with headroom rather than trusting the initial-value table never drifts.
  assert(env.MAX_CONCURRENT_ROUTE_LANES <= 6,  # was 5 until 2026-10-23; cleanup now gated
         "MAX_CONCURRENT_ROUTE_LANES must leave headroom under Cloudflare's fixed 6-simultaneous-" +
         "connection-per-invocation limit (same on Free and Paid) -- see review/44 'Cloudflare " +
         "connection and subrequest limits'")
  # projected-usage-vs-75%-ceiling check, per "Bounded initial configuration":
  for each Free-resource row in that table, compute projected daily use from the above config and
  assert it stays under 0.75 * the row's included daily limit; throw a descriptive error naming
  which resource and by how much it's over, not a generic assertion failure.
```

Call this at module scope (not inside a request handler) so a bad deploy fails at the very first
invocation rather than partway through traffic.

## Test and acceptance plan

Unit and Miniflare tests must cover:

- one transaction admits no more than four jobs, respects the in-flight call cap, and never exceeds
  the same-route bundle cap;
- `priority=0` jobs are ordered ahead of `priority=1` jobs within an otherwise-eligible admission
  set; a `priority=0` job never bypasses a route's real capacity/pacing constraints — priority only
  breaks ties among otherwise-eligible jobs;
- admission ranks model pools by aggregate live capacity, reads only
  `MAX_JOBS_PER_MODEL_CLAIM` indexed candidates per nonzero pool, and applies the exact per-job
  capacity calculation only to that bounded candidate set; 402-blocked, paused, and exhausted
  routes score zero, and a higher-capacity model may run ahead of an older lower-capacity model;
- `claimDispatchWindow` never selects more than `MAX_CONCURRENT_ROUTE_LANES` distinct routes into one
  bundle; it prefers opening an eligible route lane before reusing one, while extra jobs can land on
  an already-open lane up to the per-route bundle cap;
- `enqueue-batch` and `poll-batch` HTTP handlers make zero B2 subrequests regardless of batch size —
  a Miniflare test asserts subrequest count stays constant (not O(batch size)) across a 1-job and a
  `ENQUEUE_BATCH_MAX`/`POLL_BATCH_MAX`-sized batch, catching a regression back to per-job B2 I/O in
  the ingress Worker before it can blow the Free-tier 50-subrequest-per-invocation ceiling in
  production;
- `enqueueBatch` rejects once `MAX_JOBS_PER_UTC_DAY` is reached for the day, and rejection is cheap
  enough (no B2 write, no route/ledger work) that a runaway caller hitting it repeatedly does not
  itself become a new CPU or request-budget problem;
- a plan includes a second same-route job only when its RPM and conservative TPM reservations fit
  both normal and late execution inside the full dispatch window;
- every returned `wait_ms` is a safe lower bound from Worker receipt. A late predecessor, a late
  Worker, and a 429 retry cannot start a later same-route call early; unrelated route lanes proceed;
- a job larger than ordinary TPM is held until full-token-budget recovery and is not marked
  unserviceable unless it exceeds the route's explicit burst/request capacity;
- calibrated estimates never drop below their configured floor or client estimate, automatically
  increase after underestimation, and expose their error to admission tests;
- concurrent/repeated `enqueueBatch` requests produce one job per idempotency key;
- concurrent cron claims stay within active-bundle and in-flight-call caps, and stale execution
  tokens cannot settle a later lease;
- a result written before a Worker crash is recovered without a second provider call;
- the lease-duration inequality rejects unsafe configuration; a healthy Worker completes before the
  lease, while a stalled one is reaped only after it;
- a crash after a provider-idempotent send reuses the same stable provider key on re-admission;
  a crash after `attemptStarted` on an unsupported route becomes visible `unknown_attempt` work and
  is not silently reissued under the initial policy; bounded explicit batch resolution is auditable;
- a 429 receives no retry without a fenced `authorizeRetry`; its route-lane barrier cannot delay
  another route, and it increases only its route's buffer;
- `completeBatch` records every actual attempt. Late starts and actual usage adjust the ledger
  without pulling previously admitted route reservations earlier;
- profiled aggregate payload/result and B2-subrequest caps reject an unsafe bundle before any
  provider request;
- no-work cron ticks have no B2 access, alarms do not attempt dispatch, and lease expiry requeues
  safely;
- startup rejects unsafe capacity configurations; and
- B2 orphan/result cleanup is bounded and idempotent; v1 and v2 `JobHandle` reconciliation can
  coexist in the same GitHub run; and
- the split-cap ledger overlay (Phase 2/3) is a configuration value, not hardcoded — v1's and v2's
  route ledgers can be independently set to a fraction of real `provider_limits.yml` limits and
  flipped back to 1x, and a test asserts combined admitted usage across both systems for a shared
  route never exceeds the real limit while both halved ledgers are active.

Before active submission, record a shadow-admission canary with no divergent unsafe plan. Then
record a seven-day active canary with no unbounded lists or R2 v2 access, and no duplicate job.
It must not exceed Worker/DO limits, and all counters remain below the configured 75% threshold —
tracked separately for the ingestion and dispatch-lifecycle SQLite-write sub-budgets (see "Bounded
initial configuration"), since a healthy dispatch-side canary can still be undermined by an
unbounded ingestion burst sharing the same 100,000/day ceiling. During any window Phase 2/3's
split-cap coexistence is active, the canary must also confirm combined v1+v2 usage per shared route
stays under the real `provider_limits.yml` rpm/rpd/tpm — not just under each system's own halved
view of it. The canary must establish payload/result/subrequest caps from CPU, memory, and
connection profiling, including the `MAX_BUNDLE_JOBS` = 4/8/12 profiling pass **against both total
bundle size and route diversity** from "Cron pull vs. a Cloudflare Queue push" — `MAX_BUNDLE_JOBS`
may still be raised by this profiling pass, but `MAX_CONCURRENT_ROUTE_LANES` may not, since it is
fixed by Cloudflare's platform-wide connection limit, not by what profiling finds safe. Only then
increase active-bundle or in-flight-call capacity, raise the same-route cap, lengthen the dispatch
window, or raise the daily bundle or ingestion cap through a new measured capacity review — informed
by the real aggregate route capacity in the Demand model, so
route capacity is never the limiting assumption, only Worker CPU and DO SQLite writes are.

## Lane registry and throughput reconciliation (2026-09-03)

Three related defects kept the producer lanes from filling their dispatch quota. They are recorded
together because the first is what made the other two invisible.

### 1. Purpose reservations named purposes no client ever sent

`INGRESS_PURPOSE_RESERVATIONS` was a hand-maintained wrangler var whose keys had drifted from the
`LLMRequestPolicy.purpose` strings the client actually sends:

| Reservation key | Purpose(s) actually sent |
| --- | --- |
| `chapter-agenda` | `chapter-agenda` ✓ |
| `chapter-locator` | `chapter-locator` ✓ |
| `topic-tags` | `topic-tags:tagger`, `topic-tags:prelabeler` ✗ |
| `moments` | `r6-moments`, `r6-judge` ✗ |

`_purposeForJob` returns the purpose verbatim and `ingressReservations[purpose]` is an exact lookup
— there is no prefix normalization — so the `topic-tags` and `moments` entries matched nothing.
Worse than being merely inert: `enqueueBatch`'s admission check (and `schemaRetry`'s) subtracts
**every other purpose's** `reserved_write_units` from the headroom a job may use, so those two unreachable keys
withheld **10,000 of the 30,000 daily ingress write units** from every real lane while remaining
unusable by the lanes they were named for. Nothing failed; the lanes just quietly had less capacity
than the config said.

Four further purposes (`tournament:tag`, `tournament:tag-judge`, `r5-benchmark:tag`,
`r5-benchmark:judge`) had no entry at all and drew on unreserved shared headroom, so research work
competed directly with the scheduled production lanes for capacity nobody had budgeted.

**Fix.** `config/site_config.yml` gains an `llm_lanes` block keyed by the exact purpose string,
carrying both the lane's models and its ingress budget. `scripts/compile_llm_lanes.py` compiles it
into `workers/llm-dispatch-v2/src/ingress_reservations.json`, drift-checked in
`llm-dispatch-v2-worker-deploy.yml` exactly as `dispatch_limits.json` already is. An unregistered
purpose is now **rejected** at ingress (`purpose_not_registered`) instead of falling through to
shared headroom, and raises `UnregisteredLaneError` on the client. **A new verb or task requires a
new lane entry; a sub-purpose does not inherit its prefix's budget.** That is deliberate — the
alternative (deriving a budget family from the prefix) would have re-created the original failure
in a form that looks correct.

**Scope of the gate, after review (2026-09-04).** Registering the purpose is only half the
contract: `_modelsForQueuedJob` indexes whatever `allowed_models` a policy carries, so a job
stamped with a registered purpose could still be claimed on a route that lane never declared —
spending a budget sized for one route set on another, and making the compiled map's `models` a
statement of intent rather than of what runs. Ingress now also rejects `model_not_in_lane`,
comparing both sides through `canonicalModelName` so an alias is not mistaken for a foreign route.
A lane that declares no `models` constrains nothing, because the `INGRESS_PURPOSE_RESERVATIONS`
env var exists so an operator can reshape budgets without a redeploy and should not have to
restate route lists. Both gates also run on the **supersession** path (same `idempotency_key`, new
`request_digest`): superseding consumes no admission budget, which is precisely why it must not be
the way around registration — a stale row whose lane has since been retired would otherwise be
resurrected into `queued` under a purpose no reservation covers. And on **`schemaRetry`**, for the
opposite reason: a retry *does* re-admit, consuming the day's job count and charging write units,
so a source whose lane has since dropped the route it names would spend that lane's budget on a
route the lane no longer declares. All three admission paths now apply both gates; applying one
half of the contract in a path that applies the other is what leaves a door open.

**There is deliberately no per-run lane override.** `lane_for()` takes no `site_config`, because
the Worker half cannot honor one: `compile_llm_lanes.py` builds `ingress_reservations.json` from
the committed `config/site_config.yml` alone, so a run resolving its models or budgets from some
other config would submit jobs the deployed Worker either rejects (`purpose_not_registered`) or
charges against budgets that config never described — an override that appears to work in the
producer and does not exist at ingress. A `--site-config` still governs site content, and still
*narrows* a lane where that is meaningful (`moments.judges.models` selects a subset of
`llm_lanes["r6-judge"]`); it never decides which purposes exist or what each may spend. This also
keeps the import-time lane resolution that several recipe hashes depend on honest: one file, one
answer, no run-to-run hash drift that would re-queue the catalog.

### 2. Model choice was split between config and code

`tagging.llm_models` and `moments.llm_models` were config while `AGENDA_PRODUCTION_MODEL`,
`PRODUCTION_LOCATOR_MODEL`, `tournament.MODELS`/`JUDGE_MODEL`/`CONTESTS`, and
`r5_benchmark.DEFAULT_TAGGER_MODELS` were Python constants. No single place showed what the catalog
dispatches to, and a route change meant a code change. All of them now resolve from the same
`llm_lanes` block. Values are unchanged, so **no recipe hash changes and no artifact is
invalidated**; `tests/test_llm_lanes.py` pins the recipe-affecting strings so a future edit fails
there rather than silently queueing weeks of catalog rework.

The tournament's contest grid is now derived from the configured contestants instead of a
hand-written list that had to be edited in lockstep with `MODELS`. The resulting pair set is
identical, so no in-flight `comparison_id` is orphaned.

### 3. Throughput knobs — maintainer-approved deviation

Per AGENTS.md's deviation gate, these are production knobs and the reasoning is recorded here.

**The DO row-write budget binds, not the subrequest ceiling.** Per dispatched job the coordinator
writes roughly 7 rows (lease `UPDATE jobs`; `DELETE job_models` for its index rows;
`attemptStarted`'s `INSERT attempts` + `UPDATE jobs`; `completeBatch`'s `UPDATE jobs` +
`UPDATE routes`; the eventual purge `DELETE`), plus ~4 per bundle. Against the shared 100,000/day
ceiling and `validateConfig`'s 75% admission-rejection threshold:

| Configuration | Jobs/day | DO writes | % of 100k | |
| --- | ---: | ---: | ---: | --- |
| current (30,000 ingress · 1,000 bundles · 4/bundle) | 4,000 | 62,000 | 62% | |
| raise bundles only (30,000 · 1,400 · 4) | 5,600 | 74,800 | 75% | at the threshold |
| **also raise bundle jobs (30,000 · 1,400 · 8)** | 11,200 | 114,000 | **114%** | **breach** |
| **adopted (24,000 · 1,400 · 4)** | **5,600** | **68,800** | **69%** | |

So `MAX_BUNDLE_JOBS` is *not* the knob to raise, even though the subrequest ceiling would allow it
(`PURGE_BATCH_LIMIT=12` + `MAX_BUNDLE_JOBS=8` costs 40 of the 50 available). Raising it is what
breaches the write budget — the same budget whose exhaustion caused the 2026-08-27 outage.

Adopted:

| Knob | Was | Now | Why |
| --- | ---: | ---: | --- |
| `MAX_BUNDLES_PER_UTC_DAY` | 1,000 | 1,400 | +40% dispatch ceiling; stays under the 1,440 daily cron ticks `validateConfig` requires |
| `MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` | 30,000 | 24,000 | funds the above within the 75% threshold |
| `MAX_JOBS_PER_UTC_DAY` | 12,000 | 8,000 | secondary cap, brought near the real drain rate |
| `MAX_BUNDLE_JOBS` | 4 | 4 | unchanged — see the table above |

**Why lowering ingress raises useful throughput.** Ingress was admitting up to 12,000 jobs/day
against a 4,000/day drain. The surplus never became LLM calls; it became a growing queue that spent
DO write budget which could instead have funded dispatch. Matching admission to drain trades
backlog depth for a 40% higher completion rate.

**Cost and risk.** Dispatch-lifecycle writes rise from ~32,000 to ~39,000/day; total projected usage
goes 62% → 69% of the daily ceiling. The per-job write figure is *derived from reading
`coordinator.js`'s statements, not measured in production* — the 2026-08-27 retrospective is
explicit that a knob sized against an assumed ceiling is the bug class to avoid, so the remaining
6 points of headroom under the threshold are deliberate and the next change here should be driven by
a measured `rows written` figure from Workers Logs rather than this estimate.

**2026-09-20 active-bundle concurrency experiment.** `MAX_ACTIVE_BUNDLES` increases from 2 to 3
while `MAX_BUNDLES_PER_UTC_DAY`, `MAX_JOBS_PER_UTC_DAY`, `MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY`,
`MAX_IN_FLIGHT_LLM_CALLS`, and bundle size remain unchanged. The change addresses observed queue
stalling when two slow bundles occupy both admission slots; it does not increase the daily write
budget or the number of bundles admitted by itself. Nominally, one additional full bundle costs
about 32 dispatch-lifecycle row writes at the four-job design baseline, or 39 at the current
five-job setting, before retry amplification. Roll back to 2 if provider failures, lease expiry,
or measured DO row writes increase materially.

**2026-09-21 in-flight and chapter-agenda tuning — maintainer-authorized.** Live deferred-sweep
telemetry recorded `in_flight_call_limit` 706 times while two of the three configured bundle slots
were active; the active-bundle limit appeared only three times. Raising
`MAX_IN_FLIGHT_LLM_CALLS` from 8 to 12 therefore removes the primary observed global gate without
raising `MAX_ACTIVE_BUNDLES`, bundle size, or the daily bundle and job ceilings. Per-provider and
per-route limits stay in force; a later sweep also showed NVIDIA's provider concurrency and route
capacity correctly regulating the work that the global gate no longer blocks.

The same telemetry showed chapter-agenda's 1,000-job daily budget (4,000 write units at four units
per job) deferring 2,589 candidates for `purpose_write_budget_exceeded`. Its daily budget and
matching per-run cap increase to 6,000 units and 1,500 jobs. The lane's 2,000-unit reservation and
the dispatcher's 24,000-unit global ingress budget do not change, so this reallocates no reserved
capacity and does not raise the global daily admission ceiling. There is no recipe, pipeline-version,
or artifact-backfill effect. Roll back to 8 in-flight calls and the prior 4,000-unit/1,000-job
chapter-agenda budget if provider failures, lease expiry, or measured DO row writes worsen.

**Not adopted.** Raising toward the ~66,620/day aggregate free-route provider capacity. That is a
provider-side number; the Free-tier DO write budget is two orders of magnitude tighter and is what
governs. Reaching it needs Workers Paid or a second DO to shard the write budget, which is
review/43 step 4's decision, not a knob change.

### 4. Producer-side quota and failure reporting

- **The tournament was hard-clamped to 2 samples/run** by `min(args.samples, 2)` in `main()`, i.e.
  ~32 jobs/day against a lane budget sized for far more. The per-run budget is now derived from
  the registry and `llm-tournament.yml` no longer passes `--samples`, yielding 46 samples/run
  (184 candidate + 552 comparison jobs).

  One sample spends from **two** lanes with independent budgets — `len(MODELS)` candidate jobs
  against `tournament:tag` and `len(CONTESTS) * 2` comparisons against `tournament:tag-judge` — so
  the budget is derived per lane and the smaller taken. Dividing either lane's budget by the
  combined job count would overrun the other (whose surplus the Worker then rejects) while
  needlessly starving the first. Their daily budgets are split ~1:3 to match that 4:12 job ratio,
  so both fill on the same sample count instead of one capping the run while the other idles.

  Relatedly, `parse_lanes` now rejects a lane whose `max_dispatches_per_run` exceeds what its
  `daily_write_units` funds. Four lanes shipped with that skew; a run cap above the daily budget is
  not a harmless ceiling, because the producer submits to it and the Worker rejects the surplus —
  wasted ingress traffic that reads as a lane failing to fill its quota.
- **`tournament.py` and `r5_benchmark.py` built a fresh `LiteLLMBackend` inside their innermost
  loops**, so every candidate generation and every pairwise comparison was its own Worker request —
  the ingress shape the 2026-08-18 retrospective flagged — and `LiteLLMBackend`'s per-instance
  daily-ingest throttle state was discarded on every call, so the client-side guard could never
  trip. Both now share a run-scoped `PerModelBatchingBackends` collector and submit one bounded
  `enqueue_batch` per model. This completes the Phase 4 call-site batching item for the two
  remaining lanes.
- **A failed submission exited 0.** It is not a deferral: nothing was queued, so no later run picks
  it up. All four entry points now report it and exit non-zero.
- **A 180-minute job timeout CANCELS the run** — grey in the UI, indistinguishable from a manual
  cancellation, with every later step skipped so nothing is persisted or reported. `tag.yml` hit
  exactly that on eight consecutive scheduled runs (2026-08-26 … 2026-09-02). The four lane steps
  now carry a step-level timeout below the job's, so the run goes red and the post-steps still run.

### 5. The lane was starving its own worker pool (measured 2026-09-04)

The eight consecutive timeouts were not caused by the dispatch path at all. Instrumenting the lane
(a heartbeat thread sampler plus checkpoint timing) found the mid-pass checkpoint was doing two
things wrong at once:

- `_checkpoint_if_due` re-anchored its interval timer **before** doing the work, so a checkpoint
  slower than the 180s interval came due the instant it returned — the lane checkpointed
  continuously.
- `_run_bounded` refilled its submission window **after** `on_progress`, so the worker pool sat
  empty for the whole checkpoint.

Measured cost: **261–589s per checkpoint**, dominated by the durable state push (225–555s), not the
local record persist (34–47s). Net effect: one item completed per ~250s cycle with eight workers
available — one `stage start`, one `stage done`, then 229 seconds of nothing but heartbeats.

The heartbeat had been actively misleading here: `PROGRESS` is registered around exactly one call
(`llm_tag_suggestions`), which returns immediately under `BatchingDispatchBackend`, so `active work:`
read "no tracked work active" for 172 of 180 ticks of a run that was in fact busy. The thread
sampler exists so a busy run is never again indistinguishable from a stalled one.

Verified across three runs of the same lane:

| | `main` (#71) | + re-anchor (#72) | + refill & adaptive interval (#73) |
| --- | ---: | ---: | ---: |
| stage completions/min | 2.6 | 23.6 | **50.6** |
| worker parallelism | ~1 item/250s | 2.9x | **5.7x** |
| distinct sources | 3 | 11 | 11 |
| checkpoints in run | 41 | 2 | 1 |
| checkpoint overhead | ~continuous | — | **15%** |

The interval now scales with the last checkpoint's own duration (`next_interval=1043s` after a 261s
checkpoint) to hold overhead under ~25% of wall clock, and 9 stage completions landed *during* that
checkpoint where the pool previously idled. **Open follow-up ([#1458](https://github.com/BashfulBits/city-meeting-podcasts/issues/1458)):**
the push itself costs 225s, and 555s on the second checkpoint. Root-caused after this section was
first written: the checkpoint calls `push_records_merged`, which loops **serially** over all 42
owned sources making three network round-trips each (`list_objects` + `get_file` + `put_file`) while
the eight-worker pool sits idle, and re-uploads every source's whole `episodes.json` unconditionally
rather than skipping unchanged ones. `push_state`/`pull_state` were both given a bounded upload pool
for exactly this latency-bound cost; `push_records_merged` never was. The duty-cycle bound contains
the impact by checkpointing less often, which widens the loss window rather than reducing the cost.

## Row-write brake follow-up (2026-09-27/28)

Two consecutive production days exhausted the Free-plan 100,000 billed DO-row limit. A live
read-only probe of `/v2/stats` and `/v2/ingress-status` returned Cloudflare's
`Exceeded allowed rows written in Durable Objects free tier` error. The code review found a
concrete gap in the progressive brake: `enqueueBatch` checked the 90,000-row threshold only once
at request entry, then accepted up to `ENQUEUE_BATCH_MAX=1000` jobs in the same transaction. A
large batch starting just below the stop could commit past it before the next claim tick observed
the new total. Superseding a stale job also rewrote the job and model indexes without consuming
ingress units, so those writes were absent from the per-purpose and global ingress quotas (though
they did honor the threshold as sampled at batch entry).

The implementation now reserves conservative billed-row headroom per new job and supersede,
plus shared batch bookkeeping, inside the transaction. Once the reservation reaches the enqueue
stop, remaining items are rejected for that request. Exact idempotent replays stay write-free.
Producer preflight errors now close only the affected lane for new submissions, preventing a
status outage from being interpreted as unlimited capacity. The build still reconciles completed
results; the weekly tournament and manual R5 benchmark preflight their registered lanes before
preparing new samples. This does not claim protection from writes made through Cloudflare Data
Studio or other account-level tooling, which the coordinator cannot observe.

## Rollover log follow-up (2026-09-28)

The supplied Workers traces show the same outage from 2026-09-27 23:49:54Z through 2026-09-28
00:59:54Z: 97 requests failed before an RPC method ran, all with the free-tier row-limit error
during Durable Object schema readiness. The first successful RPC was at 01:01:07Z on the same
Worker version. This confirms a platform quota lockout that self-cleared after about 71 minutes;
it does not identify which RPCs consumed the billed rows because the export contains method names
but no `rowsWritten` values or budget snapshots.

The fixed 97,000 claim stop left only 3,000 rows for already-admitted work, and the account-wide
limit can also include writers the scheduler cannot count. The follow-up therefore preserves a
10,000-row account reserve and, before each claim, projects the worst-case write cost of every
active leased job and bundle plus the next bundle. It closes claim admission when the projection
reaches the 90,000 safe stop. The same safe stop clamps optional writes, including out-of-band
route-probe reservations; completions, retry fencing, and safety pauses remain allowed. A
`do_row_write_budget` structured log records each RPC's billed-row delta and the running counter,
so future traces can compare the local tally with account-level usage. When an operation is
actually deferred, a separate `do_row_budget_stop` event names the gate and records remaining
headroom and its projection. It is rate-limited to one event per gate every five minutes per DO
instance to keep repeated cron ticks from flooding logs. The 10,000-row reserve is a conservative
initial setting, not an incident-derived estimate; tune it after comparing these logs with
account-level usage.

The historical telemetry API was unavailable during the initial investigation (HTTP 403), so the
account-wide contribution of other Durable Objects remains unverified. The reserve protects
against that unknown until per-RPC and gate-hit logs can be compared with Cloudflare's account
usage.

## Consequences and rejected alternatives

- **B2 queue-manifest claim:** rejected. Object invalidation is not the atomic scheduler claim and
  can race a newer manifest update. A DO RPC is one low-cost, serialized claim instead.
- **Cloudflare Queue handoff:** rejected — reopened and re-evaluated on 2026-08-17 (see "Cron pull
  vs. a Cloudflare Queue push" above), not just carried over from the original draft. Real route
  capacity (~66,620+/day) is not the bottleneck, and a Queue doesn't relieve the costs that are
  (Worker CPU-per-invocation, DO SQLite row-writes) — it only adds a product, at-least-once
  delivery handling, an outbox problem, and a DLQ. Documented growth trigger if Free-tier headroom
  is exhausted: Workers Paid, not a Queue.
- **Pre-reserving every retry:** rejected. It wastes token and request headroom on successful jobs.
  A rare fenced `authorizeRetry` RPC accounts for actual 429 retries without blocking other routes.
- **Direct DO-to-AI Gateway calls:** technically possible, but rejected. The DO would await LLM
  latency, accrue wall-clock duration, and entangle provider retries with coordination.
- **Direct DO-to-Worker service binding:** rejected as the primary handoff. It is synchronous unless
  retained with `waitUntil`, which recreates the DO-duration problem.
- **R2 control or payload storage:** rejected for v2. DO SQLite supplies serialized control state
  and B2 supplies payload storage without competing for the shared R2 Class-A allowance.

## References

- [`review/41`](41-multi-provider-llm-dispatch.md) — provider-route and ledger invariants to
  preserve.
- [`review/43`](43-llm-dispatch-cpu-reduction-plan.md) — production R2/CPU measurements and v1
  transition context; this design supersedes its future DO/Queue evaluation only for v2.
- `config/provider_limits.yml` — source of the Demand model's aggregate route-capacity figure
  (66,620/day across free routes with an explicit `rpd`); reconfirm this sum if the route catalog
  changes materially, since it's load-bearing for the Queue-rejection decision.
- `reset-agenda-chapter-state.yml` ([f54e4d9](https://github.com/BashfulBits/city-meeting-podcasts/commit/f54e4d9))
  — the backfill inferred to be driving today's ingest volume (Demand model); explicitly not reused
  as a v1→v2 migration mechanism (Phase 3) since it doesn't cover every v1 dispatch client.
- [Durable Object pricing](https://developers.cloudflare.com/durable-objects/platform/pricing/)
- [Durable Object alarms](https://developers.cloudflare.com/durable-objects/api/alarms/)
- [Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)
- [Access Durable Objects Storage](https://developers.cloudflare.com/durable-objects/best-practices/access-durable-objects-storage/)
  — dashboard Data Studio and `wrangler dev`'s Local Explorer SQL Studio, both of which support
  browsing and writing SQLite-backed DO storage directly (used for the priority-field recovery edit
  path above instead of a bespoke endpoint).
- [Workers platform limits](https://developers.cloudflare.com/workers/platform/limits/) — verified
  2026-08-17: 6 simultaneous connections waiting for response headers per invocation (Free and Paid,
  queued not rejected past 6), 50/10,000 total subrequests per invocation (Free/Paid). Source for
  `MAX_CONCURRENT_ROUTE_LANES` and the enqueue/poll-batch B2-staging correction, both above.
- [Durable Objects platform limits](https://developers.cloudflare.com/durable-objects/platform/limits/)
  — DOs have their own outgoing 6-simultaneous-connection limit; whether a Worker→DO binding call
  counts against the *Worker's* 6-connection budget is not explicitly documented, so this design
  treats it conservatively (counts it) pending empirical profiling.
- [AI Gateway providers: Google AI Studio](https://developers.cloudflare.com/ai-gateway/providers/google-ai-studio/)
  and `workers/llm-dispatch-proxy/src/index.js` — confirms BYOK against Google AI Studio's free tier
  works through AI Gateway's request-header method (`Authorization: Bearer <key>`), and that v1
  already does this in production today for the `gemini_*` free routes.


### October 23, 2026 — partially filled heads and evicted scan frontiers

The per-model allowance is corrected from four to five to match the current five-job bundle
cap (the initial table's intended one-bundle equality). A healthy model can fill all five slots.
Its non-ceiling first query reads five rows; ceiling-bound heads still read up to 32. The existing
bounded extension now also serves partially filled model heads, up to the per-model and bundle
allowance. Per-model keyset frontiers checkpoint inside claim diagnostics on
existing accounting writes and restore after eviction; coalesced empty claims still avoid writes.
Diagnostic `at` records the claim time. The 32-row lookahead, ingress ceilings, provider quotas,
concurrency limits, pipeline versions, and backfill policy remain unchanged. See the
[production investigation](evidence/2026-10-23-llm-free-tier-throughput.md) for Actions admission,
provider exhaustion, read/write measurements, and the separate lane-ceiling policy choice.
