# review/53 — Judge stack: tags and moments, from shadow to authority

**Maturity: L3 (development-ready) · authored 2026-10-08 · build spec for review/49 phases P1 to
P5 and P7, plus a review/48 lane-repair extension (PR12).** P6 (route leagues) is outside this series; the configuration here is shaped so P6 can
rotate routes without schema changes.

Parent design: [review/49](49-judge-consensus-admission.md) (sections 2, 3a, 4, 4a, 4b, 4c, 7 and
the graduation rules). P0 is [review/50](50-p0-llm-verb-backlog-trend.md). An agent implementing
any PR here should not need to infer anything from review/49. If something is ambiguous or a live
result contradicts this document, stop and ask (AGENTS.md "Implementing from a breakout doc").

## End state (what "done" means for this series)

- **Tags and moments are both admitted by the judge stack.** A tag is visible if and only if the
  stack admitted it. A moment is published if and only if the stack admitted it and it is among the
  meeting's top K by the `choose` question, and it passes the existing deterministic safety and
  technical gates. `moments.mode` stays as the global kill switch.
- **No routine human approval.** The only human touch is the weekly blind audit (at most 12 items,
  about 10 minutes, review/49 section 4a). It is monitoring: a disagreement queues adjudication and,
  if repeated, a ticket; it never flips a decision and never re-approves a task.
- **The old flows are gone:** R5 pre-labeler lanes and the 12/90 human matrix, the weekly 80-item
  tag packet, the R5 benchmark, the tag tournament, the R6 judge panel, R6's human-calibrated
  admission threshold and the R6 moment review workflow. Their queued jobs are cancelled and their
  human labels archived (never read by policy).

## What "shadow" means here

Shadow is a **temporary, per-task phase with an exit condition**, not an operating mode. While a
task is in shadow, the judges score everything and the current gate still decides what is visible,
because nothing has yet shown the stack agrees with the adjudicator at least as often as the current
gate does. A task leaves shadow once, through a graduation PR (section "Graduation"), when (a) the
recent catalog has been judged and (b) the graduation comparison passes. After that the same lanes
are the authority; nothing re-enters shadow except a prompt or rubric change, which starts a new
calibration cell for that question only. The judge lanes are production lanes from the start and
are reserved accordingly.

**review/48 scope reconciliation, maintainer decision 2026-10-08:** this series owns graduation.
The legacy R5 mirrored-human-review promotion automation in
[review/48 §8.4](48-provider-catalog-reconciliation.md#84-slice-2b-paid-decisions-legacy-shadow-exit-superseded)
is superseded, avoiding new automation/storage access for the pre-labelers that PR11 retires.
Review/48 Slice 2b finishes with paid-route decisions. Its disabled-shadow build prerequisite
shipped in #2188 and supports PR11's lane retirement; it does not graduate the judge stack or
archive any review state. Graduation and archival remain this design's responsibility.

## Decisions this spec relies on (all recorded in review/49)

| Decision | Source |
|---|---|
| JEV is the anchor; Gemma 4 31B/26B is the bulk sibling; Nemotron 3 Super is the sibling for Google-produced entries; GLM 5.3 Flash and DeepSeek V4.1 Flash (NVIDIA) are adjudicators; independence is per entry | section 4c, approved 2026-10-08 |
| Judge at T1; escalate to T2 when JEV p is in [0.3, 0.7]; a 5% stratified sample at every tier | section 4b, approved 2026-09-30 |
| The tag rubric (specific project, contract, program or policy) | section 4b, maintainer 2026-09-30 |
| Relative graduation rules; nothing auto-merges; contested and unsure cases file tickets | review/49 graduation rules and governance |
| Existing human reviews are archived, never read by policy | section 4, 2026-09-29 |
| BeatAPI is one single-flight free window shared by JEV and the chat routes; chat routes are `tier: backup` and yield to JEV; calls go through `custom-beatapi` | section 7, PRs #2177 and #2181 |
| Capacity is sized for 800 meetings a day, like the other lanes | maintainer, 2026-10-08 |

## Measured facts used below

- JEV: `POST /v1/systemone`, body `{model, state, questions}`; types `noul`, `score` (non-empty
  `criteria`), `choice`. Plan for 58,000 total and 28,000 state-plus-largest estimated tokens;
  oversize answers `503 {"code":"processing_failed","retryable":true}`; 0.7 to 2.2 s; response
  `{answers: {<id>: {...}}, usage: {input_tokens, output_tokens}}`. Real responses:
  `evals/judge/results/2026-09-30-*-jev*.json`.
- BeatAPI account: about 1,440 successful calls a day at most, shared by JEV and the chat routes.
- Gemma 4 31B/26B on AI Studio: four pools of 14,400 RPD, 30 RPM, 16,000 TPM, ceiling 14,400; usable
  packet about 10,000 estimated input tokens.
- Context tiers: T0 about 241 tokens/item, T1 about 506, T2 about 2,140.
- Tags: 127,719 rule candidates and 934 legacy LLM candidates in storage; about 12 judged pairs per
  tag-eligible episode going forward (8.4 rule plus about 3 LLM).
- Ingress: `global_write_budget` 25,600 units a day, 13,186 reserved; a pinned job costs 4 units.
  `scripts/llm_capacity_plan.py --meetings 800 --consensus packed` projects 186 JEV, 370 sibling and
  192 adjudicator jobs and about 72,000 billed DO rows a day for all LLM lanes, using row costs
  measured before #1844 (today's are lower, so this is conservative).

## Capacity and reservations at 800 meetings a day

Assumptions are the calculator's: 800 meetings, 75% tag-eligible (600 episodes, 7,200 tag
subjects), 10% moments-eligible (80 meetings, 400 pull quotes), 10% contested. Two design choices
keep the sibling within budget: **only JEV escalates to T2** (the sibling stays at T1 except in the
all-tier sample), and **moment questions for one meeting share one packet**.

| Lane | Work per day at 800 meetings | Jobs/day | Reserved units (jobs x 4 x 1.2) | Daily cap (backfill headroom) |
|---|---|---|---|---|
| `judge:anchor` (JEV) | tags: 66 T1 + 72 T2 + 16 sample packets; moments: 20 packets (4 meetings each); +10% probes | about 190 | **920** | 1,400 jobs (5,600 units): the account limit, less a margin for the chat backups |
| `judge:sibling` (Gemma, Nemotron 3 Super) | tags T1: about 216 Gemma + 72 Nemotron; sample: about 93; moments: about 60 Nemotron (most moments are Gemini-produced) | about 450 to 500 | **2,400** | 2,000 jobs (8,000 units) |
| `judge:adjudicator` (GLM 5.3 Flash, DeepSeek V4.1 Flash) | contested about 760 items plus a 3% random calibration sample about 230, at up to 20 per packet; calculator figure kept as the conservative bound | 50 to 192 | **920** | 400 jobs (1,600 units) |
| **New total** | | | **4,240** | |

Released when the old flows retire (PR10 and PR11): `topic-tags:prelabeler` 1,860, `r6-judge` 650,
`tournament:tag` 310, `tournament:tag-judge` 620, total **3,440** reserved, plus large shared-only
daily allowances (pre-labeler shadow 9,600, `r6-judge` 16,000, benchmark 4,960, tournament 3,720).
Reserved total: 13,186 today, 17,426 during the series, **13,986 at the end** (of 25,600). DO rows
for the three judge lanes at the routine volume: about 25,000 a day at pre-#1844 row costs; all
lanes together about 77,000, under the 90,000 enqueue stop, and lower once the retired lanes stop.

**Measured, not trusted:** these are projections. P0's backlog trend (review/50) reports each
judge purpose's backlog from the first day, and PR3 extends `scripts/llm_capacity_plan.py` to model
judging per task (escalation share, sample, moments packing) so reservations are re-derived from
measured values. Whether to re-size one purpose or scale the whole 800-a-day plan is decided from
that data after the series, as agreed.

Backfill at the daily caps: tags about 2 days for JEV and about 3.5 for the sibling; moments
measured in the PR4 dry run.

## Judge pools: active and eligible

Each judge lane lists **active** models (dispatched) and **eligible** models (qualified to be
substituted, not dispatched). P6's league moves models between the two by config PR. Until P6, a
maintainer can swap them by hand.

| Lane | Active | Eligible, not active |
|---|---|---|
| `judge:anchor` | `typesafe/jev-1.13` | none |
| `judge:sibling` slot A | `google/gemma-4-31b-it`, `google/gemma-4-26b-a4b-it` (a pool: a new subject goes to the less-loaded one, see below) | none |
| `judge:sibling` slot B | `openrouter/nvidia/nemotron-3-super-120b-a12b:free` | `qwen/qwen3.8-27b` |
| `judge:adjudicator` | `zai/glm-5.3-flash`, `deepseek/deepseek-v4.1-flash` (NVIDIA leg only) | none yet |

Qwen3.8 as eligible-not-active fits slot B: it is a different family from Google, it has a quality
record (30/30 on the easy set), and its 200k-token daily cap makes it a poor primary but a good
substitute. Its cap is shared with `r6-judge` until PR10 retires that lane. Eligible models are
validated like active ones (family known, route exists, independence rules hold) so a swap cannot
introduce an invalid panel.

