# review/57 — LLM dispatch row-efficiency follow-up

> **Historical record (2026-10-29), kept as written.** It predates the packed state that shipped in
> #2558. For current behaviour read [review/57](../../review/57-llm-dispatch-row-efficiency.md).
> Paths below are relative to the tree that `regenerate.py` rebuilds; see [README.md](README.md).

**Maturity: L2 design and local research · 2026-10-29. Full rollout is not development-ready.**

This is a maintainer-directed R10 operational follow-up to the shipped v2 coordinator in
[review/44](../../review/44-bounded-bundled-llm-dispatch.md) and the read-budget protections in
[review/47](../../review/47-do-row-read-budget.md). It does not change the Phase R sequence, provider limits,
or production configuration. Pending worker changes add basic recovery statistics and an
inactive compact-queue path; packed state and production cutover remain unfinished. Existing
issues and shipped designs remain
authoritative until a separately reviewed implementation and rollout.

## Goal and measured evidence

Discover up to six distinct eligible job/route pairs per cron while preserving existing admission,
priority, quota, failure, idempotency and recovery semantics. The maintainer prioritizes average
and total reads and writes, including claim, retry authorization, completion and maintenance, over
hard per-cron limits. The earlier 2,000-read and 30–40-write figures are comparison targets, not
hard ceilings. Small additional empty-queue telemetry writes are acceptable. Measure distributions,
scale and total daily usage; prevent pathological unbounded growth that threatens the daily quota.
Concurrent
producer traffic and unrelated DOs share the account's daily row quota and are additional to these
per-cron figures. Fewer than six jobs is valid when six compatible job/route pairs do not exist.

The local-only [replay harness](LAB_NOTES.md)
captures scheduling tables from a production-shaped queue, never provider payloads. Its earlier
12-tick all-success run measured 26 writes per six-job tick with the candidate layout. A later,
24-tick real-coordinator differential adds 429 RPM, TPM and RPD, upstream/gateway 429, 503,
400, 413, response timeout, unavailable route, payment-required, deferred-before-start and
interrupted bundles. It includes in-lease retry authorization. Two interrupted leases were reaped
after their deadline during the measured interval. Both variants selected 144 jobs on six routes
per tick and matched job, route and provider state after every tick, with lease tokens normalized
to owning jobs for comparison. The replay is local, uses simulated provider results and excludes
actual B2, enqueue, concurrent RPCs and scheduled cleanup.

| Local 24-tick replay | Mean / max reads | Mean / max writes | Ticks over 40 writes |
|---|---:|---:|---:|
| Existing coordinator | 568.4 / 704 | 118.8 / 186 | 24 |
| Compact queue, packed ledgers and lease registry | 601.1 / 890 | 39.3 / 67 | 11 |
| Above plus packed failure counters | 598.4 / 885 | 33.0 / 58 | 2 |
| Above plus recovery-only ticks | 580.6 / 922 | 30.4 / 34 | 0 |

Packed route, provider, calibration and usage values matched independent materialization, and the
final lease registry matched actual leased rows in this run. Packing failure counters in the same
transaction independently reproduced 84 failure events, but the capture omitted the production
`route_failures` table, so the local table began empty. Its readers, retention and migration still
need design. These comparisons do **not** prove
correctness for every failure, rollback, interleaving, object eviction or operator path. The test
includes auxiliary full-table audit scans, explicitly **outside** the recorded cron costs.

The recovery-only variant skips new claims on a tick with expired leases; it admitted 132 jobs
across 22 ticks and zero on two recovery ticks, rather than 144 jobs across all 24. It deliberately
changes selection and timing, so only its final packed-state checks, not tick-by-tick scheduling
parity with the original, apply. It demonstrates a possible 34-write peak in this sample, **not**
a proof that six slots and the 40-write goal can always coexist. The maintainer initially selected continued development of scheduled recovery-only checks, retaining
recovery until telemetry provides sufficient confidence. The later selection of immediate recovery
supersedes the scheduled-only policy for this implementation. Neither experiment changes the
production recovery cadence.

### Configurable recovery checks (local prototype)

The prototype persists a configurable interval and recovery counters in scheduler state. The first
check is immediately due; subsequent checks follow the persisted interval, skipping missed periods
without pretending they ran. A check that actually finds expired leases runs recovery only; an empty
check can still admit jobs. If an earlier guard prevents the expiry query, the check remains due.
Between checks expired leases remain registered and consume capacity until recovery runs. The
interval is a local experiment parameter, not a production setting or chosen default.

Counters record checks, checks with and without work, expired leases observed, jobs requeued, the
last check and last useful check, and the next deadline. The local status response also derives the
current expired backlog and oldest expiry age. These are evidence for a future decision, not an
automatic switch: a zero backlog or a run of empty checks does not prove that future recovery is
unnecessary. The recovery update shares the claim transaction's scheduler accounting write when
there is one; an otherwise empty check still needs a durable write.

Forty simulated mixed-result ticks, including repeated interrupted bundles, gave:

