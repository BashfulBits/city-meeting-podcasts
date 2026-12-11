# Route-oriented candidate experiment

> **Historical record (2026-10-29), kept as written.** It predates the packed state that shipped in
> #2558. For current behaviour read [review/57](../../review/57-llm-dispatch-row-efficiency.md).
> Paths below are relative to the tree that `regenerate.py` rebuilds; see [README.md](README.md).

This local-only workerd experiment compares a model queue seek with six route queue seeks,
followed by maximum-cardinality matching. It creates a fresh SQLite Durable Object for each run.
It does not contact AI Gateway, use credentials, or modify production state.

```sh
cd workers/llm-dispatch-v2
WRANGLER_LOG_PATH=/tmp/citypods-wrangler.log \
WRANGLER_REGISTRY_PATH=/tmp/citypods-wrangler-registry \
  wrangler dev --local --ip 127.0.0.1 --port 18793 --persist-to /tmp/citypods-route-bench \
  -c bench/route-selection/wrangler.jsonc
# In another terminal, repeat with scenario=exclusive, overlap, or stuck; limit=6 or 32.
curl 'http://127.0.0.1:18793/?scenario=exclusive&n=120&limit=6'
```

The local DO SQL cursor reports `rowsRead` and `rowsWritten`. Index writes are the mean per job
for inserting and later deleting all its candidate entries. They exclude the jobs table, other
production indexes, accounting, requeues, and other lifecycle work.

## Example results

Local Wrangler 4.131.1, 120 jobs, six available routes, candidate limit 6 per lookup:

| Queue | Model slots / reads | Route slots / reads | Model index writes per job | Route index writes per job |
|---|---:|---:|---:|---:|
| Exclusive routes, clustered by route | 1 / 12 | 6 / 36 | 2 | 2 |
| Overlapping routes | 6 / 12 | 6 / 36 | 2 | 2.25 |
| All heads temporarily ineligible | 0 / 12 | 0 / 36 | 2 | 12 |

At limit 32, the corresponding model/route slots and reads were 2/64 vs 6/125, 6/64 vs
6/140, and 0/64 vs 0/192. The route lookup fetches only IDs, whereas the model lookup joins
the jobs table. A real route implementation must also fetch jobs and evaluate eligibility;
its reads would be higher. These are candidate-query counts, not total claim costs.

The exclusive case deliberately groups 20 jobs for each route at the queue head. The overlap
case starts with three jobs compatible with all six routes followed by route-exclusive jobs.
In the stuck case every job is indexed under every route but the first half fail a simulated
live gate. All cases use one model. Matching enforces unique jobs and routes, but does not
simulate provider-level contention, route quotas, dynamic calibration, retries, or ranking.

This is an isolated comparison of SQL access patterns, **not a benchmark of the production
`claimDispatchWindow`**: production uses real policies, live gates, model ranking, a bounded
extended scan, and greedy selection. The experiment assumes route membership is already known;
it does not price catalog changes, stale index repair, or maintaining membership as eligibility
changes. The model matcher is more capable than production's greedy assignment. Consequently
these numbers do not predict actual cron fill rates or establish that a route index is worth
deploying. A next step is a replay of representative real queue shapes against the actual
coordinator, measuring full claim and lifecycle counters before any production change.

## Replay of a production-shaped queue (2026-10-28)

Data Studio exported the live schema separately and, in one read-only query, 4,027 queued or
leased jobs, 11,468 `job_models` rows, 87 routes, 15 providers, 94 estimates, 338 ingress
rows, 282 usage rows, and one scheduler row. No pauses were present. The query read 16,316
rows once; this is capture cost, not cron cost. Terminal jobs and some ancillary tables were
not captured, so this is not a full database backup. The capture contains private job metadata
and lease tokens; keep it outside the repository. The reconstructed SQLite file passed
`integrity_check`, and each captured model-index row referenced a captured queued job.

The replay runs the **current checkout's coordinator**, not the deployed binary. The live schema
has legacy scheduler columns absent in this checkout; the importer drops those columns. It uses
the checkout's compiled catalog and tuning, which can differ from production overrides. Provider
calls are simulated as successes, with synthetic usage, and no B2 calls or scheduled cleanup are
run. Consequently these figures do not establish deployed cron costs or a hard upper bound.

On the captured state and capture-time clock, one claim found **zero** jobs: 566 reads and one
write. The diagnostics included route blocks and exhausted daily quotas, provider concurrency,
and input limits. A separate replay advances the claim clock by one day to explore a hypothetical
recovery, not to forecast the actual next day. It found six distinct routes: the first claim used
333 reads and 97 writes; simulated success completion used 44 reads and 29 writes. It also reaps
the captured expired leases and performs maintenance. A later simulated claim on that same local
object used 349 reads and 63 writes for six jobs, followed by 47 reads and 31 writes for simulated
completion. Of those 63 claim writes, 42 were model-index deletions, 12 were job updates, six
were route-ledger writes, and the rest were provider/scheduler writes. Clock advancement crosses a
UTC day while the coordinator's transaction accounting uses the real wall clock; day-rollover
bookkeeping is therefore artificial in this scenario. Retry, cleanup and concurrent ingress were
not measured. None of these runs measured the proposed route index.

To run a private capture locally, start the local server from `workers/llm-dispatch-v2`:

```sh
WRANGLER_LOG_PATH=/tmp/citypods-wrangler.log \
WRANGLER_REGISTRY_PATH=/tmp/citypods-wrangler-registry \
  wrangler dev --local --ip 127.0.0.1 --port 18794 --persist-to /tmp/citypods-replay-state \
  -c bench/route-selection/replay-wrangler.jsonc
python bench/route-selection/load_replay.py /path/to/capture.csv /path/to/schema.csv \
  --now CAPTURE_TIME_IN_MILLISECONDS
```

The server accepts arbitrary local seed rows and is solely for isolated development. Never deploy
it or bind it to a public interface. Each loader run uses a fresh local object. Replays mutate
that local copy and can retain private data in the chosen local persistence directory.

## Write-reduction prototypes (2026-10-28)

On the same captured queue and hypothetical next-day scenario, after two simulated ticks:

| Variant | Claim reads / writes | Completion reads / writes | Total writes |
|---|---:|---:|---:|
| Existing coordinator | 349 / 63 | 47 / 31 | 94 |
| Compact queue removal only | 311 / 27 | 47 / 31 | 58 |
| Compact removal plus packed telemetry | 311 / 27 | 38 / 21 | 48 |
| Above plus terminal-only job index | 24,388 / 21 | 4,065 / 21 | 42 |

The packed prototype stores the final calibration and attempt-usage values in one SQLite row.
For this single success batch, applying the ten intercepted SQL operations separately to the
original tables produced exactly the same values as the packed row; that verification costs 11
additional writes and is not part of the measured prototype. A real implementation would read
the packed representation directly rather than materializing both copies. The captured telemetry
occupied about 305 KB before the measured batch. Growth, retention, CPU and row-size limits need
measurement. The adapter handles only the particular success-path statements exercised here;
unrecognized telemetry writes fail closed. Other readers, Gemma packing, failures, retries,
rollback and concurrent calls are not implemented or proven.
The experiment's direct packed-row flush bypasses the coordinator's internal accounting wrapper;
the independent cursor meter includes that write, but the daily-budget counter does not. A real
implementation must account for it atomically and rederive its row-budget reservations.

