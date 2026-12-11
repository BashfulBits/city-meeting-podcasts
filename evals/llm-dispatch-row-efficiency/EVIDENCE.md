# LLM dispatch replay evidence — 2026-10-29

> **Historical record (2026-10-29), kept as written.** It predates the packed state that shipped in
> #2558. For current behaviour read [review/57](../../review/57-llm-dispatch-row-efficiency.md).
> Paths below are relative to the tree that `regenerate.py` rebuilds; see [README.md](README.md).

The owning development plan is [review/57](DESIGN_NOTES.md). This dated
evidence does not independently authorize implementation or deployment.

### Overlapping simulated calls (2026-10-29)

A follow-up used the same 10-minute policy with reproducible random 0–720 second response times,
one per job. It kept each bundle leased until its slowest result and included the later batched
completion cost with its originating cron. Across three 80-tick seeds with every ninth claimed
bundle interrupted, 85 ticks claimed six jobs and 155 claimed none: 149 hit the in-flight limit
and six were recovery-only. Of 27 checks, six recovered 36 jobs; six empty checks still claimed
six jobs. Mean / maximum were 268.5 / 1,589 reads and 10.0 / 26 writes per originating cron.

Three no-crash seeds recorded 27 empty checks and 91 six-job ticks, including nine checks that
proceeded to dispatch; mean / maximum were 298.0 / 1,716 reads and 10.5 / 26 writes. These
artificial uniform durations and crash frequency are not estimates of live workloads. Concurrent
completion RPCs can also cluster: a sampled 61-second window reached 39 writes across separate
invocations. A local checkout gate set to 20 active calls admitted a bundle when 18 were active,
reaching 24; the gate checks the current total rather than prospective bundle size. Investigate
this separately before relying on the configured threshold. Details and the reproducible command
are in the [replay README](LAB_NOTES.md).

### Local in-flight threshold 40 follow-up

With the same delayed-call replay and a local threshold of 40, three 80-tick, ten-minute-recovery
runs claimed 654 jobs on 109 ticks, versus 510 jobs on 85 ticks at threshold 20. Nine checks
recovered 54 jobs; 122 of 131 empty ticks hit the unchanged five-active-bundle limit. Only 30 jobs
were simultaneously in flight in this six-job workload, so this experiment did not exercise the
40-call threshold itself. Mean / maximum originating-cron costs were 368.6 / 1,716 reads and
12.7 / 26 writes. The sample's busiest 61-second window had 40 combined writes across invocations.
The no-crash comparison claimed 714 versus 546 jobs. Neither result proves production fill rates
or hard read/write bounds, and no production tuning changed. See the replay README for all four
intervals and limitations.

### Local active-bundle limit 15 follow-up

At the same local 40-call threshold, raising the bundle limit to 15 increased the three-seed,
240-tick ten-minute-recovery sample from 654 to 788 claims. There were 120 six-job ticks, 26
partial ticks and 94 empty ticks; 12 empty ticks recovered 72 jobs. Mean / maximum originating
cron costs were 669.7 / 1,920 reads and 15.2 / 26 writes. The current pre-bundle in-flight gate
admitted 42 calls despite a 40 threshold. Overlapping completions and claims produced up to 51
writes in one simulated 61-second window, excluding ingress and maintenance. The no-crash sample
reached 1,926 reads in one originating cron. These observations do not establish hard bounds or
forecast live throughput. Both limit changes are local only. See the replay README for all
intervals, complete distributions and caveats.

### Local threshold 90 and existing-coordinator control

With 15 active bundles and a 90-call local threshold, three 80-tick runs with long simulated
responses and an interrupted bundle every ninth claim gave 978 prototype claims on 122 six-job
ticks. Ten-minute checks requeued 87 jobs; three recovery-only ticks wrote 49 rows each. The
existing checkout coordinator, using eager recovery and its existing tables, claimed 1,015 jobs
on 129 six-job ticks. Mean / maximum originating-cron reads and writes were 1,110.9 / 1,745 and
18.7 / 49 for the prototype, versus 980.8 / 1,445 and 55.2 / 155 for the existing coordinator.
In no-crash controls, all 240 job/route selections matched, with 1,019 claims each. Sampled
61-second windows reached 75 combined candidate writes and 230 baseline writes across separate
invocations, excluding enqueue and maintenance. The peak simulated in-flight count was 78.
These are local simulations, not hard caps or proof of deployed behavior; see the replay README
for the full matrix, accounting method and limitations. No production tuning changed.