| Check interval | Jobs claimed | Checks / useful | Requeued | Pending expired at end | Mean / max reads | Mean / max writes |
|---|---:|---:|---:|---:|---:|---:|
| 1 minute | 222 | 40 / 3 | 18 | 0 | 762.7 / 1,464 | 30.4 / 34 |
| 5 minutes | 222 | 8 / 3 | 18 | 0 | 746.4 / 1,540 | 30.4 / 36 |
| 15 minutes | 207 | 3 / 2 | 12 | 6 | 951.7 / 1,910 | 27.8 / 36 |

Claims include interrupted and subsequently retried jobs; they are not unique jobs or completions.
At 15 minutes the oldest pending expiry was 441 seconds old at the end of the run, before the next
check. A 12-tick all-success run at five minutes recorded three empty checks and six claims per tick.
A local object abort and restart preserved the persisted schedule and counters and reproduced the
40-tick selections and audited state; a forced transaction rollback excluded the failed check from
the counters and reproduced a 12-tick control. These are single-threaded simulated checks, not
proof of production concurrency, crash safety in all paths, or a hard cron-wide row bound. The
15-minute sample approached 2,000 reads and a restart adds reads; ingress and maintenance are not
included. A configurable production cadence, bounded recovery, migration and retention remain work.

### Replay comparison evidence

The [dated replay evidence](EVIDENCE.md) compares
recovery cadences, in-flight timings and controls with existing versus compact lookup. Those
experiments support the maintainer's selection below; they do not prove production readiness.

### Maintainer selection: immediate recovery with compact lookup and packed state

On 2026-10-29 the maintainer selected the compact-lookup and packed-state candidate with immediate
recovery, accepting the extra measured reads in exchange for lower writes. The later clarification makes
average and total reads more important than a strict 2,000-row per-cron limit. Recovery remains enabled and needs useful/empty check,
requeue and backlog telemetry; this choice supersedes using recovery-only ticks as the selected
policy. Existing pacing, paid-route permission, priority, failure classification and idempotency
remain requirements. The 15-bundle and 90-call values were local test settings, not approval to
change production tuning. The local immediate-recovery control used up to 50 writes in a sampled
cron and therefore does not prove the preferred 30–40 range or a strict under-50 ceiling.

The immediate-recovery prototype now persists recovery check statistics in the same scheduler
transaction as the existing accounting write. In three 80-tick delayed crash runs it matched
all selections of the immediate-recovery control and recorded 21 useful checks and 87 requeues;
mean / maximum costs were 1,189.6 / 1,745 reads and 19.6 / 50 writes. A separate 80-tick audit
matched job, normalized route and provider state. A 24-tick mixed-result local object restart and
a 12-tick transaction rollback matched their controls and preserved the statistics. These are
bounded samples, not a guarantee of all crash or concurrent interleavings. A 24-tick mixed-error
matrix also matched selections, retry authorization and audited state, with 84 packed failure
events independently verified; the snapshot does not contain preexisting failure rows.

The production coordinator now has a first implementation of immediate-sweep counters, exposed
through lightweight stats and committed with the recovery transaction. Each sweep, including an
empty one, persists the claim outcome on the same scheduler-row write; exits before a sweep can
still coalesce. This does not complete the packed state,
configurable recovery cadence, or production migration described below.

Exact durable check counters also have an idle cost. In a 24-tick empty-queue fixture, telemetry
added 21 writes compared with the control, because the existing empty-claim accounting coalesces
writes. Both measurements included an identical 38-write first tick. The maintainer accepts a few
additional idle-queue writes; budget these counts in the daily forecast and do not claim unobserved
checks were recorded. The blocked-call sample did not incur extra writes because its accounting row
was already changing each tick. See the replay README for details and reproduction.

#### Latest-catalog local parity and telemetry retention

After the maintainer prioritized average and total reads over a strict per-cron 2,000-row cap,
the local replay was repeated against `main` at `f965fb7a` (whose dispatch catalog is newer than
the research checkout). Three 80-tick delayed-crash seeds with local 90-call and 15-bundle settings
claimed 1,015 jobs; the candidate averaged 1,168.6 reads and 19.6 writes per originating cron,
with maxima of 1,724 and 50. A 24-tick mixed-failure comparison matched selections, retry
authorization and audited jobs/routes/providers. These are local simulated calls and exclude
producer traffic, actual gateway/B2 calls and scheduled cleanup.

The local packed adapter now serves rate-failure statistics from packed cells and prunes packed
usage/failure cells with the existing retention ordering and cutoff. A 12-day simulated
mixed-failure comparison seeded four synthetic preexisting failure cells, matched all 72 job/route
selections and audited states, and matched exposed failure stats and materialized packed usage and
failures. The existing control pruned 16 failure cells during the run. The real preexisting failure
table remains uncaptured, and this does not cover every production stats, maintenance, operator,
concurrent RPC or migration path. The adapter is still local research code, not the production
coordinator implementation.
A local CodeRabbit review also found that the prototype could silently fall through to the old
`job_models` table. Enabling a fail-closed check exposed the unroutable-sentinel rescue query;
the prototype now implements that query against compact groups and the 12-day and paused-enqueue
replays match again. A separate fixture converted a valid queued job to the sentinel, then verified
both the legacy and packed coordinators reindexed it on their next claim and matched six subsequent
ticks. Earlier samples cannot establish correctness of sentinel rescues they did not exercise.
The replay endpoint also rejects non-loopback URL hosts as a defense
against accidental publication, but the client controls the Host header; it is not authentication.
Bind this unauthenticated local-only tool only to loopback and never deploy it.