The compact queue has one row per job and one small model-to-set entry per distinct set. Its local
initial build wrote 4,015 queue rows and 20 group rows for nine sets, outside the measured cron.
Replacing the existing index reduces future insertion costs for multi-model jobs, but the setup is
not a safe live migration plan. The prototype changes **removal only**: the measured claim still
discovers candidates from the original `job_models` table, which becomes stale after that claim.
It is suitable for one measured claim only. Discovery and all enqueue, retry, requeue, cancellation,
priority, migration, and recovery paths must be changed before this can be a working scheduler.

Separately, bounded per-model-set candidate queries returned the same first 32 jobs as the original
model index for five tested models. They read 66–326 rows versus 64, including job joins; a full
claim using them was **not** measured. The number of distinct sets can grow, so a production design
must bound lookup reads, preserve ordering and frontier behavior, and account for groups with no
work. The 311-read figure above uses the old candidate discovery and is not evidence the integrated
alternative satisfies the 2,000-read ceiling.

Dropping the general state index saves six claim writes, but the resulting scans exceeded 28,000
reads across claim and completion. Adding a leased-only index brought writes back to 48 and still
read over 8,000 rows during the claim. Neither index variant is acceptable as implemented. The
42-write result is therefore not evidence that the 30–40 target is feasible under the read cap.
The next investigation is replacing the affected state lookups with bounded access to active lease
metadata, then measuring the complete implementation and lifecycle, including enqueue, retries,
cleanup, migration, and quota accounting.

Example: use the same server above and replay from a private capture. The timestamp below is the
capture time advanced one day; as explained above, this creates artificial accounting rollover.

```sh
python bench/route-selection/load_replay.py /path/to/capture.csv /path/to/schema.csv \
  --now 1793326413031 --prime 2 --compact --packed --verify \
  --compare-model deepseek/deepseek-v4-flash
```

`--terminal-index` and `--leased-index` enable the read-heavy local index variants. Verification
mutates the local object after measurement to compare the packed values with the ordinary tables.

## Repeated-tick comparison (2026-10-28)

This section supersedes the single-tick write comparison above. The local harness now sets the
same simulated clock for claim and completion, so the earlier artificial daily rollover is gone.
The `Date.now` override is local-only and replay objects must run sequentially. Two setup ticks
were run first; each method then measured 12 consecutive one-minute ticks on the same captured
queue, with synthetic successful responses. Counts below are means per measured tick for claim
plus `completeBatch`; no B2, gateway, retries, enqueue, cleanup, or failed responses are included.

| Method | Jobs per tick | Mean reads | Max reads | Mean writes | Max writes |
|---|---:|---:|---:|---:|---:|
| Current coordinator | 6 | 425.7 | 458 | 76.6 | 92 |
| Compact queue and separate packed telemetry | 6 | 519.6 | 604 | 46 | 46 |
| Compact queue and telemetry in scheduler | 6 | 518.6 | 603 | 45 | 45 |
| Above plus route ledgers in scheduler | 6 | 399.3 | 483 | 33 | 33 |
| Above with a separate packed route row | 6 | 401.3 | 485 | 35 | 35 |

All five methods selected the same ordered job fingerprints and routes in all 12 ticks. The
packed telemetry values matched the normal tables after replaying 113 captured operations; packed
route values matched after replaying 144 route operations. Those replays are validation only, not
part of the measured cost. The first row-packed method is the earlier 48-write baseline: it now
measures 46 because the prior day-rollover artifact added two writes. Mean reads include the
prototype's per-model-set candidate discovery; unlike the earlier single-tick result, this path
does not use the stale original index for ordinary admission. New model-set candidates are joined
to jobs and merged in queue order. Group lookup still has no enforced cap as group count grows.

A second 12-tick replay began at the captured quota state without the optimistic next-day shift.
The current coordinator and the two packed prototypes selected the same jobs on every tick, but
all methods dispatched zero jobs on the first two ticks and one per tick thereafter (10 jobs
total). Current: mean/max 591.8/617 reads and 9.7/12 writes. Compact plus separate telemetry:
1,249.8/1,303 reads and 8.5/10 writes. Compact plus scheduler-packed telemetry and routes:
1,137.2/1,189 reads and 6/7 writes. This is an eligibility-limited case, not evidence that the
approach can fill six slots when routes are blocked. Telemetry verification passed for the
separate-telemetry run. The packed-route verification request lost its local proxy connection in
this second scenario, so route-state equality there is not verified; the measurements without
verification completed. The earlier, six-per-tick route verification passed.

The 33/35-write variants are **research prototypes**, not production-ready fixes. Normal
candidate discovery, simple requeues, and success-path telemetry are exercised, but the other
call sites that still query `job_models`, all failure and retry paths, lease expiry, migration,
statistics, cleanup, storage limits and CPU cost need work. The packed-route adapter handles
existing routes and the tested update expressions only, is not safe on transaction rollback or
object eviction, and is not a complete SQL substitute. The telemetry adapter omits several
paths and readers. The scheduler-packed payload starts at roughly 372 KB in this sample;
serialization costs and growth are not measured. The separate-row variants' direct writes
bypass the coordinator's accounting wrapper and must be included in a real budget implementation.
Moving the same data into a packed row saves writes only if every consumer uses that authoritative
representation; maintaining both original tables would reintroduce the writes.

To reproduce the 33-write experiment with a private capture:

```sh
python bench/route-selection/load_replay.py /path/to/capture.csv /path/to/schema.csv \
  --now 1793326413031 --prime 2 --ticks 12 --compact --packed \
  --packed-scheduler --packed-routes --verify
```

Add `--routes-separate` to use a separate packed route row. Omit `--packed-routes` for the
45-write variant, or omit `--packed-scheduler` too for the 46-write baseline. Each invocation
uses a fresh local object. Do not run invocations concurrently while overriding `Date.now`.

## Four additional write experiments

All experiments below are local-only prototypes, not production changes. Each full coordinator
replay starts with the same capture, advances to the hypothetical next-day scenario, primes two
ticks, then measures 12 ticks. The local harness also seeds `Math.random` per simulated tick so
upstream cooldown jitter is identical between variants. No external provider, B2, actual cron,
enqueue, scheduled cleanup or concurrent RPCs are executed in these replays.

1. **Pack provider ledgers into the scheduler.** On top of the 33-write packed-route variant,
   this measured 32 writes and 395.9 reads per tick (maximum 480 reads), with six jobs each tick.
   All 12 provider-ledger updates matched the normal provider table when replayed independently;
   route and telemetry verification also passed. This adapter only covers the provider statements
   hit by the replay, and the scheduler row gets larger.
2. **Bundle state.** `bundle_lab.js` is a separate state-layout model, not `LLMSchedulerDO`.
   Over 12 synthetic six-job cycles it tracked enqueue, claim, an in-lease 429 authorization,
   mixed completion, four-job rebatching, lease expiration and reclaim, success, and retirement.
   It covered 400 request defects, 429 RPM/TPM/RPD/upstream capacity, 503 server/upstream failure,
   413 route-size exclusion, deferred-before-start, and stale-generation fences. The simplified
   reference and bundle representations agreed in 432 state checks and fenced 12 stale results.
   Including mapping creation, rebatching, expiry and retirement, the simplified reference used
   768 writes/420 reads, versus 324 writes/144 reads for bundle rows and job locators: 64 vs 27
   writes per synthetic cycle. Validation reads are outside those totals. Rebatching cost six
   bundle-side writes per cycle and retirement eight, so claim-time savings are not free.
   This model assumes the listed transitions; it does not validate actual failure classification,
   quota settlement, idempotency, R2/B2 operations, simultaneous RPCs, rollback, or migration.
   Those are prerequisites for a real bundle implementation, not conclusions from this test.