### Existing-claim controls for write improvements

On the 90-call, 15-bundle delayed replay, a control retained existing model-index candidate SQL,
ranking and immediate recovery while packing telemetry, route/provider/failure ledgers and the
active-lease registry. It matched all 240 baseline selections and averaged / peaked at 603.8 / 898
reads and 36.9 / 122 writes; the baseline was 980.8 / 1,445 and 55.2 / 155. It still exceeded
40 writes on 106 ticks because the original per-model index is retained.

A second control additionally used the compact queue, preserving ranking, admission and immediate
recovery while changing candidate-lookup SQL. It also matched all 240 baseline selections, at
1,188.6 / 1,744 reads and 19.6 / 50 writes; nine ticks exceeded 40 writes. One representative
50-write tick included recovery and six claims (37 writes), then completion (13). In an additional
80-tick crash replay, both controls matched the baseline's job, normalized route and provider
digests after every tick; independent packed-state checks passed. No-crash runs also matched all
240 selections. This is sample parity, not proof for untested paths or a production migration.
The [replay README](LAB_NOTES.md) records methods,
cost attribution and limitations.

# 2026-10-30: three-authority coordinator replay

The local workerd fixture exercised the actual compact queue, packed provider and packed failure
cutover and rollback against the captured queue shape, with four synthetic failure-history cells.
Across twelve mixed-result ticks, a mid-run drained rollback after tick six matched the legacy
control's selections, retry outcomes and job, route, provider and failure fingerprints on every
tick. The cutover and rollback failpoints left the audited state and schema unchanged.

The cutover of 4,021 queued jobs read 15,659 rows and wrote 4,053; failure pages and their
manifest accounted for two planned data writes. After six ticks, rollback of 4,012 queued jobs
read 19,697 rows and wrote 22,957, including 52 planned failure-reconstruction writes. The
coordinator's same-day accounting matched workerd's measured writes in both operations. This
excludes failed-attempt billing, unrelated account traffic and migration of remaining state.

The twelve synchronous mixed ticks averaged 607.1 reads and 96.3 writes for the candidate versus
459.8 reads and 120.8 writes for the legacy control; each claimed 72 jobs, including retries. This is a
small, deliberately failure-heavy run with rollback halfway through, not the delayed-call workload
or a production performance forecast. Source data, replay outputs and credentials remain private.

After adding the ordered failure-spill fallback, a repeat of the same twelve-tick replay again
matched all compared states and selections. It averaged 645.1 reads and 96.3 writes per tick,
including the mid-run rollback. The cutover read 15,661 rows and wrote 4,055; rollback read
19,703 and wrote 22,957. Both accounting totals matched workerd's meter.

A separate workerd fixture forced two oversized failure events into the spill table. They
reconstructed as a count of two with the correct last status and output maximum; the two
transactions used four writes in total, including their accounting rows, and read 139 rows.
Rollback after the fixture matched the pre-rollback audit and its write accounting. This tests
the fallback path but not bounded backlog recovery or a production rollout.

An hourly-maintenance fixture then drained two small spill events before forcing an oversized
event. The drain's planned page, manifest and spill changes were four writes; the full hourly
recount and drain used six writes and 4,221 reads, including the existing queue recount. Durable
accounting matched the meter and the effective failure state matched after rollback. At that
point an oversized head still blocked the ordered drain; the subsequent fixture below tests a fix.

A later fixture promoted an oversized head to a standalone failure row, then applied its next
event in a second maintenance pass. Both passes drained one spill event with two planned data
writes apiece. Together, the two full hourly recounts used 8,453 reads and six writes, including
the queue recounts and accounting. The final cell retained both events and rollback matched the
pre-rollback audit. This removes that particular head-of-line blocker; backlog scale, singleton
capacity and production deployment remain unproven.

With the singleton count moved into the manifest, the same two-pass singleton fixture used
8,451 reads and seven writes, including both queue recounts; the promotion now includes a
manifest write. The twelve-tick mixed replay again matched its legacy control and averaged
649.6 reads / 96.3 writes per tick. The local cutover used 15,663 reads / 4,057 writes and
rollback used 19,709 / 22,957; both write counters matched the meter. These figures retain the
same synthetic failure data and partial-rollout limitations described above.
