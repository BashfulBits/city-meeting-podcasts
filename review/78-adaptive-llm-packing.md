# review/78 — Adaptive LLM packing

**Status: L2, designed 2026-12-24, not built.** Related: [`review/58`](58-llm-pipeline-throughput-balance.md)
(slot time and deadlines), [`review/65`](65-locator-split-packet-design.md) and
[`review/68`](68-moments-split-packet-design.md) (split and merge), [`review/55`](55-adaptive-input-token-admission.md)
(input-size learning).

## 1. Goal

Return the most valid items per day across every LLM job type that packs work, on every route,
without hand-tuned sizes. In order:

1. No packet stays stuck: a packet that fails for a size-related reason is re-planned smaller.
2. If failures cost more throughput than smaller packets would, pack smaller.
3. If packets are smaller than they could be, pack larger.

Occasional timeouts are acceptable when the work is re-planned and completes.

## 2. What exists, and the gaps

| Mechanism | What it learns | Gap |
|---|---|---|
| Provider-catalog probe | What size a provider accepts | Not completion rate, time or items per day. A timeout is never a refusal (`limits.py` `reduction_observation`). |
| Worker learned input ceilings | Size refusals (7-day TTL) | Only refusals. |
| Worker ratio calibration and pack ceiling | Token ratios; largest admissible input | An upper limit, not a best size. Packers add static limits under it. |
| Route failover | Two timeouts exclude a route for the job | Retries the same packet. |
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

### 4.1 Split on failure (all lanes)

| Terminal result | Action |
|---|---|
| `unadmissible`, `timeout_recovery_exhausted`, output budget exhausted | split |
| Invalid or empty structured reply, after the existing retries | split (measure whether it helps) |
| Quota, rate limit, server error, request defect | unchanged retry rules; size is not the cause |

Halves are new recipes that name their parent; the parent is marked superseded and does not spend
their retry budget. Depth limit 3. A single item that still fails is parked and reported, never
dropped. Lanes without a split function add one and, where replies must be joined, a merge.

### 4.2 Packet ledger

One record per packet, written payload-free to `state/llm_packing/`, one object per run.

- At submit: lane, model pool, rung, item count, estimated input tokens, output reserve, recipe,
  parent recipe, split depth.
- At collect: result, terminal reason, attempts, route, input and output tokens, valid items,
  busy time, timeouts per route.

Worker change: `jobs:poll-batch` returns `response_timeout_routes` and a new per-job `busy_ms`,
written in the update that already touches the row, so it adds no row writes. Without it, a
timeout followed by a successful failover looks free.

### 4.3 Rungs

A rung is a pair (maximum items, maximum input tokens). Each lane has a ladder with steps of about
1.4x. Bounds:

- never above the Worker's pack ceiling or a route's provider limit;
- never above the lane's evaluated quality regime without a new evaluation (chapter titles were
  evaluated at 10 chapters or fewer);
- current constants are the starting rung.

The tuner chooses per (lane, model pool). About 80% of new work uses the best rung and 10% each the
neighbors, assigned by a hash of the work unit. Arms run at the same time, so a slow provider day
affects all of them alike.

**A work unit keeps its first rung until it completes or splits.** Packet shape is part of some
recipes, so re-packing pending or finished work would submit it again. Each lane must show that a
rung change does not do this before it is enabled.

### 4.4 Score

For each route that served a rung:

    calls/day = min(rpd, rpm * 1440, concurrency * 86400 / mean busy seconds, tpd / mean tokens)
    items/day = calls/day * mean valid items per packet

Failed attempts add requests, time and tokens, and no items. Shared account or provider limits cap
the routes that share them. The pool score is the sum over its routes. This finds whichever
resource binds without being told. With no backlog, the same ratio (cost per valid item) still
applies. If the Worker's row or request budget nears its stop, packet count is charged against it
too.

### 4.5 Moves

- Recent data counts more (half-life 3 days).
- Move one step when a neighbor scores at least 10% better with at least 50 packets on each.
- Fast step down: more than 30% size-related failures in the last 20 packets.
- Too few samples: keep the current rung. Low-volume lanes may stay at their defaults for good.

### 4.6 Per route

One packet may run on any route in its pool, so the packer sizes for the pool. The ledger also
shows each route's success by rung. A route that keeps failing a rung that others complete gets a
per-lane size limit, and the Worker skips it for larger packets, as it does for input ceilings.
The limit expires after 7 days so the route is tried again.

### 4.7 Failure of the tuner

A missing, stale or invalid rung table means today's constants. `CITYPODS_ADAPTIVE_PACKING=0`
disables it. Output caps stay fixed runaway guards and are not tuned.

## 5. Phases

Each ships and is useful alone.

1. **Split on failure** for every lane in §3. Release exhausted size-related markers for re-planning.
2. **Ledger**, with the Worker fields and a report: success rate, time and items by lane, route
   and size.
3. **Controlled sizes** on `judge:sibling` (most volume), all three rungs, no automatic moves.
   Answers whether smaller or larger wins and checks quality against current judging calibration.
4. **Tuner** for `judge:sibling`, then one lane at a time.
5. **Per-route limits** (§4.6), only if the ledger shows routes that differ.

## 6. Acceptance

- A packet that fails for a size-related reason is split or parked with a report; none is
  `exhausted` with no successor.
- A rung change resubmits no finished or pending work.
- For each enabled lane, valid items per day per unit of the binding resource is no worse than the
  fixed baseline, run alongside it for two weeks, with no quality regression.
- Adding a packing lane needs a registry entry, a split function and tests, with no tuner change.

## 7. Open questions

- Does reply size follow item count, per lane? (Phase 3.)
- Do bad-format replies fall with smaller packets? (Phases 1 and 2.)
- What quality measure gates each lane besides schema validity?
- Why NVIDIA slots look about a third busy in gateway logs while work is queued. If slots sit
  idle, claim pacing limits throughput more than packet size does.