3. **Combine job and queue entry.** A six-job SQLite microbenchmark combined job metadata and
   the queue index in one table, with unique job and idempotency keys, queued-purpose and
   queued-update indexes, a queued model-set index, and leased and terminal partial indexes.
   It wrote 36 rows for enqueue, 12 for claim, and 12 for completion. The equivalent compact
   queue plus existing job row spent 18 writes at claim (12 job updates plus six queue deletions),
   so this layout saved six claim writes in this limited test. `EXPLAIN QUERY PLAN` showed index
   searches for the four sampled access patterns. It does not implement real job columns,
   candidate grouping, retries, recovery or the full set of terminal queries, so it is not yet
   proof that all production lookups remain bounded or that total lifecycle costs improve.
4. **Bounded active-lease registry.** This local adapter keeps active leased job snapshots in
   scheduler JSON, supplies them to the five tested lease-count, expiry and bundle lookups,
   and replaces the general state index with queued-only and terminal-only indexes. Together
   with the compact queue and packed telemetry, routes and providers, the 12 success ticks each
   claimed and completed six jobs for 26 writes, averaging 407.9 reads (maximum 492). The
   independent lease-registry comparison matched the actual leased rows after the run. Building
   the replacement local indexes wrote 4,029 rows, outside the measured ticks. The adapter adds
   one indexed job refresh read per state update; it only covers selected SQL queries and is not
   safe for arbitrary call paths, rollback or eviction. Full terminal queries and cleanup were
   not tested; the queued and terminal partial indexes must also be checked against every real
   query and workload before replacing the existing index.

### Actual coordinator mixed-result differential

To exercise failure logic beyond the simplified bundle model, two local copies of the **real**
coordinator ran the same 12 mixed ticks, with and without the experimental compact queue, packed
telemetry, packed routes/providers, and lease registry. Each six-job result batch included a
success, a 400 request defect, a 429 RPM event with an `authorizeRetry` RPC, a 503 upstream
capacity failure, a 413 route-input rejection, and a deferred-before-start result. The retry RPC
was denied 11 times and granted once. All 72 job/route selections matched; after every tick,
digests of job state, route ledger and provider ledger matched. The final packed calibration,
usage and lease-registry checks also matched. Audit scans and verification were outside the
measurement; immediate 429 authorization RPCs were included. The baseline averaged 454.1 reads
and 113.3 writes per tick (maximum 496/139); the experimental layout averaged 422.2 reads and
40.6 writes (maximum 525/43). Both yielded 13 completed, 15 failed, and 44 queued outcomes
across the measured batches. Some requeued jobs are selected again, so these are outcomes, not
72 distinct jobs. The RNG had to be fixed: independent runs otherwise choose different cooldown
jitter, which caused an apparent selection divergence unrelated to storage representation.

This differential **does not test the bundle-state model**: that model has not been wired into
the real coordinator. Nor does it cover every 429 subclass, provider response, retries after
crash, overlapping cron calls, lifecycle retention or billed B2 effects. The real mixed run
exceeds 40 writes on some ticks, so none of these measurements establishes a hard 30–40-write
ceiling. Route, provider, telemetry and lease adapters are prototype substitutes and do not yet
maintain complete production behavior or correct runtime accounting in every path.

Run the mixed coordinator experiment using the earlier server command:

```sh
python bench/route-selection/load_replay.py /path/to/capture.csv /path/to/schema.csv \
  --now 1793326413031 --prime 2 --ticks 12 --scenario mixed --audit \
  --compact --packed --packed-scheduler --packed-routes --packed-providers \
  --lease-registry --verify
```

The `--audit` checks perform out-of-band full-table reads and are excluded from tick meters; they
must never be added to production cron. For the synthetic bundle state lab, send a POST to the
local-only server: `{"action":"bundle-lab","name":"fresh-name","ticks":12}`. The
six-job combined-table experiment uses `{"action":"combined-jobs","name":"seeded-name"}`.

### Expanded failure and crash matrix

The L2 follow-up in [review/57](DESIGN_NOTES.md) selects the
compact queue, packed ledgers and active-lease registry for further design. To strengthen the
evidence, the loader now supports `--scenario matrix`: each nine-tick cycle includes an interrupted
claimed bundle and real-coordinator completion/authorization paths for own RPM, TPM, RPD,
upstream capacity, gateway limit, response timeout, route unavailability and payment required.
Each mixed completion also includes 400, 413, 503 and deferred work. On the 24-tick captured-queue
replay, two interrupted six-job bundles were requeued at their lease expiry. A third was still
active at the end. The baseline and prototype matched 144 job/route selections, post-tick job
state, route state and provider state. Route audit normalizes independently generated lease tokens
to their owning job; unmatched tokens are represented as unmatched rather than compared as UUIDs.
Final telemetry, route, provider and lease-registry comparisons passed independently.

| 24-tick matrix | Mean / maximum reads | Mean / maximum writes | Ticks over 40 writes |
|---|---:|---:|---:|
| Current coordinator | 568.4 / 704 | 118.8 / 186 | 24 |
| Local candidate | 601.1 / 890 | 39.3 / 67 | 11 |

The matrix verifies only the exercised single-threaded simulated outcomes. It does not make the
candidate safe across restart, rollback, all error classifications, unbounded group growth,
retention, account-wide ingress or other SQL paths. It proves neither a 2,000-read hard bound nor
a 40-write maximum. The checkout catalog and simulated data may differ from deployed production.

For reproducibility, run the loader twice with the same snapshot and clock; add `--scenario matrix
--audit`, and add `--compact --packed --packed-scheduler --packed-routes --packed-providers
--lease-registry --verify` only to the candidate run. Compare the two local JSON files with:

```sh
python bench/route-selection/compare_replays.py baseline.json candidate.json --max-reads 2000
```

The comparison checks every tick's selections, job states, normalized route and provider digests,
retry authorization and final packed-state verification without printing job IDs. Adding
`--max-writes 40` intentionally fails on this capture, because the measured maximum is 67. Audit
queries and separate verification/materialization remain outside the simulated tick meter.

### Failure-counter packing and recovery-only ticks (2026-10-29)

On the same 24-tick matrix, `--packed-failures` stores per-day/route/failure cells in scheduler
state instead of separately updating `route_failures`. It reduced the candidate's mean/maximum
from 39.3/67 to **33.0/58 writes** and mean/maximum reads to **598.4/885**. All 144 selected
jobs and per-tick job, normalized route and provider digests matched the original; independent
materialization matched all 84 packed failure events. The snapshot did not include preexisting
`route_failures`, so the local failure table started empty. This adapter only handles the tested
write shape; live readers, preexisting cells and retention are not implemented.