#### Packed-row size and partitioning

Cloudflare documents a [2 MB maximum SQLite string, blob, or table row](https://developers.cloudflare.com/durable-objects/platform/limits/).
Packing telemetry, route and provider JSON into the same scheduler row must respect the combined row
limit, not merely the limit for each JSON column. The captured pre-prime data encoded to about
404 KB across those three columns, excluding the scheduler's other columns, active leases, failure
counters and SQLite encoding. Six synthetic copies of the captured entries produced about 2.51 MB
in those columns alone; this is a scale stress, not a forecast. It rules out assuming the current
single-row layout can grow without bound.

A local size model partitions telemetry into 16 stable-hash buckets, using full estimate keys and
route IDs for usage. With the same six-copy stress, the largest telemetry JSON bucket was about
189 KB; at ten copies it was about 288 KB. Earlier prefix-only estimate-hash figures are superseded.
Route and provider data were separate, and failure/lease growth and skew beyond the synthetic
fixture remain untested. Partitioning needs explicit maximum size, retention, per-key oversize
behavior and transactional atomicity; a fixed bucket count is not by itself a hard growth bound.
An inactive overflow-page planner now splits a shard by UTF-8 JSON byte size and rejects an
individual entry that cannot fit. Its unit tests cover multi-page reconstruction, multibyte text,
invalid values and oversize entries. This does not yet store pages, bound SQLite record overhead,
or define a safe completion-path fallback for an oversize entry; those remain rollout blockers.
As a write-cost indicator, the 115 non-crashed six-route bundles in three latest-catalog delayed
replays touched an average of 5.47 distinct route-hash buckets out of 16 (maximum six). That is
a model of potential rows touched, not measured billed writes or an implemented scheduler. A
production-ready layout must demonstrate the actual write/read and recovery costs and preserve
quota accounting; it must not rely on an oversized singleton scheduler row.

The local workerd replay now has an experimental sharded telemetry layout. Across three 80-tick
latest-catalog delayed-crash seeds, both 8 and 16 shards matched all 240 single-row selections and
independent packed-state checks. The 8-shard run averaged / peaked at 1,185.4 / 1,744 reads and
23.1 / 56 writes per originating cron; 16 shards used 1,201.3 / 1,762 and 23.8 / 58. The
single-row control averaged 1,168.6 reads and 19.6 writes. A 12-day mixed-failure retention
comparison with 16 shards matched selections and materialized state. A 24-tick mixed run recorded
scheduler write-counter deltas equal to independently measured writes, and an 8-shard 24-tick
restart matched selections, audited state and packed telemetry/failure fingerprints.

A packed-only failure update exposed that the original adapter could skip a flush if the
transaction did not otherwise write; it now stages the scheduler update and the local fixture
verified a durable one-write event. A standalone sharded calibration update also persisted and
charged both its shard and accounting row (two writes). This fixes the local experiment only. A local 2.5 MB SQL insert
was accepted despite Cloudflare's documented limit, so local workerd is not evidence that an
oversized production row is permitted. Fixed sharding does not prevent hot-shard overflow, and
route/provider/failure/lease data, CPU, all RPCs, concurrent mutations and deployment accounting
remain open. The pending coordinator changes add recovery counters and an inactive compact queue
path, an inactive packed-provider ledger, and an inactive packed-failure path. Route, usage,
calibration and lease packing remain laboratory-only. Packed failure activation is not exposed;
its write-budget, overflow, data migration and end-to-end verification are not yet complete.
The coordinator now accepts `RECOVERY_INTERVAL_MINUTES` from 0 to 1440; zero or an unset value
retains immediate recovery. A positive value delays expired-lease and orphan-bundle cleanup until
that interval has passed since the last committed check, while ordinary job searches continue.
Expired leases and bundles remain reserved until the check; recovery statistics persist across
restarts. This configuration has not yet been validated with the full packed-state implementation.
Across three 80-tick delayed-call size samples, the largest combined scheduler-column payload was
about 204 KB; maximum telemetry shards were about 85 KB (8 shards) and 45 KB (16 shards). These
are current-capture observations, not upper bounds, and exclude SQLite
row encoding. A local CodeRabbit follow-up found a potential duplicate recovery count across
transactions; the local adapter now records each observed sweep once, and a forced two-transaction
fixture confirmed one check and one scheduler write.

#### Local incremental migration experiment

A synthetic workerd lab tests an online queue backfill. It keeps the legacy index authoritative
while each modeled mutation updates both indexes, scans jobs by indexed primary key in fixed pages
(including nonqueued jobs, so filtering cannot turn `LIMIT` into an unbounded scan), and persists
a checkpoint in the same transaction as each page. It exercises priority change, cancellation,
requeue, inserts before and after the checkpoint, rollback after both index writes, and rollback
after a page updates its checkpoint. The final compact membership matched the legacy index. These are serialized synthetic mutations, not a
production coordinator migration, and the independent full-index comparisons are outside meters.

| Seeded jobs | Page size | Pages | Max reads / writes per page | Total page reads / writes |
|---|---:|---:|---:|---:|
| 4,000 | 8 | 501 | 10 / 15 | 5,003 / 4,507 |
| 4,000 | 32 | 126 | 34 / 39 | 4,253 / 4,132 |
| 4,000 | 64 | 63 | 66 / 71 | 4,127 / 4,069 |
| 40,000 | 32 | 1,251 | 34 / 39 | 42,503 / 41,257 |
| 40,000, roughly 10% queued | 32 | 1,251 | 34 / 29 | 42,503 / 5,275 |

The five modeled intervening mutations added 27 writes in the 32-job fixture; fixture seeding,
schema setup, failed-attempt costs and full-state validation are excluded. Even a bounded page
cannot be run repeatedly
without accounting for the total migration cost and real ingress/dispatch reserves: the 40,000-job
fixture consumed more than 41,000 migration writes. The model does not cover malformed legacy
rows, trigger behavior, every coordinator caller, live concurrency, old/new read cutover,
rollback after cutover, stale group cleanup, schema/index build charges, or ledger migration.
It is evidence for further design, not a deployable migration or a total cost forecast.

#### Considering a one-shot migration

The maintainer reported around 25,000 account writes so far in the current UTC day and fewer than
4,000 queued jobs. On the earlier private capture, after two priming ticks, building 4,015 compact
queue rows and 20 model-group rows cost 4,035 local writes. The prototype's replacement partial
indexes cost another 4,029 writes; its five packed-state scheduler updates cost five more, for
8,069 measured setup writes in that isolated run. This is not a complete production migration:
the capture omitted terminal history and `route_failures`, had no active leases after priming,
and the figure omits recovery telemetry initialization, actual live state, producer/cron traffic,
cutover, rollback, and runtime costs. The user's 25,000 figure is a point-in-time observation,
not a forecast for the rest of the UTC day. The existing daily reserve and already-started
completion work still need headroom.

A one-shot rebuild simplifies migration coordination, but does not by itself change the relative
priority/creation/ID ordering of queued jobs. The 1,000-row shared-prefix test was run after the
compact index was built and still found no candidates for five of eleven modeled names. Grouped
per-model seeks avoid that particular global-prefix clustering, but the prototype's number of
groups can grow with the number of model sets and can increase total reads materially. Discovery
scale and the cutover budget are separate choices.

#### Planned paused migration window

The maintainer selected the existing dispatch-pause facility to simplify migration. Use its
**global** scope to stop new claims across providers while the migration runs; pausing only one
provider or route leaves other routes eligible. This is a deployment plan, not an instruction to
pause production now. The implementation and rollout remain gated on the read-budget, data
compatibility, and rollback work in this document.

The Worker deploy workflow runs on a push to `main` that changes its source. Complete and verify
the pause and drain **before merging** the implementation PR; merging may start deployment
immediately. Keep the pause active through migration and verification.

1. Inspect existing pauses, account-wide read/write usage and the planned migration's measured
   costs. Preserve unrelated operator pauses and record the migration pause's identity and deadline.
   Request a global pause with sufficient duration and verify it is active. Existing pause APIs
   expire automatically after at most 3,600 seconds, so monitor and refresh it before expiry;
   do not assume a renewal can run during a synchronous migration transaction.
2. Once the global pause is confirmed, wait at least 15 minutes plus an operational margin. The
   maintainer confirmed this bounds the existing cron executors, consistent with Cloudflare's
   [15-minute scheduled Worker wall-time limit](https://developers.cloudflare.com/workers/platform/limits/).
   Verify that no other executor can issue calls outside those cron invocations. Check global
   pause-status `in_flight` while allowing existing bundles and retries to finish. This is only
   a first drain signal: it counts unexpired leased jobs with a
   route and ignores expired leases. Global pause also skips the normal expired-lease reaper.
   An expired lease can still settle while its bundle and tokens remain valid; the local regression
   test verifies this. Inspect outstanding leased rows and active bundles separately. Any expired
   or otherwise unresolved entry can remain after the executor is gone and must either be carried
   into the new representation with its execution/lease tokens and reservation state intact, or
   be resolved by a separately designed, fenced recovery step. Do not infer that a zero status
   means all database state is quiescent.
3. Global dispatch pause does not stop `enqueueBatch`, cancellation, polling, cleanup, or late
   completion RPCs. The migration must serialize the source-state check and conversion with all
   relevant DO mutations, or explicitly gate those mutations with a tested migration protocol.
   One synchronous transaction is a candidate only if measured limits and time permit it; a
   multi-transaction pass requires safe dual-write/checkpoint rules. Recheck the actual pause
   deadline and source authority inside the cutover transaction, and ensure expiry or process
   failure cannot expose a partially migrated representation to a subsequent claim.
4. Measure and reserve one-shot migration reads/writes, queued/history index build, existing
   failures, telemetry and outstanding leases. Run migration outside a cron if it exceeds the
   normal cron accounting window when practical. Preserve the old authoritative representation and a tested
   rollback path until the new one is verified. Check queue membership, ledger/counter parity,
   lease/bundle fencing and accounting before reopening dispatch; validate with bounded checks,
   not a recurring full-table audit.
5. On successful verification, resume only the global pause owned by this operation and monitor
   initial claims, recovery and account-wide daily usage. If migration or verification fails,
   retain or restore a safe paused/old-authority state and follow the tested rollback procedure.
   Because the existing pause is time-limited, the L3 design must define a fail-closed strategy
   for an expired pause or failed renewal; merely intending to keep it paused is insufficient.

The design must explicitly test enqueues and late completions during each migration phase, pause
expiry, renewal failure, crash before and after cutover, old/new coordinator behavior and recovery
after resume. A pause reduces the expected amount of live work but does not replace those tests.

A local one-shot fixture now tests the shape of this plan against `main` at `f965fb7a`. It creates
six simulated outstanding leases, pauses globally, confirms claims are blocked, forces a migration
rollback and compares schema and audited job/route/provider state, then retries the migration in a
single SQLite transaction. It packed six leases and two synthetic existing failure cells, reported
8,058 setup writes, and matched the unmodified paused control for all 24 subsequent mixed-result
selection and audit checks. A separate fixture settled the six jobs through the local replay's
packed-state adapter while still paused and likewise matched the control for 24 subsequent ticks.
These setup totals omit pause, failed attempts, validation and concurrent traffic. The local adapter
loads packed state explicitly around settlement; it does not establish that production RPC entry
points, asynchronous interleavings or the rollback deployment path are implemented correctly.
A further local variant admitted one synthetic enqueue while paused after migration and then
matched the control for the subsequent 24 ticks. The enqueue itself read 2,793 rows on the
existing coordinator and 2,802 on the packed adapter, mostly the existing per-purpose queued
count; it wrote 10 and 11 rows respectively. This is outside the claim meter but relevant to the
account-wide daily budget. A separate local paused fixture enqueued and cancelled the same job,
then matched the control's six subsequent mixed-result ticks and audited state. The migration
fixture bypasses the production row-budget accountant, so its successful local transaction is not
a deployable migration implementation.

A subsequent paused laboratory rollback rebuilt legacy indexes and ledgers for 3,993 queued jobs
in 27,879 measured writes. Twelve mixed ticks matched the legacy control's selections, retry
decisions and job, route and provider hashes; independent fingerprints of estimates, usage and
failure counters matched across the rebuild. This excludes read costs, failed attempts, concurrent
traffic and production budget accounting. The laboratory switch is not a deployable rollback or
version gate; see the replay README for the fixture and limits.

The compact-index builder now preflights recorded model sets against every legacy index row,
rejecting malformed or divergent state before changing the schema. In the paused captured-data
fixture, preflight read 15,384 rows for 4,009 queued jobs and nine model sets; the subsequent
compact build wrote 4,009 queue rows and 20 group rows. The preflight and build run together in
the local fixture's synchronous transaction. These numbers exclude other migration work and
failed attempts. The planner is now used by the internal cutover building block below.

The coordinator now contains internal, synchronous cutover and rollback building blocks for the
compact queue and packed providers. They require a global pause older than 15 minutes, at least
one minute of remaining pause, an untouched transaction, bounded source rows, and reserved writes
for existing leases and separately specified other work. The cutover also checks the approximate
combined scheduler payload and fails before switching authority if it exceeds its safety margin.
They are not exposed as a production operation and do not migrate or roll back route ledgers,
usage, failure counters or the lease registry.

With the captured data, a paused workerd fixture measured 15,500 reads and 4,035 writes for this
two-component cutover. Workerd charged
five schema writes in addition to the queue rows and scheduler accounting; the preflight reserves
16 writes for DDL, rollover and accounting. Rolling the same two components back after the enqueue
read 19,496 rows and wrote 22,798 rows. The coordinator's accounting matched both measured write
counts. A failed cutover and failed rollback preserved their previous schema, authority and audited
state; after successful rollback, 12 mixed ticks matched the legacy control. These measurements
exclude failed attempts, concurrent ingress, full-state migration and account-wide usage. Compact
tables are retained inactive after rollback and require budgeted cleanup before another cutover.
The rollback reserve accounts for every legacy-table index and rejects unexpected source-table
triggers or schema fields. The pause deadline is rechecked before and after the rebuild.

A second two-component replay ran 12 mixed-result ticks under compact authority, paused for a
further 16 minutes, then rolled back and ran 12 more ticks. All selections, retry outcomes and
audited job/route/provider hashes matched a control with the same pause. The rollback rebuilt
3,976 queued jobs, measured 19,471 reads and 22,644 writes, and its persisted accounting matched
the workerd meter. Failed-transaction schema and authority checks also matched. Route, usage,
failure and lease storage were still legacy in this replay; it is not the full optimized rollback.
The one-shot local fixture also supports eight telemetry shards: it reported 8,065 setup writes,
preserved six leases and two synthetic failure cells, matched pre/post global and provider pause
status for live and expired leases, and matched the old control through a paused enqueue and
completion followed by 24 mixed-result ticks. The fixture's RPC wrapper explicitly loads packed
state, and rollback, failed attempts, concurrent events and migration accounting still require
production implementation; this does not authorize deployment of the local adapter.

#### Shared ordered-prefix investigation

A local microbenchmark adds a covering `(priority, created_at, job_id, model_set)` index and
reads one bounded global queue prefix, then filters membership in memory for all models. This
could avoid enumerating arbitrarily many model-set groups, but it must still fetch job rows and
apply the real gates. On the captured queue, a 128-row prefix read 128 rows but matched the
existing top 32 candidates for only 2 of 11 modeled names; 256 and 512 matched 5, and 1,000
matched 6. At 1,000, five names had zero jobs in the prefix despite each having 32 in the
original per-model index. Some names may not have currently eligible routes. This is candidate
coverage, not a full claim or six-route fill test. A rotating frontier can provide eventual
progress but changes oldest-first behavior and still needs bounded job fetch and policy proof.

Building that extra index on the 4,016-row local compact queue wrote 4,016 rows. In a two-table
workerd microbenchmark, insertion cost one row without the secondary index and two with it;
deletion reported one in both. A measured six-job claim likewise reported no additional delete
writes. Those are local cursor observations, not a full account-cost forecast; the index also
needs migration, requeue, promotion and cleanup analysis. The prefix-only method is not selected
for production: the observed head clustering makes an ordinary fixed prefix insufficient for
matching the existing model search. See the replay README for reproduction and limitations.

#### SQL ownership inventory for the next design iteration

This source inventory identifies affected ownership; it is not yet an exhaustive proof of dynamic
SQL, triggers, operator tools or all downstream consumers. References are in
`workers/llm-dispatch-v2/src/coordinator.js` unless stated otherwise. The inventory must be
validated against every actual statement and transaction before L3.

| Representation | Current readers and writers to migrate together |
|---|---|
| Queued model index | `_indexQueuedJobModels`, `_unindexQueuedJob`, `claimDispatchWindow`, `_reconcileUnroutableJobs`, `detailedStats`, `confirmPurge`, schema migration and the priority-sync trigger. Enqueue, supersede, cancel, claim, completion/requeue and purge call these helpers indirectly. |
| Jobs and active leases | `enqueueBatch`, `cancelBatch`, `claimDispatchWindow`, `authorizeRetry`, `attemptStarted`, `completeBatch`, `_inFlightCounts`, queue counter/recount, route inventory, terminal feeds, ack/retire and purge methods. Preserve stale-lease fencing and every indexed state lookup. |
| Route/provider ledgers | `_getOrCreateRouteLedger`, `_getOrCreateProviderLedger`, `_rankModelsByCapacity`, `_admitContext`, `_writeRouteLedger`, `_writeProviderLedger`, quota and pause probes, `claimDispatchWindow`, `authorizeRetry` and `completeBatch`. Preserve per-window reservations and provider sharing. |
| Estimates and usage | `_calibration`, `_calibrateEstimate`, `_calibrationStats`, `_recordGemmaPacking`, `packingCeiling`, `_usageToday`, `_writeAttemptUsage`, completion and retention. Preserve route/input calibration and per-purpose daily counts. |
| Failure counters | `_recordRouteFailure`, `rateFailureStats`, `_pruneTerminalRecords`, and catalog reconciliation. The capture omitted this table; synthetic existing cells and retention have been replayed, but production contents have not. |
| Scheduler and accounting | `_activeBundles`, `_persistRowCount`, `_rollUtcDayIfNeeded`, `_rowsWrittenToday`, `reconcileRowBudget`, stats, queue recount, claim, enqueue and cancel; `src/write_budget.js` and `src/index.js` set admission reserves and validation. Account for actual packed flushes and index writes atomically. |

The priority trigger, legacy/null or malformed `queue_models`, `__unroutable__` sentinel, group
creation and cleanup, and direct operator edits are particularly important: copying only currently
queued rows leaves later inserts, requeues and priority changes incorrect. A bounded online
transition needs one authority per phase, transactionally maintained concurrent mutations and
restartable checkpoints; a startup `CREATE INDEX` over existing rows or a single bulk copy is not
a bounded migration. The current recovery loop deletes expired bundles and requeues every expired
job before searching; limiting only the job query can strand leases or permit stale completion,
so any bounded version must preserve bundle/lease fencing atomically.

## Candidates selected for further design

1. **Compact model-set queue.** One queued row per job is keyed by its exact recorded model set,
   priority, creation time and ID. A model-to-set lookup finds groups; per-group ordered seeks are
   merged in the existing order and keyset frontier. This reduces the per-model deletion fan-out.
   The prototype uses the current canonical `queue_models` string as the set key; canonicalization,
   duplicate sets, membership updates and empty-group cleanup remain open design choices. A model
   can have arbitrarily many distinct sets: naive top-N reads for every set cannot satisfy a hard
   cron-wide bound. A synthetic workerd test with 900 two-job groups read 2,700 rows when seeking
   every group; a rotating 64-group page read at most 192 rows and visited all groups in 15 pages.
   This excludes job joins, real admission and the rest of the cron, and the rotation is not global
   oldest-first. The successor must define bounded discovery and progress/fairness when the budget
   is exhausted, including head-of-line limits, the existing frontier and `yields_to` behavior.
2. **Pack route, provider and telemetry state.** Store related mutable ledger cells in a small
   number of authoritative durable rows, persist once per transaction, and read those cells in
   all claim, completion, retry, stats, calibration, maintenance and operator paths. The prototype
   uses scheduler JSON; a separate packed route row is a viable fallback. Do not dual-write the
   existing per-route and per-cell tables indefinitely: doing so erases the measured savings.
   Preserve learned calibration windows, per-route request/token resets, every input-window lease
   token, refund timing, provider sharing, per-day/purpose usage and route-failure retention. The
   captured telemetry and
   route JSON started at roughly 372 KB; size, bounded retention, CPU and Durable Object limits
   must be demonstrated on worst-case supported catalog and workload, not assumed from one sample.
3. **Bounded active-lease registry and partial indexes.** Keep enough lease metadata in a
   transactionally updated, bounded registry to answer active-call counts, route concurrency,
   expired lease reaping and bundle completion without scanning queued or terminal history. Pair
   it with explicit queued and terminal indexes, but prove every current `jobs` query remains
   indexed. The prototype only substitutes five query shapes. It does not cover every SQL caller,
   eviction, rollback, cancellation, late completion, individual state repair or direct operator
   edit. The captured local index build wrote 4,029 rows before the compact-queue build; a live
   migration cannot charge that unbounded work to one cron or reset the current daily quota.

**Not selected for implementation yet:** bundle-oriented job state has substantial theoretical
savings, but the existing lab only mirrors a simplified state machine. It has not been integrated
with the real coordinator's 429 authorization, all failure classes, idempotent polling, split
rebatches, retention and lease fencing. The combined job/queue table also needs more evidence: a
six-job SQL microbenchmark saves six claim writes, but does not implement the entire lifecycle.
Keep both as research candidates, not dependencies of the three selected designs.

## Intended implementation surfaces and open choices

A standalone `workers/llm-dispatch-v2/src/compact_queue.js` lookup helper is exercised by the
local replay and unit tests, including SQLite-compatible UTF-8 ordering for non-ASCII job IDs.
The production coordinator now has an inactive-by-default compact queue authority path for
enqueue, claims, recovery, cancellation, unroutable rescue and detailed statistics. Its durable
selector and schema checks are exercised locally, but no production migration activates it.
The hourly queued-job recount now scans at most 64 compact group memberships per pass, using a
persisted keyset cursor and a fixed pass endpoint, and removes only memberships whose model set
has no queued entries. The page size is reduced against the remaining write budget and extra group
indexes; an unexpected group-table trigger defers cleanup. A local fixture with 4,010 queued jobs
and 130 synthetic stale memberships scanned and removed 64: the whole recount and cleanup used
4,208 reads and 66 writes, including the existing queue recount and two scheduler writes. This
hourly work is not included in the per-claim replay figures. The cap does not guarantee cleanup
keeps pace with arbitrarily high model-set churn; monitor cardinality and total daily reads.
A 24-tick captured-data replay exercised that coordinator queue path with simulated packed
ledgers, a paused enqueue and completion, and an object restart after tick 12. All selections,
retry outcomes and audited job/route/provider hashes matched the legacy control. The experiment
retained the legacy jobs-state index for restart compatibility, so it does not measure the final
optimized schema; mean / maximum originating-tick reads were 711.9 / 1,402 and writes 43.2 / 69,
versus 600.5 / 954 and 111.6 / 173 for the control. These are mixed-result samples, exclude
migration, ingress and cleanup, and do not establish production parity or a hard limit.
Three 80-tick delayed-call runs at the local 15-bundle / 90-call settings, with a crash every
ninth claimed bundle, also matched all 240 selections and audited job/route/provider hashes.
Each side claimed 1,015 jobs including retries. The same production queue path with laboratory
packed ledgers averaged / peaked at 1,141.9 / 1,702 reads and 15.2 / 43 writes per originating
tick; the legacy control was 884.2 / 1,347 and 36.9 / 119. The cost excludes migration, ingress,
cleanup and work still in flight after the sample; the laboratory ledgers are not production code.
As a separate implementation checkpoint, three paired 80-tick runs used the coordinator's actual
compact queue and packed-provider paths while leaving route, usage, failure and lease storage
legacy. All 240 selections and audited job/route/provider hashes matched; each side claimed 1,013
jobs including retries. The coordinator candidate averaged / peaked at 1,533.8 / 2,248 reads and
37.6 / 83 writes per originating tick, versus 947.2 / 1,435 reads and 54.6 / 147 writes for the
legacy control. The sample included 132 six-job ticks, two empty ticks and 106 partial ticks.
Completion costs were attributed to their originating ticks; ingress, the one-time migration and
hourly cleanup were excluded. This is evidence for the partial implementation, not a change to the
selected full packed-state scope or a forecast of account-wide daily costs.
A compact priority-sync trigger is exercised
in local rollback and paused promotion tests. Cutover must retire or deliberately coordinate the
legacy priority trigger and define how the original index is rebuilt if rollback is needed; running
both indefinitely adds writes and leaves the old representation stale after ordinary claims. Its
per-model group enumeration can grow with the number of distinct model sets; the accepted read
objective is average and total cost, but scale and daily quota still require measurement.

The affected production surface is `workers/llm-dispatch-v2/src/coordinator.js`, its accounting
policy in `src/write_budget.js`, worker tuning validation in `src/index.js`, the existing
`bench/rows-written/` and `test/rows-read.test.js` harnesses, and coordinator/dispatch tests.
The local `bench/route-selection/` prototype provides candidate discovery and state-layout
experiments but is not production code. The public job protocol, producer clients, B2 keys, route
catalog policy and output artifacts are unchanged by this design. No dependency or pipeline
version bump is proposed. Packed format, schema/version identifiers, SQL names, exact interfaces
and scope of any configuration change remain open. The maintainer explicitly authorized ongoing
implementation ahead of L3; the compact queue and provider authorities are inactive building
blocks. Production activation requires the remaining design, validation and rollout work below.

An inactive packed-provider path is also implemented in the coordinator. It loads and validates
the durable provider map per transaction and flushes changes with the scheduler accounting row;
a conservative 128 KiB provider-payload guard fails the transaction rather than dropping data.
The guard alone does not bound the combined scheduler row. A 24-tick mixed-result local replay
using the production compact queue and provider path, with the other packed representations still
simulated, matched all selections and job/route/provider audit hashes across an object restart.
Recorded accounting matched measured writes on all 23 same-day ticks; the remaining tick crossed
the UTC-day rollover. Three further 80-tick delayed-call runs with the production compact queue
and provider path also matched all selections and audit hashes against their legacy controls;
their aggregate read and write means and maxima matched the compact-path figures above. Other
packed state remained simulated. This is not a production migration or a complete packed-state test.
In particular, direct edits to the legacy `providers` table would not update an active packed
ledger; operator tooling and rollback must explicitly target the authoritative format.

The migration must preserve one authoritative representation per committed transaction through
eviction and redeployment. Its L3 design must specify incremental bounded migration of existing
queued jobs, live leases, telemetry and ledgers; concurrent enqueue/claim/completion behavior;
checkpointing, restart and rollback; format validation; cutover and repair; and handling of legacy
or malformed `queue_models`. It must meter writes and reads against existing runtime reserves,
including one-time backfill, new indexes, every index insert/delete, retry authorization and
retention. The maintainer noted roughly 25,000 writes so far today and fewer than 4,000 queued jobs;
a separately budgeted one-shot migration may be viable. Its actual source rows, index build and
legacy-ledger migration, concurrent traffic, time and rollback costs must be measured before choosing
it. Account the migration separately from recurring cron costs, including any day-wide read impact.
An unmetered in-memory cache is not an acceptable migration.

## Gates before L3, implementation and production

- Inventory every SQL caller and operation that reads or mutates the affected tables, including
  `stats`, quota probes, failures, cancel/supersede, promotion, rescues, recount, purge/retire,
  priority changes, stale completion and direct Data Studio edits. Define parity and ownership.
- Define an accounting mechanism that counts recurring statements across a cron's DO RPCs,
  protects the daily account budget, reserves space for already-started work, and defers only safe
  restartable maintenance. It must not turn a real attempted call into an
  unrecorded result or treat a deferred job as failed. Prove its behavior across overlapping
  invocations and recovery; the current prototype merely records counts after execution.
- Test 10x queue/history and model-set cardinality, empty and blocked groups, duplicate model
  pools, keyset ties, cursor wrap, priority changes and starvation, stale index rows, and daily
  read-budget exposure. Confirm matching is unique for both jobs and routes, with all existing policy and
  provider-concurrency gates and no inferred paid-provider authorization.
- Differentially compare job state, route/provider quotas, accepted/rejected size learning,
  calibration, attempt-usage reports and idempotency for every supported result and 429 class,
  mixed same-route ordering, retry denial/grant, timeout, expiry, stale lease, cancel, duplicate
  completion, crashes at transaction boundaries, eviction and restart. Reconcile any divergence.
- Measure workerd billed rows for successful and mixed six-job ticks, enqueue, requeue, retries,
  result retirement and scheduled cleanup, plus total daily forecast and worst-case reserves. The
  immediate-recovery sample peaked at 50 writes and recovery-only samples deferred dispatch.
  The maintainer prefers the immediate policy and total daily write efficiency over a per-cron
  write ceiling. Establish a safe daily envelope and reserve for enqueues and in-flight results,
  including CPU, encoded row size, retention and scale tests.
- Specify a staged, reversible deployment and observability/canary/rollback plan before live
  changes. A deployment must preserve pacing and route health during coexistence. The maintainer's
  earlier permission for a temporary production experiment does not make this incomplete prototype
  safe to enable without the defined parity, budget, migration and rollback evidence.

Only after these choices, tests and estimates are concrete should this design be matured to L3,
tracked in GitHub and implemented under the repository's breakout-doc execution rules.