**Sibling choice by load (2026-10-16).** A slot is a pool, not a failover order. `sibling_candidates`
returns every active model of the first slot with one independent of the producer, and the runner
gives a new subject to the candidate with the fewest packets waiting at the Worker (read while
collecting, plus items assigned this pass) per unit of route capacity from the Worker's cheap
`?routes=1` view. The route view alone cannot see queue depth (both Gemma models showed full
capacity while 2,600 packets waited), so the backlog is counted from the ledger's pending markers.
A subject keeps the judge that already answered it or has a packet in flight: the ledger key
includes the model, so switching would ask a second judge the same question. The sibling
`max_outstanding_packets` limit applies to each judge model separately (the purpose's room is the sum),
because a total limit let a 2,800-packet Gemma 31B backlog stop every new packet reaching Gemma 26B;
the anchor's limit stays a total. The meeting-level
`choose` question uses the same rule over models independent of every producer in the meeting.
Gemma packets are capped at 8,500 estimated tokens (was 10,000): the Worker reserves estimate x its
1.4 input ratio plus about 1,900 forecast output, which must fit AI Studio's 14,400-token minute
budget, and 10,000 never could. Gemma 26B's judging quality is not yet measured; its judgments are
calibrated per judge and its disagreements go to the adjudicator.

## Cross-series order (maintainer goal, 2026-10-09)

1. review/48 Slice 5 contract (#2208, merged); its implementation (#2209) runs in parallel.
2. This series PR1 and PR2, with review/51 P2 in parallel.
3. PR3 and PR4 (shadow on).
4. review/51 P3: JEV shadow for remedy claims, through PR1 to PR3's dispatch integration.
5. PR5 to PR12 alongside review/51 P4 and P5.

Merge one PR at a time: review/48 Slice 5 and PR1 both edit `coordinator.js` and `index.js`, and
every series edits CHANGELOG, ARCHITECTURE and review/11. After each PR here the maintainer is asked
to complete any applicable parallel work in this list before the next one starts.

## The PR series

```text
PR1 Worker api_shape (systemone), request_path, oversize rule, yields_to
 |
PR2 Config: JEV route, yields_to, judge lanes + reservations, llm_families, pools
 |
PR3 Python judging package; JudgeStage for tags AND moments (shadow); judge.yml; capacity model
 |
PR4 Enable shadow for tags and moments; 3-day observation; dry-run and acceptance recorded
 |
PR5 Adjudication + calibration sample + quote check + stability probes          (review/49 P2)
 |
PR6 Probe set (gold.json) + weekly blind audit                                  (review/49 P5)
 |
PR7 Calibration report and threshold proposal (per task, per question)
 |---------------------------------------------.
PR8 Tags graduation: display = admitted          PR9 Moments graduation: admission = stack + top-K
 |                                              |
PR10 Retire R6 judge, R6 human calibration,      PR11 Retire R5 pre-labelers, tag packet,
     r6-moment-review; cancel queued jobs;            benchmark, tournament; cancel queued jobs;
     archive labels; release reservations             archive labels; release reservations
                         \                     /
                          PR12 League-governed lane repair (review/48 §8.6 extension)
```

PR1 and PR3 can be built in parallel. PR8 and PR9 are independent of each other, and each needs
PR7. PR12 needs PR8, PR9 and review/48's Slice 3b (#2193) merged. PR10 needs PR9 and PR11 needs PR8, so neither task loses its gate before the replacement holds
authority. PR8 and PR9 are merged by the maintainer; each carries its graduation evidence.

### PR1 — Worker: a second API shape

**Implemented** on `feat/review-53-pr1-systemone-transport` (2026-10-09). The field is named
`api_shape`, not `transport`: the Python route model already uses `transport` for direct versus
Worker dispatch.

Route field `api_shape` (`"chat"` default, or `"systemone"`) and optional `request_path` (replaces
the provider's `chat_path` and `ai_gateway_chat_path` for that route), validated in
`scripts/compile_llm_limits.py` and carried in `_WORKER_ROUTE_FIELDS`. A non-chat route compiles
with no `direct` transport, so Python never sends it a chat completion. New
`workers/llm-dispatch-v2/src/api_shapes.js`, keyed by shape name, never by provider; `gateway.js`
builds requests and `index.js` checks replies through `apiShapeFor(route)`:

| Function | `chat` (existing functions, unchanged) | `systemone` |
|---|---|---|
| `buildRequest` | `upstreamRequestForRoute` | `{model: route.upstream_model, state, questions}` from `payload.systemone`; no `max_tokens`, `response_format` or reasoning controls |
| `emptyCompletion` | `upstreamEmptyCompletion` | 2xx without an `answers` object, or with `error` |
| `replyProblem` | `structuredReplyProblem` for structured payloads | `structured_output_empty` when more than 10% of question ids have no answer |
| `observedTokens` | `usage.prompt_tokens` / `completion_tokens` | `usage.input_tokens` / `output_tokens` |
| `lengthTruncated` | `finish_reason === "length"` | false |

`classify.js`: on a `systemone` route, `503` with `code: "processing_failed"` is `request_defect`
(rule `systemone-oversize-503`) when the job's scaled input estimate is at least 85% of the route's
`hard_input_ceiling`, otherwise `upstream_capacity` (`systemone-processing-503`). `index.js` makes
a 5xx classified `request_defect` a `terminal_error`, so the oversize job ends and the producer
re-packs it, instead of the 5xx budget resending a request that cannot fit.

**`yields_to`** (route field, list of route ids, compile-validated to exist and not be the route
itself). In the claim loop (`coordinator.js`), a yielding route is skipped while any named route's
logical model has a row in `job_models`: `SELECT 1 FROM job_models WHERE model = ? LIMIT 1`, cached
per claim. That is one indexed single-row read per named model per claim, which fits review/47's
row-read budget. Skips are counted as `rejections.route_yield` in the claim diagnostics.

**Slice 3a interaction (review/48 §8.5, #2191).** `yields_to` and `tier: backup` are ordering
terms only. They must never enter `routesEligibleFor` or the structural fit used by the rescue pass
(`_reconcileUnroutableJobs`, terminal reasons `unadmissible` and `route_retired`): a job whose only
routes are yielding BeatAPI chat routes (today `deepseek/deepseek-v4-pro` and both GPT pools) is
temporarily held while JEV has work, exactly like a pause, and is never failed as structural.

Tests (`test/api_shapes.test.js`, a `yields_to` claim test in `test/dispatch.test.js`, compiler
tests in `tests/test_compile_llm_limits.py`): the chat shape is the existing functions; `systemone`
request shape, reply checks, usage and the 10% missing-answer threshold; `request_path` through
`custom-beatapi` and directly; the oversize rule both ways, and a terminal outcome only for the
oversize case; a yielding chat job held (still `queued`) while JEV work is queued, then claimed on
its yielding route; compile validation of all three fields and the Worker-only transport. Each new
Worker test was shown to fail with its feature removed. All 415 existing and new Worker tests pass.

### PR2 — Configuration

**Implemented** on `feat/review-53-pr2-judge-config` (2026-10-09). Two deviations from the text
below, both deliberate: (1) the judge lanes register with `reserved_write_units: 0`; the
reservations in the capacity table move to PR4, because a lane nothing dispatches to must not take
headroom from the others (`tests/test_llm_lanes.py` enforces this through
`PENDING_DISPATCH_PURPOSES`). The daily caps and run caps are as specified. (2) Slots are named
`google` and `non_google`. The weekly live gateway contract probe also skips Worker-only routes.

`config/provider_limits.yml`:

```yaml
  - route_id: beatapi_jev_1_13_free
    model: beatapi/jev-1.13
    model_key: typesafe/jev-1.13
    provider: beatapi
    upstream_model: jev-1.13-free
    api_shape: systemone
    request_path: /systemone
    input_context_limit: 64000
    output_context_limit: 4096       # reservation only; JEV output is small
    hard_input_ceiling: 58000
    account_id: primary
    rpm: 1
    rpd: 1400
    concurrency: 1
    free: true
    input_per_token: 0.0
    output_per_token: 0.0
    upstream_429_default: own_rpm
    retry_after_trustworthy: true
```

and `yields_to: [beatapi_jev_1_13_free]` on the five BeatAPI chat routes. Add the `custom-beatapi`
`/systemone` path to the recorded gateway registrations test.

**Keep chat-only tooling away from the first non-chat route** (added 2026-10-09 after reviewing
open PRs #2215 and #2218). Each of these would otherwise send JEV a chat completion, spending the
shared BeatAPI window, or report it as permanently pending:
- review/48 Slice 5's context scan (`citypods/provider_catalog/reconcile.py:plan_context_scan`):
  include only routes whose `api_shape` is `chat` (absent). Slice 5 already defers BeatAPI as an
  unknown quota scope and never counts `systemone` usage as chat capacity, so this removes a
  permanent "deferred" line, not a hazard.
- The provider-catalog reconciler's health check of configured routes (the chat canary in
  `citypods/provider_catalog/probe.py`): skip non-chat routes; JEV's health is visible from its own
  judge-lane telemetry.
- `citypods/llm_rate_probe.py`'s route catalog: skip non-chat routes.
Each gets a regression test with a `systemone` route in the fixture catalog.

`config/site_config.yml`: lanes `judge:anchor`, `judge:sibling`, `judge:adjudicator` with the
reservations and caps in the capacity table, `dispatch_shape: per_model`, telemetry
`{producer: judge, unit: episode, completion: consumed, scope: retained_catalog}`, and
`active`/`eligible` lists (a lane's `models` = active; new key `eligible_models`, compiled and
validated but never dispatched). A `slots:` sub-key on `judge:sibling` names slot A and slot B.
Judge lanes declare **no `backup_models`** (compile-time check): a judge's identity is part of
every judgment and calibration cell, so the Slice 3a rescue must not silently move a judge packet
to another model. A judge job whose route disappears fails as typed structural and is re-planned by
PR3's recovery hook instead.
Top-level `llm_families:` maps every model in every lane (active and eligible) to a family: `google`
(Gemini, Gemma), `deepseek`, `zai`, `moonshot`, `stepfun`, `nvidia` (Nemotron), `qwen`, `tencent`,
`typesafe` (JEV), `unverified-beatapi-gpt`. A `judging:` block:

```yaml
judging:
  tasks:
    tag:    {mode: shadow}       # shadow | authority; PR8 flips to authority
    moment: {mode: shadow, top_k: 3}   # PR9 flips to authority
  all_tiers_sample_rate: 0.05
  calibration_sample_rate: 0.03  # random non-contested subjects sent to the adjudicator (PR5)
  stability_sample_rate: 0.02    # re-asked shuffled and paraphrased (PR5)
  backfill_order: recent_first
  enabled: false                 # PR4 sets true
```

### PR3 — Judging package, stage and workflow

**Implemented** on `feat/review-53-pr3-judging` (2026-10-09), stacked on PR2. Deviations from the
text below, all deliberate:
- **Judgments live in their own record block, not on candidates** (found while fixing the
  CodeRabbit CLI review, 2026-10-09). `Episode.judging` = `{"subjects": {subject_id: {"task",
  "judgments", "pending", "unbuildable"}}}` is an artifact block owned only by the `judge` lane
  (`records.py` `_LANE_OWNED_BLOCKS`). Writing into the `tags`/`llm_tag_candidates`/`moments`
  blocks would have made two lanes owners of one block (concurrent pushes overwrite each other),
  and the tag lane rebuilds its candidate lists when it re-tags, which would drop judgments. An
  unregistered lane would also have owned every block. Candidates are now byte-for-byte unchanged.
- **One pass across sources, record-backed.** `judge` is a source-scoped stage
  (`_SOURCE_STAGE_NAMES`), not run once per episode in the global queue. Since the capped PR4 dry
  run (2026-10-10), where judging source by source let the alphabetically first sources spend the
  whole run's caps, it runs once over every source's retained episodes
  (`run_judge_across_sources`). Planning is newest first across the catalog, bounded by the run
  caps, and packets span sources. The lanes' run caps live on `StageContext`, shared and locked.
  The lane reads records without provider scrapes (`_RECORD_BACKED_LANES`), skips the ASR model
  preload and has its own window (`judge_run_time_budget_minutes`, 120 = its cron interval; 102 minutes at
  the 0.85 safety factor, measured from before the state restore).
- **Tag subjects come only from the canonical ledger** `Episode.llm_tag_candidates` (rule and LLM
  rows; `Episode.tags` is the projection derived from it), skipping `historical` rows and
  de-duplicated by subject id. **Producer identities are normalized** before the family lookup:
  stored forms include the backend prefix (`litellm:gemini/...`) and route aliases. A producer with
  no family is `unknown` and gets no sibling or adjudicator (judged by JEV only and counted as
  `unknown_producer_family`), so it is never paired with a judge of possibly the same family.
  (CodeRabbit CLI review, fourth pass, 2026-10-09.)
- **Pending pointers instead of packet manifests.** A stage reads answers by recipe hash
  (`llm_deferred.look_up_deferred`), so each subject records, in its `pending` list, the recipe
  that will answer each of its questions. Packets can therefore span the city's episodes (JEV packs
  about 110 T1 items; per-episode packing would need about 1,200 JEV calls a day at 800 meetings)
  without a separate manifest, and a lost or structurally blocked recipe simply drops the pointer
  and re-plans the question for the current judges (the Slice 3a rebatch branch).
- **One sibling contract**, `judge-answers-v1` (`{answers: [{id, verdict, level, choice, reason}]}`),
  instead of four, so a sibling packet can mix a meeting's validate, gate, grade and choose items.
- **Task name `judge`** for `InferenceJob`; a JEV job carries `inputs.systemone` and the Python
  dispatch payload forwards it unchanged (`citypods/compute/llm.py`; a direct call raises).
- **Dry run** is `CITYPODS_JUDGE_DRY_RUN=1` (the workflow's `dry_run` input): plan and pack, count
  packets, items and estimated tokens, submit nothing; it runs even while `judging.enabled` is false.
- **Dirtiness from judgments, not an input fingerprint** (CodeRabbit CLI review, 2026-10-09):
  `stage_is_dirty` sends the judge stage to `judge_episode_dirty`, which is true exactly while an
  answer is pending or a judgment is missing, read from stored judgments with no transcript read.
  A completion marker would have stopped the stage after one visit and stranded every in-flight
  answer; always-dirty would re-read every candidate episode's transcript every two hours. Episodes
  without a transcript are never dirty; each task declares the tiers its evidence can build.
- The report CLI is `python -m citypods.judging.report --state-dir state`; the capacity model is
  `python scripts/llm_capacity_plan.py --judging` (`judging_demand`), which reproduces the
  reservation table (191 anchor and 473 sibling packets a day at 800 meetings).

**Registry** (`citypods/judging/tasks.py`): `QuestionSpec(id, kind, instruction, levels,
prompt_version)`, `Subject(task, subject_id, episode_uid, group, producer_model, payload)`,
`Evidence(tier, text, digest)`, `TaskSpec(name, questions, subjects, evidence, first_tier,
escalation, consensus_policy, selection_policy, top_k)`; `register`, `task`, `registered`.
Registration rejects duplicate names or question ids, a `grade` without levels, and a `choose` in
an `all_admitted` task. `evidence` returns None when a tier cannot be built; that subject is not
judged at that tier.

**Tag task** (`tag_task.py`): subjects from `Episode.tags` (rule) and `Episode.llm_tag_candidates`
(LLM), episode- and chapter-scope; question `supported` (validate) with the section 4b rubric plus
the tag definition from `config/taxonomy.yml`; T0 matched spans, T1 plus or minus 45 s capped at 400
words, T2 the T1 passage followed by chapter context, together capped at 1,800 words (episode scope:
the T1 passage followed by context around the first evidence
`t`); `first_tier="T1"`, `escalation=("T2", 0.3, 0.7)` applied to JEV only;
`selection_policy="all_admitted"`.

**Moment task** (`moment_task.py`, scheduled from PR4): subjects from
`Episode.moment_pullquote_candidates` that pass the deterministic verbatim-and-timing check;
questions `supported` (validate: the quote says what its reason claims), `publishable` (gate: PII,
mocking or embarrassing a person, procedural; any judge above the flag level holds the subject),
`usefulness` (grade, the tie-break; since 2026-12-23, prompt version 2, it asks how
attention-grabbing and self-explanatory the quote is, on four levels written from the maintainer's
own ranking: on 215 hand-scored quotes Spearman 0.45 for Gemini and 0.38 for Perplexity, against
0.10 and 0.17 for the earlier "how useful" wording), `best` (choose among the
meeting's survivors, asked in two shuffled orders; an order flip is contested); evidence: the quote
plus 60 s either side at T1, plus the agenda item at T2; `group` = meeting uid;
`selection_policy="top_k_per_group"`, `top_k` from the new `judging.tasks.moment.top_k` (default
3; there is no existing per-meeting limit to reuse). The existing `quote_safety_gate` and `technical_video_gate` stay in front of any
judging and in front of publication.

**Families and independence** (`families.py`): `family_of(model)` raises for an unknown model.
Sibling per subject: slot A unless the producer family is `google`, then slot B. Adjudicator per
subject: the first active adjudicator whose family differs from the producer and from the sibling
that scored it. Rule candidates have family `rule`.

**Judgment record** (`ledger.py`), appended to the subject's `judgments` list in the episode's
own `judging` record block (see the PR3 deviations: not on the candidate):

```python
@dataclass(frozen=True)
class Judgment:
    schema: Literal[1]
    task: str
    subject_id: str
    question_id: str
    kind: Literal["validate", "gate", "grade", "choose"]
    judge_model: str
    judge_route: str
    judge_role: Literal["anchor", "sibling", "adjudicator", "audit"]
    prompt_version: str
    context_tier: Literal["T0", "T1", "T2", "T3"]
    evidence_digest: str
    value: float | int | str | bool
    probabilities: Mapping[str, float] | None
    confidence: float | None
    reason: str | None            # chat judges and adjudicators: quoted evidence, <= 300 chars
    quote_valid: bool | None      # PR5 deterministic check; None for JEV
    packet_id: str
    sample: Literal["routine", "escalation", "all_tiers", "calibration", "stability", "probe"]
    judged_at: str
```

`subject_id` = `"subj-" + sha256(json(task, episode_uid, chapter_id, subject key, source_kind,
producer_model, rule_version, sorted evidence))[:24]` (`subjects.py`). It must not use the existing
`candidate_id`, which changes when the pre-labeler runs. Dedup key: `(subject_id, question_id,
judge_model, prompt_version, context_tier, evidence_digest)`. Rows are never modified or deleted;
failed, malformed, deferred or oversize calls write no row.

**Backends** (`backends.py`): `JevBackend` compiles `validate`/`gate` to `noul`, `grade` to `score`,
`choose` to `choice`; tag evidence goes in the question text, a moment meeting's evidence in the
shared `state`; ids `<subject_id>:<question_id>`. `ChatJudgeBackend` uses contracts
`judge-validate-v1`, `judge-gate-v1`, `judge-grade-v1`, `judge-choose-v1` registered through
`citypods/compute/structured.py`, each with an `id` and a short `reason`. A missing answer produces
no row and an `answer_missing` count.

**Packing** (`packing.py`): greedy, deterministic, recent-first by `Episode.published`; never splits
an item or truncates evidence; an item over the ceiling alone is counted `payload-too-large` (the
existing blocked outcome) and skipped. Ceilings: JEV 58,000 total and 28,000 state-plus-largest, 60
questions, **measured as the producer estimates the job** (chars/4 of the serialized `systemone`
request, not of each item's text) and scaled by the Worker's learned input ratio for the route with a
5% margin (1.25 when the ratio cannot be read), because the Worker compares exactly that figure with
the route's `hard_input_ceiling` (decided 2026-10-15, see the PR4 acceptance record); Gemma 10,000 tokens, 25 items; Nemotron 3 Super 24,000 tokens, 25 items; adjudicators
20 questions and their route ceiling. Moment questions for one meeting stay in one packet when
they fit. A meeting too large for the judge is split, not skipped (decided 2026-10-10 after the PR4
dry run, where every meeting over 7 candidates lost its sibling and over 19 lost both judges): its
two `choose` items stay together, since each lists every option in its own text, and each
candidate's items stay together (`units_split` counts it).

**Stage** `JudgeStage` (`citypods/stages.py`, an `LLMProducerStage`, name `judge`) in
`LANE_STAGES["judge"]` only. Per episode and enabled task: build subjects and due evidence, choose
judges per subject, pack, submit with the purpose's pinned policy, parse and append; schedule JEV
escalation and the all-tier sample; persist through the existing record write path under the normal
`stop()` budget. In `shadow` mode the stage writes judgments only. In `authority` mode it also
writes the task's decision (PR8, PR9).

**Structural recovery (Slice 3a).** Each judge job carries the standard recovery context
(`llm_deferred.recovery_context`, input identity = packet digest) and an output reservation within
the route's `output_context_limit` (JEV: 1,024 against 4,096), so the fit check matches what the
Worker admits. The judge recipe identity includes the judge model, tier and prompt version. On a
`structural_blocked` marker with `await_eligible_generation_or_rebatch` for a judge packet, the stage
takes the **rebatch** branch, never the same-recipe resubmission: it writes no judgment, leaves the
marker as the audit record, and lets the packet's subjects re-enter the next run, re-packed for the
current active judges (which, after a PR12 promotion, is a different model and therefore a new
recipe that does not collide with the blocked marker). A test covers a judge route retired with
queued packets: no row written, subjects re-planned once, no unchanged-recipe resubmission.

**Workflow** `.github/workflows/judge.yml`: `python -m citypods.cli enrich --lane judge` every two
hours, concurrency group `judge`, secrets and state sync as `tag.yml`, a `dry_run` dispatch input.

**Capacity model**: `scripts/llm_capacity_plan.py` gains per-task judging inputs (escalation share,
sample rates, moment packing) so the reservation table above is reproducible.

**Report**: `python -m citypods.judging.report`: judgments per day by judge, task and tier;
anchor-versus-sibling agreement by tier; escalation rate; backfill progress for the last 90 days.

### PR4 — Shadow on, observed

**Prepared** on `feat/review-53-pr4-shadow-on` (2026-10-09), stacked on PR3: `judging.enabled: true`,
reservations anchor 920 and sibling 2,400 (reserved total 16,506 of 25,600). The adjudicator's 920
moves to PR5, when adjudication first dispatches, under the same "no reservation without a
producer" rule. Not to merge until the dry run below has run on production state after PR3 merges.

Set `judging.enabled: true` with both tasks in `shadow`, set the anchor and sibling reservations
(920 and 2,400 units) and remove those two lanes from `PENDING_DISPATCH_PURPOSES` in
`tests/test_llm_lanes.py`; `judge:adjudicator` stays pending at 0 until PR5. Acceptance, recorded in this document:
a dry run within every ceiling; then three days with judgments appended for both tasks and both
judges every day; zero change to `display`, `admission` or moment publication (before/after
comparison of sampled records); no JEV `request_defect` except genuine oversize; BeatAPI chat
routes admitted only while no JEV job was queued; DO rows under the enqueue stop each day.

**Acceptance, first pass (2026-10-15): not accepted.** The dated measurements, the per-criterion
table and the root cause of each finding are in
[`evidence/2026-10-15-judge-pr4-first-pass.md`](evidence/2026-10-15-judge-pr4-first-pass.md). In
short: the 2026-10-13 failure was the Durable Object's daily read allowance spent by an evaluation
polling the Worker's detailed snapshot (not the judge); about 45 anchor packets a run were failed by
the Worker because packets were sized by item text rather than by the request (fixed in the PR that
carries this record, which also bounds the judge's share of the Worker queue and preflights the judge
lanes); request-size admission, the per-task and per-judge counts, the display before/after
comparison, the chat-route yield check and the read-allowance check remain open.

**Remaining to accept PR4** (evidence gate, after the sizing and metering changes are deployed): three
consecutive days with the budget monitor reporting zero `job_unroutable` and
`input_over_route_ceiling` for `judge:anchor`, the judge's `errored` and `replanned` near zero outside
genuine cancellations, the Worker's queued count not rising day over day, a per-task, per-judge
judgment count each day, the before/after display comparison, and the Durable Object rows read under 2
million on every one of those days.

**PR4 accepted with exceptions (2026-10-18, maintainer decision).** Accepted before the three days
elapsed. Evidence at acceptance (monitoring 2026-10-17 08:34 to 23:47 UTC): the Worker's queued count
fell every report (8,009 to 7,476); `outstanding:judge:sibling` fell from 2,823 to 2,384 once Gemma 4
26B (under 40% usable replies, removed in PR #2476) was dropped from the lane; no JEV `job_unroutable`
or `input_over_route_ceiling` in the day's failures; `active_bundle_limit` stopped rising after PR
#2475; no NVIDIA `upstream_capacity` 429s. **Exceptions:** fewer than three observed days; `replanned`
is not near zero (3,458 and 3,702 in the last two collecting runs, stranded packets being re-planned
after the sizing fixes); the display before/after comparison and a per-task, per-judge count were not
produced. These are tracked against the next observation, not waived. Details:
[the acceptance record](evidence/2026-10-18-judge-pr4-acceptance.md).


### PR5 — Adjudication, calibration sample, quote check, stability (review/49 P2)

- **Adjudication.** A subject is contested when anchor and sibling disagree at p = 0.5, or JEV p is
  in the escalation band at its highest judged tier, or (moments) the `choose` winner flips with
  order. Contested subjects plus a 3% random calibration sample of uncontested ones go to the
  per-subject adjudicator with the largest tier, and a disprove-me instruction that must quote the
  evidence. Lane `judge:adjudicator`; this PR sets its 920-unit reservation and removes it from
  `PENDING_DISPATCH_PURPOSES`.
- **Quote check** (deterministic): the `reason` quote of a chat judge or adjudicator must occur
  verbatim (whitespace-normalised) in the evidence it was sent; otherwise `quote_valid: false`, and
  the judgment counts as unsupported in every statistic.
- **Stability**: 2% of subjects re-asked with shuffled question order and a paraphrased instruction
  (`sample: "stability"`); flips are recorded per judge.
- No decisions yet; data only.

**As built (2026-10-15).** `citypods/judging/adjudication.py` selects what is due from stored
judgments alone (so the stage's dirtiness check needs no transcript); `quotes.py` is the quote check;
`AdjudicatorBackend` (`backends.py`) asks the question with a disprove-me system prompt and never
shows earlier answers, so a contested item and a sampled one read the same.
- **Contested** (per subject-question): the anchor's final reading against the sibling's disagrees at
  p = 0.5 (`validate`, `gate`), differs by more than one level (`grade`), or the anchor's final
  probability is in the escalation band. The anchor's *final* reading means its highest judged tier:
  while its first-tier probability is in the band and the escalation tier has not landed, the
  question waits (unless that evidence was recorded unbuildable), so the adjudicator is not spent on a
  question the anchor may still settle. A meeting's `choose` question is contested when the anchor's
  winner flips with the option order or differs from the sibling's; the adjudicator then answers both
  orders. Only supported votes count (see the quote check).
- **Calibration sample**: `judging.calibration_sample_rate` (3%) of the uncontested, fully compared
  subject-questions, chosen by hash of `<subject>:<question>:calibration`.
- **Adjudicator**: the first `judge:adjudicator` model whose family differs from the producer's and
  the sibling's (`adjudicator_for`; for a meeting, from every producer in it), at the largest tier the
  task's evidence builder can produce, packets of up to 20 questions and 60,000 estimated tokens.
  `judging.adjudication.enabled` is the switch; `max_outstanding_packets.adjudicator` bounds its
  queue share; the lane's reservation is 920 units and it left `PENDING_DISPATCH_PURPOSES`.
- **Quote check**: a chat judge's or adjudicator's `reason` must carry direct evidence: a passage
  of at least three words that occurs in the evidence it was sent. Presentation does not matter
  (changed 2026-10-19; the first rule required straight double quotes and exact case, and 89% of the
  first 1,844 answers failed it, 97% of those had no double-quoted passage): matching is NFKC, case-,
  punctuation- and whitespace-insensitive; the passage may be in double, curly, guillemet, single
  or backtick quotes; a double-style quote that is not in the evidence sinks the reason, while a
  single-quoted or backticked one only ever supports it; with no usable quote, five consecutive
  copied words are accepted; `...` or an ellipsis splits a quote into parts that each must occur.
  The reply contract asks for `reason` (`judge-answers-v2`, required; v1 still parses every reply):
  with it optional the judge left it out of 53% of its answers. The evidence is rebuilt from the
  transcript when the answer is collected and
  must carry the digest the question was asked with. The row is stored with `quote_valid`; false
  rows are kept (the ledger is append-only) and ignored as votes. An answer whose transcript cannot
  be read now, or past `quote_check_reads` (400 transcripts) a pass, keeps its marker and is
  recorded on a later pass. JEV answers are numbers and are not quote-checked.
- **CDN read follow-up (2026-11-07, implementation under review).** On B2-backed judge runs,
  transcript bytes are fetched from the configured public URL through the guarded HTTP session
  before falling back to the authenticated B2 read on HTTP/network failure or a provider-key hash
  mismatch. If the rebuilt evidence digest still differs, quote checking retries directly from B2
  before marking the answer unsupported. Per-pass counts record Cloudflare HIT/MISS/other status,
  bytes and elapsed time, B2 fallback bytes, and run-local parsed-text cache hits/misses plus an
  estimated peak retained size. The estimate walks parsed structures, excludes shared taxonomy
  definitions and conservatively counts repeated references; it is not process RSS. The 400-read
  cap remains unchanged until production measurements establish a safe higher value. A 23-object
  public VTT preflight found a 1.05 MB median, 2.02 MB p95 and 3.45 MB maximum estimated parsed
  cache value; all 23 initial requests were CDN `MISS`, and all 23 repeat requests were `HIT`. The
  sample is a prior chapter-locator holdout set, not a judge-run workload or RSS measurement; see
  [the dated evidence note](evidence/judge-cdn-transcript-cache-2026-11-07.md).
- The run-local parsed-transcript cache retains up to eight episode snapshots in memory and spills
  evicted snapshots to a private temporary SQLite file. It removes the file when the pass ends,
  retains failed-read and origin-refresh semantics, and reports spill and rehydration counters.
  The configured 2,000-episode quote-check read budget is unchanged; cache measurements do not
  establish a safe larger budget until observed in a normal run.
- **Stability probe**: `judging.stability_sample_rate` (2%) of subjects, once the first-tier routine
  answer is recorded, are asked again by the same judge with `order "_s"`, `sample "stability"`: the
  evidence first and the question reworded after it. The report counts flips per judge.
- **Report** (`python -m citypods.judging.report`): quote validity per chat judge, adjudications per
  task, sample and question, and stability pairs and flips per judge.

### PR6 — Probe set and weekly blind audit (review/49 P5)

- `evals/judge/<task>/gold.json`: plain list of human-verified items, empty at start; probes are
  mixed invisibly into normal packets (`sample: "probe"`); reported per judge, non-gating until a
  task has about 20 items.
- Weekly audit issue created with `gh issue create` from a workflow: at most 12 items selected by
  expected information (judge/adjudicator disagreement, items near a threshold, the newest or
  noisiest judge) plus about 2 random; one binary claim per item framed to disprove; text first;
  moment audio as a link to the meeting page at `#t=`; verdicts hidden until answered; choices
  Supported / Not supported / Uncertain. Answers ingest through the existing `review_issues.py`
  path as `judge_role: "audit"` judgments. Clear-cut answers can be promoted to `gold.json` with one
  click. Uncertain over 30% in a week files a ticket and discards that batch.
- A human answer is one vote: a disagreement queues full-context adjudication; repeated
  audit-versus-adjudicator disagreement on a task files a ticket. Nothing flips automatically.

**As built (2026-10-15).** `citypods/judging/probes.py`, `audit.py`, `audit_cli.py`; workflows
`judge-audit.yml` (Mondays 13:00 UTC) and `judge-audit-promote.yml`; family `judge-audit` in
`scripts/resolve_review_issue.py`.
- **Probes.** `evals/judge/<task>/gold.json` (`[]` at first) is validated strictly (binary questions
  only, 12,000-character evidence). Each judge with live work in a pass gets up to
  `judging.probes.per_pass` (2) probes inside its normal packets (`sample "probe"`); a probe's answers
  live in the ledger of the episode whose packet carried it, under `probe:<id>`, and it is asked of a
  judge at most once per host episode, in an order that rotates with judge and host. Reported per
  judge as asked, scored, correct, unsupported (bad quote) and accuracy, **non-gating** until a task
  has 20. Probes never enter live agreement or backfill statistics.
- **Weekly audit.** `package` settles batches older than six days, then selects from claims that have
  both an anchor and a sibling reading: adjudicator disagreement (score 3), judge disagreement (2),
  closeness to 0.5 within 0.15 (up to 2), the noisiest judge (1) and a judge first seen in the last
  14 days after others (1), plus two random; at most 12, `min(12, n)` shrinking to 4 once every task
  has 20 probes and every judge scores 95% or more, and halving (floor 2) after a discarded batch. A
  quiet week publishes nothing. Each claim is one child issue under a weekly parent through the shared
  review pipeline: the claim framed to disprove, the evidence at the largest tier first, the rubric,
  a meeting-page `#t=` link for moments, and three boxes (Supported, Not supported, Uncertain). No
  verdict, probability or judge name is shown.
- **One vote.** Answers go to `state/judge_audit/answers.json` (replaceable until the batch settles).
  Finalized answers are imported by the judge lane as `judge_role "audit"` rows (`value` null for
  Uncertain, so they are in no statistic). A person who disagrees with either judge makes the question
  due for full-context adjudication unless it was already adjudicated; nothing flips. Three or more
  audit-versus-adjudicator disagreements on a task in 28 days file a ticket.
- **Self-limiting.** A task whose Uncertain share in a batch exceeds 30% has that batch's labels
  discarded for the task, its next batch halved, and a ticket naming the failing item types.
- **Promotion.** `judge-audit-promote.yml` (dispatch with the item id) turns a finalized Supported or
  Not supported answer into a `gold.json` entry in a pull request.

### Old sibling answers removed and the chat prompt tightened (2026-10-19)

The first sibling runs (13 to 14 October) left `reason` optional: 2,859 of 5,163 Gemma answers
had none, and on all 265 choose items `choice` stayed empty with the letter written into `reason`.
Calibration must not read them, so before PR7 the 5,163 Gemma sibling rows and the 64 contested
adjudications chosen on them were archived to
`state/archive/judge-old-sibling-rows-2026-10-19/` and removed from the episodes' `judging`
blocks, and the 1,031 pending old-prompt packets (319 failure markers) were archived to
`state/archive/judge-v1-pending-handles-2026-10-19/` and deleted. JEV's 109,856 judgments and the two
random calibration adjudications stay. The planner then asks the removed cells again. To keep the
re-ask from repeating the failure, each chat item now names its answer field (`answer_with`) and
lists the choose letters, and the prompts ask for the deciding quote even when nothing is flagged.
A chat packet's identity also carries `CHAT_REQUEST_REVISION`, because the registry returns a
completed record for a known recipe and would otherwise answer a re-asked packet of the same items
from the old reasonless result. The check itself is unchanged: a fabricated quote still never counts as valid. A prompt-version bump
was rejected: it would re-ask all of JEV's judgments and needs the adjudication helpers to filter
ledger rows by version.

### Typed chat reply validation (maintainer-approved prerequisite, 2026-10-20)

Before PR7 calibration, repair the remaining choose reply failure and validate the frozen
`evals/judge/manifest.json` against every free route serving an active or eligible chat judge,
using local direct HTTP calls, not the Worker or production state. The maintainer explicitly
approved these live calls. Retain requests without credentials, raw replies, strict schema results,
the actual backend parser output, quote support and both choose orders; unavailable routes are
inconclusive, never passes. Frozen moment inputs contain quotes/reasons rather than surrounding
transcripts: this establishes contract behavior, not publishability accuracy or human gold.

The repair adds `judge-answers-v3`: kind-specific replies require `verdict`, `level` or `choice`,
a nonempty reason, and unique answer IDs. Reasons must copy a real passage; five unquoted
consecutive evidence words avoid escaped-quotation failures without weakening the quote checker. Keep v1/v2 readable for old packets and reject malformed
v3 rather than downgrading it. Use the existing per-question grade bounds and option-to-subject
mapping. A chat-only `CHAT_REQUEST_REVISION=3` changes newly planned packet identities; JEV and
question prompt versions stay unchanged. Already stored judgments and pending pointers are NOT
invalidated automatically: archive/removal remains a separately approved recovery operation.

Implementation scope: `citypods/judging/backends.py`, `tests/test_judging.py`, the new repeatable
`scripts/eval_judge_contract.py` and `tests/test_eval_judge_contract.py`, frozen evaluation result
artifacts and README, plus the lifecycle docs. No Worker runtime, quota, production-state or
gold-label changes. On October 20 the maintainer separately approved correcting Groq Qwen's
output limit from 65,536 to the provider-enforced 16,384 tokens and regenerating both catalogs.
The observed HTTP 400 established the mismatch; this aligns direct calls and the v2 Worker
without changing stored artifacts or triggering backfill. The evaluator uses compiled route schema shaping, production `route_max` and
lane reasoning controls; any diagnostic output-cap override is explicitly recorded separately.
The fixed input set is not re-frozen or labeled by an agent.

Direct validation completed all 168 slots, with authorized provider/account substitutions;
ten terminal packet contract failures remain recorded in the compact dated results. Do not treat HTTP success as schema success, or parsing success
as quote support. Do not promote a route whose new contract remains unverified.

### PR7 — Calibration report and threshold proposal

`python -m citypods.judging.calibrate --task <task>` computes, per question kind, from the
adjudicated set (contested plus the random calibration sample, weighted to the population):
- `validate`: the pair `(t_admit, t_reject)` on JEV p, with sibling agreement required to admit,
  that maximises agreement with the adjudicator subject to a false-accept rate no higher than the
  current gate's on the same items;
- `gate`: the flag level per judge whose false-hold rate on adjudicated items is lowest at zero
  missed flags (safety errs to holding);
- `grade`: agreement within one level; `choose`: decided only when both orders agree.
It writes the proposal into `config/site_config.yml` `judging.tasks.<task>.thresholds` with the
policy fingerprint, and the evidence (sample sizes, intervals) into the PR description. The
maintainer merges. A threshold change re-projects display from stored judgments without recalling
any judge (review/42 pattern).

#### PR7 as built, and the first proposal (2026-11-21)

Maintainer decisions (2026-11-21): calibrate **Gemini Decision 1 only**, on judgments since
2026-11-12 (JEV's are history and are never pooled); the baseline is a **fixed false-accept cap**,
not "the retired gate's rate" (that gate admitted nothing): the upper 95% Wilson bound of the
weighted false-accept rate on adjudicated items must be at most 5% (`FALSE_ACCEPT_CAP`), with the
Kish effective sample size for the weights. Within the cap the fit maximises agreement with the
adjudicator, preferring the stricter admit. Items whose deciding sibling quote is **not in the
adjudicator's evidence window** (the 2026-11-09 T2-window finding) are excluded and counted per
question; so are items whose adjudicator window cannot be rebuilt (no transcript, or the rebuilt
evidence digest differs from the stored one). **Every adjudication made before the cutover is
excluded**, contested and calibration alike: a contested item was picked by the previous anchor's
disagreement, and a calibration item as one the previous anchor left uncontested, so neither samples
this anchor's population. Only routine answers under the question's current prompt version count
(stability re-asks and probes never replace them). A gate level is proposed only if it holds at most
half of the items the adjudicator cleared (`MAX_FALSE_HOLD`); otherwise the candidate level is
reported as a diagnostic with no proposal. The thresholds are written under
`judging.tasks.<task>.thresholds` with the policy fingerprint (task, method version, anchor, cutover,
cap, sample rate, the anchor's family members and the question prompt versions). **Both tasks stay in
shadow mode and nothing reads the thresholds until graduation.**

First run on production state (contested items weigh 1, the 3% calibration sample weighs 1/0.03):

| Task / question | Contested | Calibration | Excluded | Result |
|---|---|---|---|---|
| tag `supported` | 333,367 | 24,405 | 233,702 before the cutover; 307 window unavailable | admit at p >= 0.70 with sibling support, reject at p <= 0.69; agreement 84.9%, 97.6% decided; false-accept 4.55% (upper 95% 4.80%) over 230,914 adjudicated negatives |
| moment `supported` | 7,373 | 1,154 | 9,008 before the cutover; 163 no anchor or sibling | admit at p >= 0.85 with sibling support, reject at p <= 0.83; agreement 80.5%, 91.7% decided; false-accept 2.22% (upper 95% 4.81%) over 1,539 negatives |
| moment `publishable` (gate) | 6,549 | 1,296 | 10,648 before the cutover; 20 incomplete | **no threshold**: the highest level that still holds every flagged item is 0.16, and it would hold 94.7% of the cleared items. Sibling check: Gemma missed 0 of the flags; Nemotron missed 485 |
| moment `usefulness` (grade) | 21,662 | 871 | 9,073 before the cutover; 205 incomplete; 12 window unavailable | within one level of the adjudicator 83.2% (reported, no threshold) |
| moment `best` (choose) | 0 | 0 | none | not calibrated: the adjudicator has judged no `best` items yet |

Reading the numbers:
- The tag threshold is usable as a shadow proposal: admit and reject sit one hundredth apart, so
  97.6% of items are decided.
- The moment `supported` threshold is usable as a shadow proposal too, with 8% undecided. Its
  calibration sample is small (1,154 items, 1,539 negatives), so its interval is wider than the
  tag's; re-run it as the sample grows.
- The Gemini anchor alone does not separate flagged from clear on `publishable`; moment graduation
  needs a different mechanism for that gate.
- Reproduce with `python -m citypods.judging.calibrate --task <task> --write` against the pulled
  state. A first run reads each needed transcript once (about an hour); `--window-cache` keeps the
  verdicts, keyed by the quote and evidence, and never caches a failed or unbuildable read.
- **Is the weak moment result an old evidence-window artifact?** Until 2026-11-18 the moment
  evidence window was cut at the first 400 words, and review/60 found the quote outside it for 34
  of 60 sampled moments (fixed in `1c199e27`, `c9f0d559`). The cutover to Gemini was 2026-11-12, so
  six days of judgments may have seen truncated evidence. A fit restricted to judgments from
  2026-11-18 (`--since 2026-11-18`) did not improve (an earlier, looser run of the report): `supported`
  had no pair under the cap, with only 51 calibration items (each weighing about 33); `publishable`
  still held 99.7% of cleared items; `usefulness` agreed 65%. That sample is too small to confirm or
  rule the cause out, and the stricter cutover rule above already gave better moment numbers. Do not
  clear and re-run adjudication on this evidence; re-run this report as the post-fix sample grows.

#### Recovery: moment judgments asked of a truncated window, and `best` calibration (2026-11-21)

Two findings from the first PR7 run, and the changes that address them.

**Truncated evidence.** Until 2026-11-18 the moment evidence window was cut at the first 400 words
(review/60 found the quote outside it for 34 of 60 sampled moments; fixed in `1c199e27`,
`c9f0d559`). The judge stage counts a judgment as present when a row exists for the (subject,
question, judge model, prompt version, tier), whatever its evidence digest, so those rows were never
asked again. `python -m citypods.judging.clear` archives and removes them:

- It is a dry run unless `--apply` is given, and `--apply` refuses to run while a `judge.yml` run is
  in progress (disable the workflow first, or a running job pushes its older copy over the change).
- The default `--mode stale-evidence` removes a row only when the evidence the current builder
  produces for that subject and tier has a different digest than the one stored on the row, plus
  the pending markers asked of the old evidence. Rows whose evidence is unchanged stay valid and are
  not asked again; rows whose evidence cannot be rebuilt are kept and counted; `choose` rows are
  skipped (their evidence is the option quotes). `--mode before --before DATE` removes every row of
  the task judged before the date.
- Rows go to `state/archive/<name>/<source>.jsonl` before they leave the records, and
  `--restore <name>` puts them back.
- Run it from the **LLM judge clear** workflow (`judge-clear.yml`, dispatch with `apply` to change
  anything). It shares judge.yml's `llm-judge` concurrency group, so GitHub runs it alone. A first
  attempt from a laptop failed on every upload to Backblaze (a malformed response to each PUT), and
  the state sync uploads only `.json` and `.jsonl` files, so a runner is the supported place; the
  tool reads every archive back from storage and stops before any record is pushed if one is
  missing.

Dry run on production state (2026-11-21), task `moment`:

| Scope | Rows removed | Pending markers removed | Rows kept |
|---|---|---|---|
| `stale-evidence` | 10,602 (Gemini anchor 661 per question, JEV 1,309, siblings about 1,170 per question, adjudicators about 390 per question) | 279 | 72,332 (1,297 unverifiable) |
| `before 2026-11-18` | 78,679 | 1,284 | 4,255 |

About 12% of the Gemini rows asked before the fix saw a different window; the rest are still valid.
Clearing everything before the date would re-ask roughly 68,000 valid rows, so the default scope is
the stale-evidence one.

**Why `moment:best` had no calibration data.** `choose_due` required a sibling's winner before a
meeting's `best` question could be contested or sampled. The anchor answered about 4,800 meetings in
both option orders, but the ledger holds no Nemotron or Qwen `best` answer, and 1,465 Gemma and 374
Nemotron `best` markers are still pending (Gemma is the anchor's own family, so its reading never
counts). With no sibling reading nothing was ever contested or sampled, so the adjudicator never saw
a `best` item. `choose_due` now also treats a winner that changes with the option order as contested,
and samples the calibration share of the rest, whether or not a sibling answered. When a sibling does
answer, its disagreement still contests the group. The calibration report then has `best` data from
the anchor and the adjudicator alone; sibling coverage on choose packets is a separate capacity
question.

#### Checking another anchor at tested thresholds (2026-11-21)

The thresholds above are the anchor's, fitted on Gemini Decision 1. Another anchor (the retired JEV,
a Cloud Run endpoint, a new free route) is not assumed to share them. `python -m
citypods.judging.calibrate --task <task> --evaluate --anchor-model <model> --since <date> --until
<date>` scores that model over its own era at the levels already in `judging.tasks.<task>.thresholds`
and reports agreement, the false-accept upper bound and an `accepted` verdict (the same fixed 5%
cap); `--record DIR` stores the result. Run without `--evaluate`, the same command fits that model's
own thresholds. Nothing is written to the site config in either case. The recorded results are in
`evals/judge/acceptance/`.

First use, task `tag`, JEV (`typesafe/jev-1.13`) over its own era (adjudications before 2026-11-12):

| Check | Thresholds | Agreement | False-accept | Upper 95% | Result |
|---|---|---|---|---|---|
| Gemini's thresholds applied to JEV | admit 0.70, reject 0.69 | 83.0% | 6.87% | 7.57% | **not accepted** (cap 5%) |
| JEV's own fit | admit 0.79, reject 0.78 | 83.8% | 2.66% | 3.12% | within the cap |

Both rest on 61,350 adjudicated items (58,023 contested, 3,327 calibration), 44,392 of them
negatives; 172,352 adjudicated items in that era were excluded because the adjudicator's evidence
window could not be rebuilt, so they say nothing either way. So the old JEV tag judgments can count
at JEV's own levels (0.79 and 0.78), not at Gemini's; no re-run of that content is needed for tags.
Graduation therefore needs thresholds per anchor model: a consumer must read the block for the model
that produced the row, and a row from an anchor without an accepted block is treated as unjudged.
That keying belongs to the PR8 and PR9 consensus code and is not built here. A new decide-model
endpoint is admitted the same way: evaluate it over its own era first, then fit if it falls short.


### Graduation (PR8 tags, PR9 moments)

**Status (2026-12-23):** not built. No code reads `judging.tasks.<task>.mode`, so both tasks are
shadow whatever it says. The remaining grading, decisions and build steps are tracked in
[#3467](https://github.com/BashfulBits/city-meeting-podcasts/issues/3467). The moment policy
fingerprint covers the question prompt versions, so the `usefulness` change needs a fresh
calibration run before PR9.

The review/49 rule, applied per task on the same sample of adjudicated items:
1. the stack's decisions agree with the adjudicator at least as often as the current gate's (tags:
   the 12/90 matrix plus pre-labeler overlay; moments: the manual R6 gate), and
2. the stack's false-accept on the probe set is not worse than its best single judge's (reported,
   not gating, until the probe set has about 20 items), and
3. tags only: the recent catalog the maintainer names (default: the last 90 days of episodes) is
   fully judged, so the switch does not blank the site.

**PR8** flips `judging.tasks.tag.mode` to `authority`: the tag display projection becomes "visible
iff admitted by the stack" for rule and LLM tags alike; unjudged, contested-unresolved and rejected
candidates are hidden in the projection only, every candidate row kept.

**PR9** flips `judging.tasks.moment.mode` to `authority`: `MomentAdmissionStage` admits a moment iff
the deterministic gates pass, `supported` is admitted, no judge flags `publishable`, and it is in
the meeting's top K by `best` (tie-break `usefulness`). `moments.mode` is left for the maintainer to
set to `auto` separately, as the kill switch.

### Retirement moved ahead of graduation (decided 2026-10-19)

PR10 and PR11 no longer wait for PR8 and PR9. The old gates hold no authority today, so retiring
them cannot change what is shown, and keeping them only spends LLM calls and manual review:

- **Tags.** `llm_evaluation.json` has 115 calibration rows and 289 human reviews; none is qualified,
  so every LLM tag candidate fails the admission threshold (the fallback is 1.0 and needs strictly
  more) and the pre-labeler overlay, which only acts once its own row qualifies, is inert.
  `scripts/check_retirement_display.py` projects all 172,526 stored candidates through the live
  display code and compares them with the post-retirement rule (LLM hidden until PR8, rule tags
  unchanged): 0 differences (128,386 rule tags shown, 0 LLM tags shown, 924 active LLM candidates
  hidden).
- **Moments.** `moments.mode` is `manual` and `r6_moment_evaluation.json` does not exist, so the R6
  policy has never admitted anything; the R6 panel is candidate-only by design.
- **Interim display rule.** Until PR8, an LLM tag candidate is hidden and a rule tag is shown, the
  same as now. PR11 must state this where it removes the matrix.
- **Step 1 (this change):** `tagging.prelabeler.enabled` and `moments.judges.enabled` off; the
  scheduled R5/R6 review workflows (`llm-tag-review`, `llm-tournament`, `tournament-tag-backfill`,
  `r6-moment-review`) lose their cron triggers.
- **Dry-run counts for PR10/PR11's cancel step (2026-10-19):** 4,835 queued R6 judge jobs at the
  Worker (3,909 Gemini 3.6 Flash, 926 Qwen 3.8), about 3,450 completed-but-uncollected R6 results,
  1,712 stale handles the Worker no longer knows, and 439 failed. No R5 job is queued.

### PR10 — Retire the R6 judge and human calibration (moved ahead of PR9, 2026-10-19)

**Status (2026-10-19):** done in two PRs. PR10a (judge stage, panel, lane, workflow,
`moments.judges`) merged as #2495 after the 5,075 queued jobs were cancelled and the 15,044
`moment-judge` deferred handles were archived to
`state/archive/r6-judge-deferred-handles-2026-10-19/` (31 parts) and deleted (no failure markers;
left in place, the sweep would exit 1 on every run once the lane was gone). PR10b removed the
human-calibrated policy path: `moment_evaluation.py`, `moment_review.py`, the `r6-review`
command and `moments.evaluation`/`moments.mode`. Admission is now an explicit `manual_status`
or a hidden shadow. No `r6_moment_evaluation.json` state existed, so there was nothing to archive.

- Remove lane `r6-judge`, `MomentJudgeStage`, `citypods/moment_judging.py`'s panel and its
  telemetry purpose; remove the human-calibrated policy path in `citypods/moment_evaluation.py`
  (30-day warm-up, 30 reviews, 90% precision, learned score threshold) and its use in
  `MomentAdmissionStage`; keep `quote_safety_gate` and `technical_video_gate`.
- Remove `.github/workflows/r6-moment-review.yml` and the `moments.evaluation` (`minimum_days`,
  `minimum_reviews`, `required_precision`) and `moments.judges` blocks in `config/site_config.yml`.
- **Cancel queued work** for purpose `r6-judge` through `/v2/jobs:cancel-batch` (the existing
  client in `citypods/compute/llm.py`), with a dry-run count first, **before** the lane or any of its
  routes is removed, so the Slice 3a rescue cannot first turn those jobs into structural failures
  that the sweep keeps re-evaluating. Then archive and delete that purpose's deferred handles and
  `deferred_failure` markers (`structural_blocked` included) so the sweep stops reading them.
- **Archive** the R6 human reviews, policies and `judge_observations` to
  `state/archive/r6-moment-evaluation-<date>.json`; the live state keeps only what admission still
  reads (nothing).
- Release the `r6-judge` reservation; regenerate `ingress_reservations.json`.

### PR11 — Retire the R5 pre-labelers, packet, benchmark and tournament (moved ahead of PR8, 2026-10-19)

**Status (2026-10-19):** done in two PRs. PR11a (#2498) removed the tournament and R5 benchmark
(code, five workflows, four lanes, `tournament` config). PR11b removed the pre-labelers, the
`llm_evaluation.py` matrix and overlay, `llm_tag_review`, the `llm-evaluation` command, the `r5`
issue handler and the `topic-tags:prelabeler` / `-shadow` lanes (reservations now 8 lanes). The
interim display rule lives in `tags.apply_admission`: an LLM tag is hidden and a rule tag shown,
until PR8. It was checked against the old code on all 172,526 stored candidates: 0 differences in
display, admission and `candidate_id`. `TAG_ADMISSION_POLICY` (`624ceafe8f6480c1`) freezes the
old matrix digest, which was part of every episode's tag fingerprint, so nothing re-opens. Before
merge, the 1,031 pending pre-labeler handles and 647 failure markers were archived to
`state/archive/r5-prelabeler-deferred-handles-2026-10-19/` (3 parts) and deleted, and
`state/llm_evaluation.json` was copied to `state/archive/r5-llm-evaluation-2026-10-19.json`. The
benchmark's frozen sample was never stored in the repo, so nothing moved to `evals/tag-judge/`.
The 81 `llm-calibration-review` issues and the tournament champion ticket were closed on
2026-10-19.

- Remove lanes `topic-tags:prelabeler`, `topic-tags:prelabeler-shadow`, `r5-benchmark:tag`,
  `r5-benchmark:judge`, `tournament:tag`, `tournament:tag-judge`; the pre-labeler overlay and the
  12/90 matrix in `citypods/llm_evaluation.py`; workflows `llm-tag-review.yml`, `r5-benchmark.yml`,
  `llm-tournament.yml`, `tournament-tag-backfill.yml`, `tournament-ticket-approve.yml`,
  `tournament-route-merged.yml`. The R5 benchmark's frozen sample moves to `evals/tag-judge/` as
  read-only history.
- Cancel queued work for those purposes first (dry-run count), then archive and delete their
  deferred handles and failure markers, as in PR10. Remove Slice 3a's pre-labeler rebatch path in
  `citypods/tags.py` (recovery from retained pre-labeler subjects) with the pre-labeler itself; the
  tagger's own recovery stays. Archive R5 reviews and pre-labeler observations to `state/archive/`;
  release reservations; regenerate.
- The tagger lane (`topic-tags:tagger`) stays: it produces candidates; the stack decides them.

### PR12 — League-governed lane repair (extends review/48 §8.6; approved 2026-10-08)

review/48 Slice 3b (#2193) repairs a lane when a retired route takes a model's last eligible
route: additional models are dropped; a removed primary is replaced by the first `backup_models`
entry; with no backup the removal is held for human review. For judge lanes that rule picks by list
position, can break independence (a Google model into the non-Google slot), gives the newcomer full
authority at once, and keeps a dead route that fails every job sent to it.

- **Lane field `governance`**: `standard` (default; review/48's rule, byte-identical) or `league`
  (`judge:sibling`, `judge:adjudicator` now; P6 producer leagues later). Compile-validated.
- **Removal evidence is unchanged.** review/48's proof of retirement, account checks and
  surviving-pool rule decide whether a model leaves the lane at all.
- **Replacement from the bench.** `retire.py` gains `_repair_league_lane`: a vacated active slot is
  filled from `eligible_models`, choosing the highest-standing candidate that passes the lane's
  invariants: the slot's family rule (slot B non-Google; adjudicators distinct from each other and
  from both sibling families), not protected, at least one free unpaused route, a ceiling that fits
  the lane's packet size. Standing is the league score's lower bound; before P6, the maintainer's
  bench order checked against PR7's calibration and stability numbers.
- **Trial before authority.** A promoted model judges everything, but its votes do not count until
  it has a minimum record (probes plus adjudicated agreement whose lower bound clears the lowest
  incumbent's point estimate). Meanwhile entries that needed its vote are contested and go to the
  adjudicator. Nothing is admitted on JEV alone.
- **No eligible candidate**: the removal still proceeds; the slot fails safe (affected entries are
  contested, bounded by the adjudicator lane's cap, the rest wait) and a `priority:high` ticket is
  filed.
- **Exceptions that keep review/48's hold:** the anchor lane (every entry depends on JEV, and the
  adjudicator cannot absorb the whole load; if JEV is truly gone, judging fails closed and a
  `priority:high` ticket explains why tags stop updating), and any producer league that would be
  left with no active model.
- **Bench refill.** When review/48's reconciler proves and adds a new free model, it is also
  proposed as `eligible`, never `active`, for every league lane whose static invariants it passes;
  it starts with no record, as a P6 challenger.
- **Governance unchanged**: the same managed writer and branch, `needs:human-verification` on any
  active-model change, the standing and invariants that decided the pick in the PR body; nothing
  auto-merges.
- **Queued work**: packets pinned to the removed judge fail as typed structural and take PR3's
  rebatch branch, so they are re-judged by the promoted model.
- Tests: a Google model is never promoted into slot B; adjudicator family constraints hold; trial
  votes do not count; an empty slot fails safe and files a ticket; the anchor lane holds; a
  `standard` lane's repair is byte-identical to review/48's (regression against the #2193 fixtures).

## Rollback

Each task has its own switch. Before graduation: `judging.enabled: false` stops judging; stored
judgments are inert. After graduation: set the task back to `shadow`, which restores the previous
gate only until PR10/PR11 remove it; after those, rollback is the stack's own thresholds plus
`moments.mode: manual`. For that reason PR10 and PR11 land only after at least two weeks of stable
authority, measured by the audit and the reliability tripwires.

## Tests (beyond each PR's own)

1. Registry rules; both tasks register; `subject_id` stable across pre-labeler and display changes.
2. Evidence caps per tier; None without chapter or transcript.
3. Families: every active and eligible model has one; sibling and adjudicator choice per subject.
4. Packing ceilings, no item split or truncation, an item oversize alone skipped and counted; one
   packet per meeting for moments when it fits, otherwise split by candidate with both choose
   items together.
5. Backends against fixtures: JEV `noul`/`score`/`choice`; chat contracts, including malformed and
   partial replies.
6. Ledger append-only and dedup; no row on failure.
7. Shadow mode never changes `display`, `admission` or publication (whole-record comparison minus
   `judgments`).
8. Authority mode: tag projection and moment admission follow the thresholds; deterministic moment
   gates still apply; `moments.mode: manual` still blocks publication.
9. Calibration: on a synthetic adjudicated set with known optimum, the proposal recovers it; the
   false-accept constraint is respected.
10. Retirement PRs: no reference to a removed lane remains (compile fails otherwise); cancellation
    dry-run reports counts; archives are written before deletion.

## Open questions

None blocking. The capacity numbers are projections and are re-derived from PR4 data.

Sibling quote policy (maintainer clarification, 2026-10-20): a parsed, structurally valid
sibling decision remains usable when its quote is missing or invalid. Quote checks remain
quality signals in reports and evaluation artifacts; they do not veto sibling decisions,
probe accuracy, stability comparisons, or disagreement selection. Adjudicator decisions
retain their evidence requirement. This applies to existing stored sibling rows on read;
it requires no packet re-submission and does not invalidate JEV records. Required typed
answer fields and valid option/grade bounds remain mandatory.

Using those stored sibling decisions can expose additional disagreements to the normal
adjudication selector after deployment. Stored sibling judgments remain in place. Normal
collection/replanning of unfinished questions can produce revision-3 packets when legacy
replies omit required answers. This local change has launched no production adjudication jobs.

October 21 first-200 checkpoint for draft PR #2514: seven routes completed all 14 frozen
packets. GLM added forbidden `answer_with` metadata in three packets; secondary AI Studio
Gemma changed one answer ID in another packet. The strict schema/ID checks reject those
results; no parser relaxation, fuzzy ID repair, or validator-driven retry is applied. The
initial empty BeatAPI reply remains terminal. See the dated evals/judge retry checkpoint.
A bounded contract remedy needs review against this retained baseline before qualification.

Maintainer reaffirmation (2026-10-22): retain JEV + Gemma / JEV + Nemotron, selected by
producer-family independence, with GLM or NVIDIA DeepSeek as the independent adjudicator.
The direct v3 evaluation validates the response interface and does not replace these panels.
The chat-only labeled pair report omits JEV; its alternative pair counts are supplementary.
Non-accepted results are intended for human review; numerical admission thresholds and any
change to the earlier automatic rejection/suppression behavior require a separate policy change.

PR #2514 retains frozen inputs/gold, runnable eval/scoring tools, compact observations and
regression fixtures. Bulk raw attempts and review logs are archived outside Git with a checksum;
see the dated evals/judge evidence README. This does not change the panel assignments or labels.

Matched-candidate panel follow-up: the [JEV panel report](../evals/judge/results/2026-10-20-typed-chat-contract-evidence/JEV_PANELS.md)
joins historical JEV T1 probabilities to frozen typed-chat decisions. Both retained panels accept
16 positive and zero negative labels at the 0.5 evaluation reference; every other outcome is for
human review. Adjudicator disagreement counts require quotes and expose the retained `i2` error.
Historical prompt/context differences and small selection-set uncertainty preclude a production
false-accept guarantee. No production policy or labels change; population PR7 remains separate.

### Maintainer-approved automatic resolution follow-up (2026-10-23)

The maintainer accepted the matched-panel results and approved retaining JEV + Gemma /
JEV + Nemotron, using longer-context JEV on disagreements, and trusting the selected independent
GLM or NVIDIA DeepSeek adjudicator to resolve contested cases without mandatory human review
for every admission. Preserve a small audit sample. This supersedes the blanket human-review
intention recorded above; it does not silently activate authority mode or remove validation gates.
Missing or invalid adjudicator answers remain unresolved, not confident negative judgments.

Measure the combined context-escalation/adjudication rule before claiming improved counts.
The existing tag task already escalates JEV probabilities in [0.3, 0.7] to T2, including
agreement cases; disagreement-triggered escalation must not accidentally remove that behavior.
The adjudicator must remain independent of producer and sibling families and retain quote checks.

Step 2's matched-candidate analysis is complete; PR #2528 records its replayable evidence.
The approved recovery was completed and normal shadow collection has resumed.
PR7 policy implementation and task graduation retain their separately documented gates.

Approved recovery completed (2026-10-23): the [revalidation outcome](evidence/2026-10-23-judge-recovery-revalidation.md)
records verified removal of 6,665 stale/stale-dependent chat judgments and 42 pending
adjudicator references across 32 sources, with exact-removal archives and no skipped entries.
All 128,695 JEV judgments, two original calibration judgments, six newer paired cases,
unknown-provenance pointers and unrelated state were preserved. Because B2 lacks CAS, the
maintainer explicitly approved a temporary source-writer maintenance window; all workflow states
were restored. CF v2 payload/result processing remained independent and running. Normal shadow
collection resumes; no manual dispatch, JEV backfill, quota change or authority-mode flip occurred.

A [November 9 read-only provenance pilot](evidence/2026-11-09-judge-cohort-provenance-pilot.md)
found additional candidate pairs and retained historical payload/result versions. JEV response
creation time and actual route identity remain unresolved in the sampled completed records; the
pilot does not qualify pairs or change thresholds.

The same November 9 pilot found valid sibling quotations absent from some adjudicator tag T2
windows, frequently when the 1,800-word cap was reached. T1 is centered on candidate evidence;
a chapter-based T2 starts at the chapter boundary, so containment is not guaranteed. Review
evidence comparability and the retired-gate baseline before using these cases for PR7 thresholds.