Adding `--reap-only` deliberately suppresses new admissions whenever any lease is expired while
the same claim RPC reaps it. It reduced the observed mean/maximum to **30.4/34 writes** and
**580.6/922 reads**, with no tick over 40 writes. Two of 24 ticks admitted zero jobs; the other
22 admitted six (132 total). Independent final packed-state checks passed, but this policy
changes the timing and selection of jobs and is not tick-by-tick equivalent to the baseline.
It does not implement hard caps, bound recovery of an arbitrary number of expired leases, or
prove that reaping-only work itself always fits 40 writes. Selection parity is not expected when
the policy intentionally defers a claim.

### Model-set cardinality stress

The local `group-lab` fixture creates 900 model sets with two candidate entries each: the first
is ineligible and the second fits a synthetic route. Scanning all groups and their two heads used
2,700 billed reads. Paging 64 groups with a rotating keyset frontier used at most 192 reads per
page and visited all 900 groups in 15 pages. This is a lookup-only synthetic test: it excludes job
joins, real policy/capacity checks and all other cron work. It trades global oldest-first ordering
for bounded group progress and does not solve queues whose first two entries are ineligible.
The workerd fixture can be run against a fresh local object using POST body
`{"action":"group-lab","name":"fresh-name","groups":900,"pageSize":64}`.

To reproduce the parity-preserving packed-failure variant, use the matrix command above and add
`--packed-failures`. `compare_replays.py` also verifies the final failure-counter comparison when
this option is present. Add `--reap-only` for the changed-scheduling experiment; do not use the
parity comparator to demand identical per-tick selections for that variant.


### Configurable recovery cadence and telemetry (2026-10-29)

`--recovery-every MINUTES` enables scheduled recovery checks in the local packed lease-registry
prototype; values from 1 through 1,440 are accepted. The first check is due on the first measured
tick. A due check with expired leases recovers them without admitting new jobs; an empty check may
admit normally. Expired leases remain reserved between checks. If a guard prevents the expiry query,
the deadline stays due. The persisted schedule skips missed intervals without counting them as checks.

The local `recovery-status` action reports checks, useful and empty checks, expiries observed, jobs
requeued, last check/work times and next deadline, plus current expired backlog and oldest age.
Counters commit in the recovery transaction and share the scheduler update when available. An empty
check without another accounting update needs its own write. Zero pending expiries only describes
the instant observed; no automatic shutdown of recovery is proposed. This is local telemetry, not a
production endpoint.

| Interval | Claims in 40 ticks | Checks / useful | Jobs requeued | Pending at end | Mean / max reads | Mean / max writes |
|---|---:|---:|---:|---:|---:|---:|
| 1 minute | 222 | 40 / 3 | 18 | 0 | 762.7 / 1,464 | 30.4 / 34 |
| 5 minutes | 222 | 8 / 3 | 18 | 0 | 746.4 / 1,540 | 30.4 / 36 |
| 15 minutes | 207 | 3 / 2 | 12 | 6 | 951.7 / 1,910 | 27.8 / 36 |

The mixed matrix includes simulated crashes, failure classes and retry authorization. Claims are
not unique jobs or completed calls. At 15 minutes the oldest pending expiry was 441 seconds old.
A 12-tick all-success run with five-minute checks admitted six each tick and recorded three empty
checks. These are observations, not hard bounds: no concurrent enqueue, real gateway calls or
scheduled cleanup are included. The 15-minute sample is close to the 2,000-read target.

```sh
python bench/route-selection/load_replay.py /path/to/capture.csv /path/to/schema.csv \
  --now 1793326413031 --prime 2 --ticks 40 --scenario matrix --audit \
  --compact --packed --packed-scheduler --packed-routes --packed-providers \
  --lease-registry --packed-failures --recovery-every 5 --verify
```

Use `--restart-after 20` instead of `--verify` to abort and reload the local Durable Object after
tick 20. In a 40-tick comparison, selections, audited state and recovery statistics matched the
no-restart control; the first post-restart claim incurred approximately 34 additional reads.
`--fail-first-check` instead injects a transaction failure and retries; a 12-tick all-success
comparison matched the control and the failed check was excluded from telemetry. These modes cannot
use `--verify`, whose independent event history is in memory. Neither exercise proves all possible
interleavings or rollback paths. The private capture and local persistence must stay out of the repo.


### Overlapping calls and a 10-minute recovery interval

The `--delayed` experiment assigns each job a reproducible, independently sampled uniform response
delay from 0 to 720 seconds. Calls start no earlier than their planned dispatch time. In accordance
with the current worker, an invocation reports the entire bundle in one `completeBatch` RPC after
its slowest job returns: earlier responses remain leased until then. The local event queue runs
completions at their simulated time between 61-second cron ticks, and includes those RPC costs with
the cron that originally claimed the bundle. Pending calls are drained after the last tick for
originating-cron cost and packed-state verification; the recovery status is captured before drain.
`--crash-every 9` drops every ninth nonempty claimed bundle to exercise actual expiry and recovery.
This artificial crash frequency is not a production estimate. No real provider or B2 call occurs.

Three seeds of 80 ticks each on the private captured queue produced:

| Recovery interval | Claimed jobs | Ticks with 6 / 0 jobs | Useful / total checks | Requeued | Mean / max reads | Mean / max writes |
|---|---:|---:|---:|---:|---:|---:|
| 1 minute | 528 | 88 / 152 | 6 / 240 | 36 | 271.6 / 1,382 | 10.3 / 26 |
| 5 minutes | 516 | 86 / 154 | 6 / 51 | 36 | 275.0 / 1,589 | 10.1 / 26 |
| 10 minutes | 510 | 85 / 155 | 6 / 27 | 36 | 268.5 / 1,589 | 10.0 / 26 |
| 15 minutes | 504 | 84 / 156 | 6 / 18 | 36 | 259.6 / 1,382 | 9.9 / 26 |

The 10-minute runs had 21 empty recovery checks; six proceeded to claim six jobs, and 15 hit the
in-flight limit. Six useful checks each requeued a six-job interrupted bundle and admitted no
jobs that tick. Across these runs, 149 of the 155 empty ticks reached the existing in-flight call
limit. The other six were recovery-only. Claims include simulated crashes and are not completed
or distinct jobs; each run still had three normal bundles in flight at the last measured tick.

Three additional 10-minute runs without deliberate crashes claimed 546 jobs across 91 six-job
ticks and recorded 27 empty recovery checks, nine of which admitted six jobs. Their mean / maximum
originating-cron costs were 298.0 / 1,716 reads and 10.5 / 26 writes. In both groups, multiple
completions sometimes fell in the same 61-second window: the highest combined window in the
10-minute sample was 39 writes. That window count is different from attributing each completion to
its submitting cron, and neither establishes an account-wide or per-cron hard bound.

The local checkout's configured in-flight threshold is 20. The coordinator tests the count before
claiming an entire bundle; these runs observed it rise from 18 to 24. This existing behavior is an
important limitation of the load simulation and a separate production correctness question, not
a change made by this prototype. All final packed telemetry, route/provider and lease checks matched
independent materialization. The simulation does not model actual latency distributions, retry
backoff, partial batch submission, overlapping DO RPC execution, enqueue, cleanup or B2 traffic.
It cannot establish how often six slots will be available in production.

Run one seed using the server above:

```sh
python bench/route-selection/load_replay.py /path/to/capture.csv /path/to/schema.csv \
  --now 1793326413031 --prime 2 --ticks 80 --compact --packed --packed-scheduler \
  --packed-routes --packed-providers --lease-registry --packed-failures \
  --recovery-every 10 --delayed --delay-seed 1 --crash-every 9 --verify
```

Repeat with `--delay-seed 2` and `3`, and vary `--recovery-every` for comparisons. Remove
`--crash-every` to test empty recovery checks without artificially interrupted bundles. Run
experiments sequentially because this local harness overrides the isolate's clock.


### In-flight threshold of 40 (local replay)

Repeating the overlapping-call experiment above with `--max-inflight 40` changes only the
local DO's threshold after the two priming ticks; it does not modify production configuration.
The override is held in the local object and is not compatible with the restart experiment.
The remaining settings, three seeds, 80 ticks, 0–720-second response distribution and simulated
every-ninth-bundle crashes are unchanged. Results include completion costs attributed to the
originating invocation and count crashed/retried claims rather than unique or completed jobs.

| Recovery interval | Claimed jobs | Ticks with 6 / 0 | Useful / total checks | Jobs requeued | Mean / max reads | Mean / max writes |
|---|---:|---:|---:|---:|---:|---:|
| 1 minute | 660 | 110 / 130 | 9 / 240 | 54 | 374.7 / 1,724 | 12.7 / 26 |
| 5 minutes | 660 | 110 / 130 | 9 / 51 | 54 | 370.5 / 1,716 | 12.8 / 26 |
| 10 minutes | 654 | 109 / 131 | 9 / 27 | 54 | 368.6 / 1,716 | 12.7 / 26 |
| 15 minutes | 642 | 107 / 133 | 8 / 18 | 48 | 364.6 / 1,716 | 12.3 / 26 |

At ten minutes, the threshold-20 comparison claimed 510 jobs on 85 ticks; threshold 40 claimed
654 on 109 ticks. The threshold of 40 was never reached: the unchanged five-active-bundle limit
allowed at most 30 in-flight jobs in this six-job replay, and explained 122 of 131 empty ticks.
The nine others were recovery-only. Eleven empty checks admitted six jobs. Without artificial
crashes, the 10-minute threshold-40 case claimed 714 jobs on 119 ticks, versus 546 on 91 ticks
with threshold 20. It averaged 386.6 reads and 13.4 writes per originating cron, with maxima of
1,716 and 26. Across the crash-injected ten-minute runs, the busiest 61-second window combined
40 writes across several invocations. Account-wide ingress and cleanup remain excluded.

All 12 crash-injected runs passed selection uniqueness and packed-state materialization checks.
These measurements cannot predict real provider latency, route availability or hard cost ceilings.
To reproduce, use the earlier command and add `--max-inflight 40`; compare against the same
command without the option. Keep the active-bundle limit unchanged when reproducing these results.


### Active-bundle limit 15, in-flight threshold 40

The same three 80-tick seeds and simulated every-ninth-bundle crashes were rerun with local
`--max-inflight 40 --max-bundles 15`. Overrides take effect after the two priming ticks and are
local in-memory experiment options; neither changes production or survives local object restart.
Calls have independent 0–720-second delays, and completion row costs are attributed to the cron
that claimed the bundle.

| Recovery interval | Jobs claimed | Ticks with 6 / 1–5 / 0 | Useful / total checks | Jobs requeued | Mean / max reads | Mean / max writes |
|---|---:|---:|---:|---:|---:|---:|
| 1 minute | 786 | 124 / 22 / 94 | 12 / 240 | 72 | 617.2 / 1,920 | 15.2 / 26 |
| 5 minutes | 790 | 123 / 28 / 89 | 12 / 51 | 72 | 642.1 / 1,920 | 15.3 / 26 |
| 10 minutes | 788 | 120 / 26 / 94 | 12 / 27 | 72 | 669.7 / 1,920 | 15.2 / 26 |
| 15 minutes | 773 | 122 / 18 / 100 | 12 / 18 | 72 | 662.0 / 1,896 | 14.9 / 26 |

At ten minutes, the five-bundle baseline claimed 654 jobs on 109 six-job ticks. With 15 bundles,
the distribution was 0:94, 1:10, 2:2, 3:6, 4:4, 5:4, 6:120. Twelve ticks were recovery-only
and 66 reported the in-flight limit. The remaining empty ticks reported mixed admission limits;
the reason counters also include partial claims. Eight empty recovery checks proceeded to claim
at least one job. The gate admitted up to 42 calls despite a threshold of 40 because it checks the
existing count before adding a bundle. The busiest 61-second window across the sample had 51
combined writes from different invocations; this differs from attributing writes to the original
cron and excludes ingress and maintenance. The 1,920-read maximum is close to 2,000, not a bound.

Three additional ten-minute runs without artificial crashes claimed 785 jobs across 240 ticks: the
distribution was 0:96, 1:7, 2:7, 3:3, 4:2, 5:3, 6:122. Mean / max originating-cron costs were
757.0 / 1,926 reads and 14.7 / 26 writes. The small difference from the crash sample is a
consequence of finite runs and divergent queue/timing trajectories, not evidence crashes help.
All packed-state materialization checks passed. This simulation omits actual calls, B2, concurrent
DO RPCs, retries, enqueue, cleanup, and production latency distributions. Reproduce using the
preceding command with both `--max-inflight 40 --max-bundles 15`.


### Threshold 90 and existing-coordinator control

The delayed-call test was repeated at local `--max-inflight 90 --max-bundles 15`. The control
uses the checkout's existing coordinator tables, claim algorithm and immediate expiry recovery,
without compact queue or packed state. The candidate uses those prototype optimizations and
ten-minute scheduled recovery-only checks. Both use the same capture, two priming ticks, three
80-tick seeds and the same deterministic delay rule. Timing is uniform from 0 to 720 seconds
per job; each nonempty claim is a simulated invocation and each bundle settles in one batch.
An interrupted bundle is deliberately injected at every ninth nonempty claim. Once scheduling
differs, the selected jobs and response times can diverge. The checkout and captured data need
not be identical to the deployed worker and its live settings.

| Recovery policy | Claims | Ticks with 6 / 1–5 / 0 jobs | Mean / max reads | Mean / max writes |
|---|---:|---:|---:|---:|
| Existing, recover while claiming | 1,015 | 129 / 111 / 0 | 980.8 / 1,445 | 55.2 / 155 |
| Prototype, every 10 minutes | 978 | 122 / 99 / 19 | 1,110.9 / 1,745 | 18.7 / 49 |

Costs include later completion RPCs with the originating cron, including calls finishing after
the last sampled tick. The prototype's 15 useful recovery checks requeued 87 jobs. Three ticks
exceeded 40 writes, each at 49; one such tick recovered 12 jobs. The baseline had 137 ticks
over 40 writes, including 133 of at least 50. The busiest sampled 61-second window combined
230 baseline writes or 75 candidate writes across invocations; these do not include ingress or
maintenance. The candidate peaked at 78 in-flight calls, below the configured threshold of 90.
Candidate partial-claim diagnostics included route concurrency, provider concurrency, route
capacity and per-bundle route limits; the simulation does not establish live constraints.

Without simulated crashes, both methods selected exactly the same job/route pairs on all 240
ticks and claimed 1,019 jobs. Their distribution was 129 ticks with six, 108 with one to five,
and three with none. The baseline averaged / peaked at 974.5 / 1,420 reads and 53.5 / 92 writes;
the prototype used 1,188.4 / 1,753 reads and 19.0 / 26 writes. No baseline packed-state checks
apply, because it uses existing tables. All prototype materialization and route-uniqueness checks
passed. Audit scans are outside the meter; no real provider, B2, enqueue or cleanup was simulated.
No test proves a hard bound.

The prototype with interrupted bundles also produced these interval results:

| Recovery interval | Claims | Ticks with 6 / 1–5 / 0 | Useful checks | Mean / max reads | Mean / max writes |
|---|---:|---:|---:|---:|---:|
| 1 minute | 982 | 122 / 98 / 20 | 18 | 1,087.4 / 1,745 | 18.8 / 26 |
| 5 minutes | 964 | 122 / 97 / 21 | 18 | 1,094.4 / 1,745 | 18.5 / 26 |
| 10 minutes | 978 | 122 / 99 / 19 | 15 | 1,110.9 / 1,745 | 18.7 / 49 |
| 15 minutes | 988 | 124 / 104 / 12 | 12 | 1,132.3 / 1,745 | 18.9 / 49 |

For the candidate, use the preceding reproduction command with `--max-inflight 90`; for the
control, omit `--compact`, all `--packed*` options, `--lease-registry`, `--recovery-every`, and
`--verify`, retaining `--max-inflight 90 --max-bundles 15 --delayed --crash-every 9`. Remove
`--crash-every` for the no-crash comparison. Run sequentially. Local override options do not
change production and do not survive local object restart.


### Existing claim path with write reductions

A separate local control retains the existing model-index candidate SQL, ranking, admission and
immediate recovery while applying packed telemetry, routes, providers, failures and the lease
registry. It omits `--compact`: compacting replaces model-index discovery SQL and would not be
an unchanged-query control. These packing adapters substitute storage operations and are not
complete production implementations. A second control adds the compact queue but keeps the
existing ranking, admission and immediate recovery; it changes the candidate lookup SQL and
therefore is a behavioral control, not an unchanged-query control.

All four methods used threshold 90, 15 bundles, the same snapshot, 61-second ticks, deterministic
0–720-second calls, three 80-tick seeds and a deliberately interrupted bundle every ninth
nonempty claim. Completion cost is attributed to the submitting cron, even after the final tick.

| Method | Claims | 6-job / empty ticks | Mean / max reads | Mean / max writes | Ticks >40 writes |
|---|---:|---:|---:|---:|---:|
| Existing coordinator | 1,015 | 129 / 0 | 980.8 / 1,445 | 55.2 / 155 | 137 |
| Existing lookup, packed state and leases | 1,015 | 129 / 0 | 603.8 / 898 | 36.9 / 122 | 106 |
| Compact lookup, packed state, immediate recovery | 1,015 | 129 / 0 | 1,188.6 / 1,744 | 19.6 / 50 | 9 |
| Compact lookup, packed state, 10-minute recovery | 978 | 122 / 19 | 1,110.9 / 1,745 | 18.7 / 49 | 3 |

The first three selected exactly the same job/route pairs on all 240 ticks. The scheduled-recovery
variant deliberately skips admission when it reaps, changing subsequent schedules. A separate
80-tick crash replay matched job, normalized route and provider state after every tick for both
eager-recovery controls against the baseline. Audit queries are outside the recorded costs. All
packed telemetry, route, provider, failure and lease-registry materialization checks passed.

For non-crashed six-job bundles, the average originating-cron writes were 82.9 for the baseline,
55.1 for packed state with original lookup, and 27.8 for compact lookup with immediate recovery.
These averages can include recovery work in the same tick. Eight compact/immediate ticks reached
50 writes; a representative one used 37 for claim/recovery and 13 for completion. The original
index's per-model deletes remain a major cost. The compact lookup reduces those writes but raised
reads in this workload; none of the numbers proves a hard cap.

Without artificial crashes, all four methods again matched all 240 selections. Existing lookup
with packed state averaged / peaked at 603.6 / 898 reads and 34.4 / 62 writes; compact lookup
with immediate recovery used 1,187.4 / 1,752 reads and 19.0 / 26 writes. The baseline used
974.5 / 1,420 reads and 53.5 / 92 writes. Peak 61-second windows in the interrupted runs were
230 baseline, 153 original-lookup packed, 89 compact/immediate and 75 compact/scheduled writes,
excluding ingress and maintenance. These are independent window totals, not cron attribution.

To reproduce the unchanged-query control, use the 90-call baseline command above and add
`--packed --packed-scheduler --packed-routes --packed-providers --lease-registry
--packed-failures --verify`. Add `--compact` for the changed-lookup control; do not add
`--recovery-every`. Add `--audit` to paired baseline and control runs for out-of-meter digests.
The snapshot does not include existing `route_failures`; failures, concurrency, maintenance,
migration and production configuration remain outside these claims.


### Immediate recovery telemetry experiment

`--recovery-immediate` adds local persisted recovery counters while preserving immediate expiry
sweeps and allowing the same tick to admit jobs. It requires `--lease-registry` and cannot be
combined with `--recovery-every` or `--reap-only`. Every actual expiry query counts as a check;
a guard that exits before the query does not. The status reports check/work counts, expired jobs
seen and requeued, last check/work and current expired backlog. It is not a production endpoint.

On three 80-tick delayed mixed-crash seeds at the local 90-call/15-bundle settings, selections
matched the compact/immediate control on all 240 ticks; 21 of 240 checks requeued 87 jobs.
Accounting was 1,189.6 / 1,745 mean / max reads and 19.6 / 50 writes per originating cron,
versus 1,188.6 / 1,744 and 19.6 / 50 without telemetry. A paired 80-tick audit also matched
job, normalized route and provider digests, and packed-state checks passed. Three no-crash seeds
matched all 240 selections and recorded 240 empty checks. A 24-tick mixed-result restart and a
12-tick rollback failpoint each matched control selections, audited state and recovery counters;
this exercises only the specified restart and failure points. A separate 24-tick mixed-result
matrix, including 429 subclasses, timeout, 400, 413 and 503 outcomes and retry authorization,
matched the no-telemetry control's selections, authorization and audited state on every tick;
independent packed-failure materialization matched 84 simulated events. The captured database
omits prior failure-counter rows, so this does not validate migration of existing failures.

Empty checks are not necessarily free. An `--empty-queue` fixture discards captured jobs and
model-index rows and clears the local scheduler's active bundle and queue count before seeding.
Over 24 no-work ticks, the control wrote 40 rows and immediate telemetry wrote 61: 21 extra
writes. Both had a 38-write first tick, outside the simple steady-state idle comparison; on
subsequent ticks, the control wrote twice and telemetry wrote on all 23. This local example
excludes enqueues and concurrent calls. A separate 24-tick in-flight-blocked sample added no
writes because the scheduler row was already written on each claim. Exact persistent empty-check
counts therefore have a meaningful idle cost that the production design must account for or
reduce without silently claiming lost checks were observed.

For reproduction use the compact/immediate control command above and add `--recovery-immediate`.
Use `--empty-queue` without priming to run the idle fixture, and compare to the same command
without telemetry. Recovery status and independent verification are out-of-band reads.


### Bounded online queue backfill lab

The local `migration-lab` fixture tests a synthetic serialized dual-write backfill: legacy queue
index remains authoritative, model-set rows are built in primary-key pages, and mutations update
both indexes in one transaction. The checkpoint is committed with each page. The fixture performs
a priority change, cancellation, requeue, insertions before and after the checkpoint, and a forced
rollback after the dual writes and after a page updates its checkpoint. At the end it compares all
entries of both indexes; that full comparison, failed attempts and fixture setup are outside the
meter. It is not a production migration.

| Jobs | Page size | Pages | Max page reads / writes | Total page reads / writes |
|---|---:|---:|---:|---:|
| 4,000 | 8 | 501 | 10 / 15 | 5,003 / 4,507 |
| 4,000 | 32 | 126 | 34 / 39 | 4,253 / 4,132 |
| 4,000 | 64 | 63 | 66 / 71 | 4,127 / 4,069 |
| 40,000 | 32 | 1,251 | 34 / 39 | 42,503 / 41,257 |
| 40,000, roughly 10% queued | 32 | 1,251 | 34 / 29 | 42,503 / 5,275 |

At page size 32 the five intervening mutations cost 12 reads and 27 writes combined; max writes
for one were seven. Rollback and final queue comparison passed. Schema build and initial seeding
are omitted; values are workerd cursor counts, not an account-wide estimate. The row count for
migration scales with the entire history scanned, not only queued jobs, and dual writes increase
ingress cost while migration runs. Model-set cardinality, stale group cleanup, all real mutation
paths, rollback after cutover, failure state, live interleaving and ledger migration remain open.

```sh
curl -X POST -H 'Content-Type: application/json' \
  --data '{"action":"migration-lab","name":"fresh-local-name","jobs":4000,"pageSize":32}' \
  http://127.0.0.1:18794/
```


### Bounded global candidate prefix

As another way to limit discovery reads, `--compare-global N` builds an additional covering index
on compact queue order, reads a single prefix of up to N entries, and filters the recorded model
sets in memory. It compares each model's first 32 entries with the existing indexed per-model query.
The prefix query fetches index data only: it excludes job joins, policy gates, matching, retries,
other cron work and comparison reads, so it is not a whole-cron budget or fill-rate test.

| Prefix size | Prefix reads | Models matching existing first 32 | Models with no entries in prefix |
|---|---:|---:|---:|
| 128 | 128 | 2 of 11 | 7 |
| 256 | 256 | 5 of 11 | 6 |
| 512 | 512 | 5 of 11 | 6 |
| 1,000 | 1,000 | 6 of 11 | 5 |

Each of the 11 model names had at least 32 entries in the baseline index, though not necessarily
an eligible route. The snapshot's head is clustered, so a fixed prefix can miss viable model
queues. Paging a shared frontier may restore eventual progress but changes ordering and needs a
separate fairness and admission design. Index construction wrote 4,016 rows, outside cron
measurement. In a local isolated table test, an insert cost one row without this secondary index
and two with it; deletion reported one in both. A six-job replay also showed identical claim
write counts with and without the extra index. Those cursor observations do not establish all
production lifecycle costs or justify deploying the index.

```sh
python bench/route-selection/load_replay.py /path/to/capture.csv /path/to/schema.csv \
  --now 1793326413031 --prime 2 --compact --compare-global 512
```

To repeat the isolated index write test, POST
`{"action":"global-index-cost","name":"fresh-local-name"}` to the replay server.


### One-shot setup cost on the captured queue

After two priming ticks, this private capture produced 4,015 queued compact rows and nine model
sets. The local compact queue build wrote 4,015 rows plus 20 group entries. Building replacement
queued/terminal partial indexes wrote 4,029 rows, and the five separate scheduler updates for
packed telemetry, routes, providers, failures and active leases wrote five more. The measured
setup sum is 8,069 writes, not a complete or current production migration estimate: the capture
omitted terminal history and route failures, and the replay had no active leases after priming.
Actual live state, telemetry initialization, concurrent operations, validation, rollback and a
separate read budget still need to be included. The one-shot setup runs outside tick measurement.

Building compact rows does not change queue priority or creation order: the fixed shared-prefix
results above were taken after the rebuild, and five models still had no candidates in the first
1,000 entries. Per-model group seeks solve that particular prefix issue only when all relevant
groups are enumerated; their unbounded group count remains a read-cap concern.


### Latest-catalog failure retention and stats

On `main` at `f965fb7a`, the local packed adapter exposes the same bounded rate-failure stats
shape and applies packed usage/failure retention. A 12-tick matrix spaced one day apart seeded four
synthetic preexisting failure cells, including entries older than retention. The packed and existing
coordinators matched all selections, retry authorizations and job/route/provider audit hashes.
Exposed failure stats and independent materialization of packed usage and failures matched; the
legacy control pruned 16 failure cells. Mean / max originating-cron reads were 370 / 471 for
the packed adapter versus 338.7 / 500 for the control; writes were 35.5 / 59 versus 114.5 / 170.
This is not a live-state migration test: actual historical failures were not in the capture.

Run with `--scenario matrix --ticks 12 --tick-ms 86400000 --seed-failure-fixture --audit
--failure-status`, adding the packed candidate flags and `--verify` for the candidate. Separate
audit/materialization and status reads are not charged to the tick results.


### Paused one-shot migration fixture

`--paused-migration-fixture` creates a local crashed bundle, applies a global pause, verifies
claims are blocked, and attempts the queue, packed-ledger, lease and recovery initialization
inside one SQLite transaction. A forced failure must leave both schema and audited job/route/
provider state unchanged. The subsequent successful transaction must preserve that audited state.
The fixture resumes only its local object and can replay subsequent ticks. Use
`--paused-control-fixture` for the same claim and pause without migration. Add
`--fixture-completes` to settle the claimed bundle while still paused after the migration.

On the captured state and current checkout at `f965fb7a`, the fixture migrated six outstanding
leases and two synthetic existing failure cells, reporting 8,058 setup writes. Twenty-four
subsequent mixed-result ticks matched the unmodified paused control's selections and audited state;
packed verification and failure status matched. The paused-completion variant also matched. The
fixture loads packed state explicitly around the local settlement; it does not demonstrate that
production RPC entry points, concurrent enqueues, actual external calls, pause expiry, cost
accounting, rollback after cutover or multiple worker versions are safe. Setup cost excludes the
pause, failed migration attempt, audit, resume and concurrent work; the private capture omitted
terminal history and real failure rows. The reported source revision is the local test checkout,
not a claim that production was updated. `--fixture-enqueues` adds one synthetic enqueue during
the pause: the migrated and legacy controls both accepted it and matched subsequent replay state.
It read 2,802 versus 2,793 rows, largely the existing per-purpose queued-count query, and wrote
11 versus 10 rows; these are out-of-band enqueue costs, not tick measurements. The migration
fixture bypasses the production row-budget accountant and is not suitable for deployment.
`--fixture-cancels` additionally cancels the locally enqueued job while paused; control and packed
runs agreed on cancellation and six subsequent mixed-result ticks.


### Fail-closed local adapters

The local replay rejects unrecognized leased-state and `job_models` read shapes instead of
silently consulting a stale legacy representation. This check exposed the unroutable-sentinel
rescue query, now handled against compact groups. The 12-day failure/retention and paused
enqueue/late-completion comparisons passed again. A separate `--fixture-enqueues
--fixture-unroutable` fixture creates a queued sentinel entry; both control and candidate rescued
and reindexed it on the next claim and matched six mixed-result ticks. Earlier results did not
independently prove sentinel rescue behavior. The server rejects non-loopback URL hosts, but the
client controls the Host header: this is not authentication or a security boundary. Bind this
unauthenticated local-only tool only to loopback and never deploy it.


### Packed SQLite row size stress

`packed_size_stress.py` estimates UTF-8 JSON sizes from the private capture, without printing rows.
The pre-prime capture's telemetry, route and provider columns total about 404 KB. Six synthetic
copies total about 2.51 MB, exceeding Cloudflare's documented 2 MB maximum for one SQLite row.
This excludes scheduler columns, failure counters, active leases and SQLite encoding; it is a
scale stress, not a forecast. The current all-in-one scheduler layout therefore needs a bounded
production representation.

A hypothetical 16-shard stable-hash partition had a largest telemetry shard of about 51 KB at
1x, 189 KB at 6x and 288 KB at 10x. Estimates use their full key, and usage uses route ID; a
previous prefix-only estimate hash concentrated pooled keys and its size figures are superseded.
This excludes route/provider/failure/lease rows and does
not prove any fixed shard count will remain below the limit under skew. Across 115 non-crashed
six-job bundles in the latest-catalog delayed replay, six routes touched an average of 5.47
distinct route-hash buckets out of 16, with a maximum of six. That is a row-touch model, not a
measured billed write count or an implemented partition.

```sh
python bench/route-selection/packed_size_stress.py /path/to/capture.csv /path/to/schema.csv \
  --factors 1 3 6 10 --shards 16
```


### Local sharded telemetry adapter

`--packed --packed-shards 8` or `16` partitions usage by route and estimates by full key into distinct
SQLite rows while keeping routes/providers/failures/leases packed as before. This is a local
experiment, not a production-ready format. Three 80-tick latest-catalog delayed-crash seeds at
90-call/15-bundle settings matched all 240 selections and independent packed-state checks:

| Layout | Mean / max reads | Mean / max writes | Mean writes for non-crashed six-job bundles |
|---|---:|---:|---:|
| Singleton telemetry | 1,168.6 / 1,724 | 19.6 / 50 | 27.8 |
| 8 telemetry shards | 1,185.4 / 1,744 | 23.1 / 56 | 32.9 |
| 16 telemetry shards | 1,201.3 / 1,762 | 23.8 / 58 | 34.5 |

A 16-shard 12-day mixed-result comparison also matched selections, audited state, packed
materialization and failure status with synthetic preexisting counters. A 24-tick same-day
accounting audit matched independently measured row writes on all ticks. An 8-shard object restart
at tick 12 matched all 24 selections and audit hashes, final packed estimate/usage/failure
fingerprints and lease registry. These tests do not prove arbitrary rollback, sharding skew,
concurrent RPC correctness or migration.

A packed-only failure event originally revealed a missing flush when no other SQL row changed.
The local transaction stages an accounting update in that case; the single-event fixture now
records one write and the packed counter matches materialization. A standalone sharded calibration
update wrote two rows, matching its accounting delta and the materialized estimate. The sharded update code adjusts
local scheduler accounting for its additional row writes in the same transaction. This adapter
still does not cover all production call sites or provide a production cutover.

The local workerd accepted a 2.5 MB test value even though Cloudflare documents a 2 MB row limit.
Do not infer production row-size safety from local acceptance. Fixed bucket counts still need
growth/skew controls, failure/route/lease size bounds, CPU measurements and production validation.
To reproduce, use the existing delayed replay command with `--packed --packed-shards 8` in place
of `--packed --packed-scheduler`; use `--accounting-audit` for out-of-meter accounting checks.

Across these three 80-tick delayed-call runs, the largest combined scheduler-column payload was
about 204 KB; max telemetry shards were about 85 KB with eight shards and 45 KB with sixteen.
`--size-status` takes these out-of-band observations and excludes SQLite
row encoding; it is not a future growth bound. A two-transaction local recovery fixture verified
that one expiry sweep records one check, addressing a CodeRabbit review finding.

The paused fixture accepts `--migration-shards 8` to initialize sharded telemetry in the same local
transaction. With six live leases and two synthetic failure cells, it reported 8,065 setup writes,
matched global/provider pause status at live and expired timestamps, and matched the old control
after a paused enqueue and late completion followed by 24 mixed-result ticks. This retains the
fixture limitations above, including bypassing production migration accounting and explicitly
loading packed state around the local RPC wrappers.

A paused local fixture also enqueues then directly promotes a queued job. The compact priority
trigger and the original index produced matching selections and job/route/provider audit digests
for six subsequent mixed-result ticks. A unit test checks trigger rollback. This does not design
production cutover of the existing priority trigger.

The local `--fixture-rollback-after 6` experiment reconstructs the legacy model index and ledger
tables while paused, then switches the replay back to legacy behavior. Rebuilding 3,993 queued
jobs cost 27,879 measured writes. Across 12 mixed ticks, selections, retry decisions and the
job, route and provider audit hashes matched the legacy control; independent fingerprints also
matched estimates, usage and failure counters immediately before and after reconstruction. The
figure excludes reads, failed transactions, pause operations, concurrent traffic and production
budget accounting. This laboratory switch is not a deployable rollback or a version gate.
To compare a rollback fixture against a matching legacy control, pass `--rollback-fixture` to
`compare_replays.py`; the normal end-of-run packed checks are unavailable after switching back,
so this mode requires the fixture's before/after telemetry and state checks instead.

The paused migration fixture can exercise the coordinator's inactive compact queue with
`--production-compact-fixture`, and its inactive packed provider ledger with the additional
`--production-provider-fixture`. Other packed state remains in the local adapter. Pass the matching
`--production-compact-fixture` or `--production-provider-fixture` flag to `compare_replays.py` to
require the intended authority and compare selections, retry decisions and audited state. The
fixture can retain the legacy jobs index and use `--restart-after` to test object recreation; it is
not a production migration or evidence for removing that index.

To exercise the coordinator's guarded queue/provider cutover instead of the adapter's migration,
use `--coordinator-cutover-fixture` with both production flags and `--fixture-age-ms 960000`.
Add `--coordinator-rollback-fixture` to reconstruct legacy queue and provider state before resuming.
The corresponding comparison flags require matching audited state and independently metered
accounting. These two-component fixtures do not migrate or roll back the remaining packed state.

Add `--production-failure-fixture` to include the coordinator's inactive failure authority in
the guarded cutover and rollback. The same option on `compare_replays.py` compares failure-state
fingerprints on every measured tick. `--seed-failure-fixture` adds synthetic failure history;
the available capture does not include production failure rows. This remains a local fixture,
not a safe production activation path.

With `--production-failure-fixture --coordinator-rollback-fixture`, the additional
`--production-failure-spill-fixture` forces two oversized synthetic failure events through the
ordered spill path and checks the reconstructed state and accounting before rollback.
`--production-failure-drain-fixture` seeds two drainable spill events and measures the hourly
recount and drain together; its read count includes the queued-job recount.
`--production-failure-singleton-fixture` additionally drains oversized spill events into a
standalone cell in two maintenance passes and verifies the resulting state and accounting.
