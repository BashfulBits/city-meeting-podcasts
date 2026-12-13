# 65 — Split scheme for chapter-locator packets above the largest route's input capacity

Status: **reopened for iteration (2026-12-11).** Prior status (2026-11-30, will not
implement) and the default-off code (PRs 1 to 4) stay as history. New iteration plan is
section 13; no rollout until its pass bar passes.
Parent: [review/58](58-llm-pipeline-throughput-balance.md) section 10 decision 2 (WP8/WP8a).
Evidence base: `evals/chapter-locator/manual-review-v2/README.md`,
`evals/chapter-locator/results/2026-09-27-chunking-development.json`, and the code read for this
doc: `citypods/chapter_locator.py` (`LOCATOR_ROUTING_VERSION`, `locator_overflow_max_input_tokens`,
`_validate_locator_response`, `_locator_messages`), `citypods/chapter_jobs.py` (recipe parts),
`citypods/stages.py` (`policy_fingerprint`, stage recipe).

## 1. Summary and recommendation

Recommend a **time-window split with the full agenda in every part, global unit ids, a 300 s
overlap, and a deterministic merge into the existing locator schema** ("time-window-v1"). Parts are
ordinary locator jobs on the same MiniMax route; the merge is code, not a model call. Absence of an
item from a part is expressed by omitting its anchor, which the schema and prompt already allow, so
**the response schema does not change**.

The scheme applies only to packets above the route-derived cap (today 650,738 estimated tokens). Its
part size is `min(route cap, 191,294)`, the largest size with a human-scored result, until the
section 8 evaluation says otherwise. It must not roll out until the 12-meeting split-vs-unsplit
evaluation in section 8 passes.

## 2. Recount of packets over the cap (offline)

**The exact recount cannot be done from this repository.** Packet sizes come from building real
locator requests from CDN word transcripts and accepted agenda items for the 716 pending meetings;
none of that data is in the repo, and the task bars fetching it here. What is known offline:

| Quantity | Value | Source |
|---|---:|---|
| Current MiniMax cap (estimated tokens) | **650,738** (recomputed from the compiled route catalog on this branch; output reserve 12,800) | `locator_overflow_max_input_tokens()` |
| Ceiling / ratio | 1,034,675 provider tokens / 1.59 | review/58 §10 update 2026-11-19 |
| Packets above the old 500,000 cap (2026-11-11 build) | 7 of 716 | evidence file, "Pending locator packet sizes" |
| Largest packet | 862,960 (above the new cap, so at least 1 packet is still over) | same |
| p99 | 474,974 | same |
| Packets between 500,001 and 650,738 | **unknown**, 0 to 6 | derived: 7 minus the largest |

So at most 7 and at least 1 of the 716 packets (0.1% to 1.0%) remain over the cap. The remainder
(0 to 6) are now submitted as a single call and are unscored (accuracy above 191,294 is unmeasured;
2 of 5 WP8a probe answers above it were structurally invalid).

**Recount tool (shipped in PR 1):** `scripts/locator_split_recount.py` builds the same request the
producer builds (`_locator_messages` + `estimate_tokens`, no cap check) for every pending episode in
a synced state tree, reading transcripts only from public CDN objects through the SSRF-gated
`citypods.http.make_session`, and prints the band histogram (<= 191,294; to the route cap; 2x; 3x;
beyond), the exact over-cap count and sizes, and lower-bound part counts. It needs the state tree
(`sources/*/episodes.json`, which carries the accepted agenda items) and the public CDN base URL;
neither is in the repo or reachable without the maintainer's environment, so **the counts above are
still the offline estimate**. Maintainer run:

```text
python scripts/locator_split_recount.py --state-dir <synced state> --cdn-base-url <public CDN URL> \
    --cache-dir <scratch> --out recount.json
```

Record the exact over-cap count and bands here when it has run. Population note: a growing archive
adds meetings continuously, so the true steady-state need is a handful of meetings, not a
lane-sized workload; this design is sized for that.

## 3. How to split: time windows, with overlap

Options considered:

| Scheme | Calls | Verdict |
|---|---|---|
| **A. Contiguous time windows, full agenda in each, overlap** | N parts, independent | **Recommended** |
| B. By agenda section (each part sees only a subset of items, all transcript) | Does not reduce transcript size | Rejected |
| C. Coarse pass (narrow each item to a region) then fine pass on regions | At least 2 serial stages | Rejected for v1 |

- **B fails the actual problem.** The packet is large because of the transcript, not the agenda. An
  agenda subset leaves the whole transcript in every part, so a part is no smaller than the packet.
  Restricting the transcript to the regions where a subset's items probably sit needs the coarse
  localization of scheme C. Agenda order is only a soft prior (the prompt says items are skipped,
  reordered and revisited), so any section-to-region guess is exactly what is unknown.
- **C** needs a first pass over the whole meeting. The coarse input must be a compressed transcript
  (headings, speaker changes, retrieval hits) to fit the cap, and nothing measured shows that a
  compressed view localizes items well. It serializes calls (fine pass waits for coarse), doubles the
  failure surface, and has two unmeasured stages. Keep it as the fallback if A's false-anchor rate is
  too high (section 8).
- **A** has the one prior measurement, and it is a warning, not a pass: the 2026-09-27 chunking screen
  on Gemini 3.5 Flash Lite (2 meetings, 4 starts, complete agenda in each call, 300 s overlap, merge
  = earliest start) recovered 1 of 2 and 0 of 2 starts, with one chunk invalid
  (`duplicate locator unit`). It is inconclusive: wrong model for today's lane, 4 targets, Mistral
  agendas, an ungoverned merge rule. Its stated condition was a larger evaluation and a defined
  cross-window merge rule, which sections 5 and 8 supply.

**Window construction.** Units keep their global ids (`u00001...`), so each part's response validates
against the full unit list and merging is trivial. Let `B` be the part budget (section 6), `A` the
measured estimate of the system prompt plus agenda JSON for this meeting, `o` the overlap in
estimated tokens (300 s of speech). Part transcript capacity is `B - A`, and
`N = ceil((T - o) / (B - A - o))` where `T` is the transcript estimate. The window cut points are
snapped to unit boundaries, then moved to the longest inter-unit gap within +/-120 s so a cut avoids
the middle of a speaker's turn when the transcript has one. Windows are equal in tokens, not seconds.
For the 862,960 packet, `N` is 2 at the route cap and about 5 or 6 at 191,294, with `A` read per
packet.

**Overlap: 300 s.** A transition's evidence is the announcement unit, plus the adjacent unit the
prompt allows quoting. The 300 s overlap keeps a boundary within about 150 s of a cut fully inside at
least one part with context on both sides. It is the figure from the prior screen (kept so results are
comparable), costs under 3% extra tokens for a 3 hour meeting at 5 parts, and is a recipe parameter
(`overlap_s`) so the evaluation may sweep it (300 vs 600).

## 4. What each part sees; how "not in this part" is expressed

- **Every part gets the whole accepted agenda** (same `agenda_items` block, original indices). An
  agenda subset per part would need a guess about where items are, which is scheme C. The agenda is
  small next to a transcript window, and indices stay global so no re-mapping step exists.
- **The existing schema already expresses absence: omit the anchor.** The locator prompt says "Return
  an anchor only for an item actually discussed", and `_validate_locator_response` accepts any subset
  of items. A part's response is validated exactly as today, against the full agenda count and that
  part's own units. An anchor with a unit id outside the window is an unknown unit and fails the
  existing check, which is the untrusted-output guard against a model returning a timestamp from
  outside its window.
- **One prompt addition, only in split recipes:** "This transcript is part K of N, covering
  HH:MM:SS to HH:MM:SS of the meeting. The other parts are not shown. Return an anchor only if the
  item's discussion starts inside this part; omit every other item." The leading 300 s of parts
  after the first and the trailing 300 s of parts before the last are marked as overlap, with
  "an item that starts in the overlap may be anchored here; it may also be anchored by the neighbor".
  This is a prompt-version change that exists only in split requests (`LOCATOR_PROMPT_VERSION` is
  unchanged for unsplit ones).
- **Why not a new schema field** (for example `not_in_window: [indices]`): the contract has
  `extra="forbid"`, so a field is a contract change that every consumer must tolerate, and omission
  is already indistinguishable, for merge purposes, from "not found in this part". It would be
  informative for diagnostics only. Revisit only if section 8 shows that parts hallucinate anchors
  for items outside their window; then adding an optional `not_in_window` list is the first fix, and
  the coarse pass (C) the second.

The risk this design must measure is the **false anchor**: forced to find 20 items, a part that
contains only 6 of them invents locations for the rest. The prompt line above is the mitigation; the
evaluation measures it.

## 5. Merging partial answers

Parts are untrusted; each is validated independently as a normal locator response, with one change:
a part that fails validation is repaired by the existing single corrective resubmit and otherwise
leaves the meeting incomplete (below). The merge is deterministic code over validated anchors:

1. **Collect** per agenda item the anchors from every part that returned one.
2. **Single candidate:** take it. This is the common case.
3. **Same boundary in two parts** (both units within 60 s, i.e. the overlap): keep the anchor from the
   part where the unit is farther from that part's edge; tie by higher `boundary_confidence`, then
   `confidence`, then the earlier part. Edge distance is preferred over confidence because a model's
   confidence is not calibrated across different prompts, while an anchor near a cut has least context.
4. **Different locations** (more than 60 s apart): a revisited item or a false anchor. Take the
   anchor with the highest `item_confidence` (falling back to `confidence`) among those not within
   120 s of a cut; if none qualifies, the earliest. The single-anchor-per-item contract means a
   revisit is represented by its first discussion, which matches the earliest-start rule the
   unsplit production path already implies. Losers are kept in a merge sidecar
   (`split_merge.conflicts`: item, unit, part, confidence), not in the locator artifact.
5. **Collisions:** two items on one unit and equal start times across parts go through the existing
   `validate_locator_response_partial`, which sets collisions aside instead of failing the meeting.
6. **Order:** sort by `(unit.start, unit.id)`, then run the existing strictness check
   (strictly increasing timestamps).
7. **Final gate:** serialise the merged anchors as an ordinary `{"anchors": [...]}` locator response and run
   the **existing** `validate_locator_response_partial` against the full agenda count and full unit
   list. Nothing downstream (judge, display, admission) sees a different shape. The 200-anchor cap
   in the contract applies to the merged list, so a part that returns more than its share is still
   bounded.

**Completeness.** A meeting is accepted only if all N parts are valid. A missing or invalid part is
not "no anchors for that region": it is retried as its own job (the part has its own recipe hash,
section 7), and the meeting stays deferred until all parts exist. An item that is absent from every
valid part is simply unlocated, as in an unsplit response.

## 6. Threshold and part budget follow measured route ceilings

Today the trigger is already route-derived: `locator_overflow_max_input_tokens()` returns, for the
MiniMax route(s), `min(hard_input_ceiling, input_context_limit - output) / input_token_ratio`, max
across routes (650,738 now). The design keeps that function as the **trigger**: a packet at or under
it goes unsplit as today; above it, split. A re-measured ceiling in `config/provider_limits.yml`
moves the trigger with no code change, and a packet that fits again after a raise is no longer split.

The **part budget** is a second number, because a packet that merely fits is not a packet whose
accuracy is known:

```text
part_budget = min(route_cap, SCORED_CEILING)      # SCORED_CEILING = 191,294, evidence: manual-review-v2
```

`SCORED_CEILING` is the one constant, with its evidence stated next to it, and it is raised only when a
scored run supports a larger size (it is the largest packet in the 12-meeting cohort). With more
than one eligible route class, the budget uses the smallest cap among routes the part may be
dispatched to, since a part must fit wherever the Worker sends it. Open question 1 asks whether the
trigger itself should move down to the scored ceiling.

## 7. Recipe hash and `LOCATOR_ROUTING_VERSION`

`LOCATOR_ROUTING_VERSION = "size-split-v1"` is part of every recipe hash and of the episode's reuse
check, and its comment says why it is deliberately not bumped: a bump re-queues every accepted
result. **Do not bump it for this change.** Instead:

- **Part requests** add one key to `recipe_parts` only when split:
  `"split": {"scheme": "time-window-v1", "part": k, "parts": n, "start": s, "end": e, "overlap_s": 300, "part_budget": B}`.
  Unsplit requests omit the key, so their hashes do not change and no accepted result is requeued.
  Each part has its own recipe hash, result and retry budget; a failed part never re-runs its siblings.
- **Merged result** gets a merge recipe: a hash over the ordered part hashes plus a new
  `LOCATOR_SPLIT_VERSION = "time-window-v1"` (merge rules and prompt addition). The episode metadata
  records `locator_split: {version, parts, part_budget, route_cap_at_split, input_tokens}` next to
  the existing `locator_routing_version`, which stays `size-split-v1`.
- **Redo when a larger route exists:** a split result records `route_cap_at_split`. When the current
  cap is at or above the packet's `input_tokens`, the episode is eligible for a single-call re-run
  (`LOCATOR_SPLIT_VERSION` can also be bumped to redo all split episodes, which is about 1 to 7
  meetings, not the catalog). Whether to redo is a maintainer decision per section 8's finding; review/58 section
  12.3 already established that stale-recipe locator episodes are metadata, not automatic work, so
  this is an opt-in clear, not a backfill.
- **Queue check (done in PR 1, 2026-11-29): multiple jobs per episode are expressible.** The
  deferred registry keys a job by recipe hash alone (`deferred_key(recipe_hash)` in
  `citypods/compute/llm_deferred.py`, read by `look_up_deferred`), and the Worker keys rows by an
  idempotency key derived from the recipe (`workers/llm-dispatch-v2/src/coordinator.js`: same
  recipe, different content supersedes; different recipe is a separate row). Neither indexes by
  episode, and other tasks already submit many jobs per episode. So part jobs need no queue or
  Worker change. What is single-recipe today is the **stage's episode bookkeeping**
  (`chapter-locator` in `citypods/stages.py` stores one `locator_*` recipe/status per episode and
  reuses on `policy_fingerprint`): PR 4 (producer wiring) must track a list of part recipes plus
  the merge recipe there. Not a blocker for PR 1, which is pure functions.

## 8. Accuracy method and pass bar

**Cohort and arms.** The 12 long meetings in `manual-review-v2` (157 boundary cases; 80,890 to
191,294 estimated tokens; uids in `2026-11-11-manual-review-v2-long-context-overflow-candidates.json`),
all on `minimaxai/minimax-m3.1-flash`, baseline prompt, same agendas and packets:

| Arm | Splits | Calls (12 meetings) |
|---|---|---:|
| U (unsplit) | none; the existing 2026-11-11 run (88.0%, 12/12 valid) is the paired baseline, re-run once if the prompt, route or agendas changed | 0 to 12 |
| S2 | 2 parts, 300 s overlap | 24 |
| S3 | 3 parts, 300 s overlap | 36 |
| S2-600 (optional) | 2 parts, 600 s overlap | 24 |

Because the 12 meetings are below the cap, the parts are forced to equal the part sizes that the 7
production packets would use (about 30k to 95k per part), which is the right stress: parts smaller
than anything scored, many seams. At 1 RPM, 60 to 72 calls take 1 to 1.5 hours of paused-route time,
run with the existing `run_model_arm.py` pause/drain procedure (per-route pause, resumed on exit).
This is **not run by this PR**; it needs maintainer approval for the quota.

**Scoring.** `score_model_arms.py` rules unchanged: 60 s tolerance, one-to-one match, item plus
boundary, meeting-cluster paired bootstrap, invalid = unknown with a lower bound. Report:

- joint item-and-timing recall, split minus unsplit, paired by meeting, with 95% interval;
- recall on the **seam subset**: gold boundaries within 150 s of a cut (these are the targets the
  overlap exists for; report the count, expect around 10 to 20 of the 157);
- **false-anchor rate**: anchors in a part for items whose gold start is outside that part's window
  (measurable from the gold times), and wrong-item anchors on matched boundaries;
- validity: merged result valid after at most one repair per part, and parts' duplicate-unit rate;
- calls and wall-clock per meeting.

**Pass bar** (all required):

1. Merged validity 12/12 for S2 and S3 after one repair per part.
2. Joint recall difference (split minus U) point estimate >= -3 percentage points, and the lower end
   of the paired 95% interval >= -10 points. With 157 cases the interval is about +/-6, so this
   is a "not clearly worse" bar, not a proof of equality; say so in the result.
3. Seam recall >= 80% of seam targets and not more than 10 points under the non-seam rate.
4. False-anchor rate not more than 5 points above U's wrong-item rate.
5. Human spot check of the first accepted split results on the real over-cap packets
   (up to 7) before they feed public chapters, since they have no gold labels. The over-cap
   packets are held today, so the rollout comparison is split vs nothing; criterion 2 decides
   whether split may also be used under the cap (open question 1).

If 4 fails, add the optional `not_in_window` field (section 4); if 3 fails, test 600 s overlap; if both
fail, prototype C. These are ordered by cost, not by expected result. Nothing measured says split
passes, and the single prior screen was negative.

### Running the evaluation (turnkey; approved 2026-11-29, not yet run)

The maintainer approved the spend (about 60 to 72 MiniMax calls, route paused). Agent sessions hold
no provider/dispatch credentials, so a human runs one command from the repository root with the
dispatch environment that `run_model_arm.py` already needs (the dispatch pause client and the
MiniMax route's provider key, read by the provider layer from the environment and never printed):

```text
python evals/chapter-locator/manual-review-v2/run_split_arms.py            # dry run: plan and budget
python evals/chapter-locator/manual-review-v2/run_split_arms.py --execute  # the live run
```

- **Budget:** 12 meetings x (U 1 + S2 2 + S3 3 parts) = **72 base calls**. U is re-run because the
  2026-11-11 run kept only aggregates, not per-meeting anchors. `--max-calls` is a hard cap on all
  calls including repairs, default **84** (72 + a 12-call repair margin; at most one repair per
  part). `--arms U,S2` is 36 calls; S2-600 is optional (+24) and off by default.
- **Safety:** the MiniMax route is paused and drained first and resumed on exit; every call reserves
  against the route (1 RPM, 65 s gap, one at a time); the run stops after 3 consecutive provider
  errors instead of looping, and when the call cap is reached.
- **Resume:** raw part responses are saved as they arrive; rerunning the same command reuses every
  saved valid part (no call) and counts calls already made (`calls.jsonl`) against the cap.
- **Outputs**, committed under `evals/chapter-locator/results/<date>-locator-split-eval/`: `parts/`
  (raw responses, request text not stored, only its sha256), `calls.jsonl`, `frozen-results.json`,
  `scores.json`, `report.md`. Re-score without any call:
  `python scripts/eval_locator_split.py --results <dir>/frozen-results.json`.
- **Gold** is the human `truth_start_seconds` / `bundle_agenda_indices` in
  `evals/chapter-locator/manual-review-v2/scores.json`. Pass bar exactly as written above; the
  report prints each criterion. Producer enablement is a separate PR opened only if it passes.

## 9. Calls per meeting and lane throughput

Per split meeting: `N` locator calls plus up to `N` single repairs, no merge call. Sizing: the route
is 1 RPM and one call at a time (largest observed latency 225 s; 44 to 225 s at 219k to 299k provider
inputs). Using the 7 meetings seen on 2026-11-11 and 191,294 part budget (at most 4 to 6 parts each):

- **One-time backlog:** about 25 to 40 calls, or 25 to 80 minutes of the MiniMax slot, against 1,440
  calls/day: under 3% of one day, once.
- **Steady state:** about 1% of meetings need a split; a handful of meetings a month, 5 to 6 calls each.
- **Side effects:** parts are independent jobs, so they interleave with ordinary overflow jobs rather
  than blocking them; they share NVIDIA's three slots (review/58). Parts of one meeting should be
  admitted in time order so a partial meeting does not sit half done for hours. No free-tier cost is
  added (the route is free; the repeated agenda is tokens only).
- **Not parallel by design:** parallelizing parts would not help (1 RPM) and the sequential order keeps
  results usable on partial runs.

## 10. Rejected alternatives and open questions

Rejected: **B (agenda sections)**, **C (coarse then fine) as v1**, **a summarizing pre-pass** (an LLM
step that compresses the transcript loses the exact announcement units the locator must quote),
**splitting at the unscored sizes with a bigger part budget** (accuracy above 191,294 is unmeasured),
**a new response field now** (contract change before there is evidence), **a model-run merge** (a
second untrusted LLM step where code suffices), and **sending over-cap packets truncated** (silently
drops meeting content).

Open questions for the maintainer:

1. Should the **trigger** also drop to the scored ceiling (191,294), i.e. split the 190k to 650k band
   that is currently one unscored call? The evaluation gives the data; the default is no (over-cap only).
2. Approve the evaluation's quota (60 to 72 MiniMax calls, 1 to 1.5 hours with the route paused)?
3. Is `-3` point / `-10` point non-inferiority the right bar given 157 cases, or do you prefer a stricter
   gate with more cohort meetings?
4. Should accepted split results get the human spot check (criterion 5) before public chapters, or
   enter the normal judge path directly?
5. Confirm the recount: the maintainer-side script in section 2 is needed to turn the 0 to 6 unknown
   into a number.

## 11. Implementation sequence

1. **Done (PR 1, Refs #2651):** recount script (read-only; maintainer run pending) and the
   Worker/queue check in section 7 (multiple jobs per episode are expressible).
2. **Done (PR 1):** pure-function module `citypods/chapter_locator_split.py` (window builder, part
   prompt, merge, default-off `CITYPODS_LOCATOR_SPLIT`) with unit tests on synthetic anchors
   (duplicates, conflicts, seam, ordering, out-of-window unit rejected), and the `split` recipe key
   on `build_locator_job` (`split_window=None` default, unused by any stage; unsplit hashes and
   `LOCATOR_ROUTING_VERSION` unchanged).
3. **Done offline (PR 2, Refs #2651):** `scripts/eval_locator_split.py` builds the arm requests
   (U, S2, S3, S2-600), merges raw part responses and scores them against gold with the section 8
   pass bar; unit-tested on synthetic data. The live run (60 to 72 MiniMax calls) is NOT approved
   and has not been made.
4. Producer wiring behind a default-off setting (`CITYPODS_LOCATOR_SPLIT`), then enable after the
   pass bar. **4a done (PR 3, Refs #2651):** enqueue parts, record `locator_split`. **4b done (PR 4):**
   merge completed parts into the ordinary locator result, finalized by the existing path. Splitting is not enabled in production.

## 12. Outcome of the live evaluation (2026-11-30)

Run: `evals/chapter-locator/manual-review-v2/run_split_arms.py --execute` on the MiniMax M3.1 Flash
route, 12 meetings x arms U, S2, S3 (77 calls). Raw parts, `calls.jsonl`, `frozen-results.json`,
`scores.json` and `report.md` are in `evals/chapter-locator/results/2026-11-30-locator-split-eval/`
(re-score with `scripts/eval_locator_split.py --results <dir>/frozen-results.json`).

| Arm | Valid meetings | Recall | False-anchor rate | vs unsplit (95% CI) | Seam recall |
|---|---|---|---|---|---|
| U (unsplit) | 11/12 | 65.1% | 1.1% | n/a | n/a |
| S2 | 11/12 | 74.3% | 11.9% | +9.2 pts (-21.7 to +38.9) | no seam cases |
| S3 | 10/12 | 64.2% | 15.9% | -0.9 pts (-39.3 to +35.5) | 33% of 3 |

Pass bar: failed on validity (needs 12/12; MiniMax returned schema-invalid or non-JSON responses),
non-inferiority (lower bound far below -10 pts) and seam recall (33% vs 80%). False anchors rose from
about 1% to 12-16% when split. With 12 meetings the recall interval is too wide to show a benefit.

Decision: do not enable splitting. The over-cap packets are rare (1 to 7 of 716 before the 1M
ceiling re-probe) and none has exceeded the 1M context of MiniMax or Nemotron Ultra. Keep the code
default-off and the evidence. To revisit: reopen GH#2651 and rerun with more meetings and a stricter
output-schema prompt for the part calls.

## 13. Iteration plan (2026-12-11, maintainer-directed; superseded in part by 13.2)

Original model: `deepseek/deepseek-v4.1-flash` (see 13.2 for the 2026-12-11
redirect to the three production lane models v4, MiniMax, Kimi K3.1 Pro).
Assumed 1M class window like V4 Flash per maintainer, to be verified at runtime.
compiled catalog; BeatAPI legs declare 128k and are backup only). Replaces
MiniMax for this iteration on expected quality grounds; context parity is an
assumption to verify, not a finding.

Cohorts: dev on `manual-review-v2` (v2, human gold, 39 meetings / 381 cases;
12-meeting long slice for sizing stress); test on `dataset-v3` development
split ready packets (13 with generated agendas, 8 common-input). If the test is
unsatisfactory, one more iteration may tune on v3-dev and confirm on v3-test
(16 ready packets); v3-test is not to be used for tuning before that decision.
Holdout-v1 stays untouched.

Target size: largest rejected job observed is the WP8a 709,545-estimate packet
(HTTP 400; about 1.0 to 1.13M provider tokens at observed ratios). Doubled
target is 1,419,090 estimate tokens (about 2,256,353 provider tokens at the
MiniMax worst ratio 1.59). Largest applicable route window is 1,048,576
(MiniMax M3.1 / Nemotron Ultra class). Ratio is 1,048,576 / 2,256,353 = 0.465
(about 46%). Each test meeting's allowable job context for this iteration is
its estimate times 0.465 (for example 191,294 becomes about 88,900; 124,134
becomes about 57,700). The factor is arbitrary by design: it forces every test
meeting under a doubled-worst-case budget. Recompute from the compiled catalog
at run time; if the verified deepseek-v4.1 window differs, record it here and
rescale.

Failed-job content audit first: before tuning windows, audit every failed job
for content composition (share of transcript filler versus agenda-necessary
units, repeated boilerplate, procedural sections, and any content that hurts
accuracy). Sources: the WP8a 709,545 rejection, held over-cap packets (largest
862,960), the 2026-11-30 invalid parts, and overflow-candidate failures
(HY3 12 input-too-large, Ultra timeouts/empties, Gemini-preview schema
failures). Finding that large jobs carry much unnecessary or
accuracy-harming content would favor reduction over faithful splitting.

Arm order: try the reduced-context split (arm R) first, informed by that
audit (deterministic boilerplate/filler reduction inside each window, then
time-window split per sections 3 to 5 at the R budget above). Only if R fails
its bar, fall back to full-fidelity S2/S3 at the same budget. Live calls need
maintainer approval and quota; offline budget/audit tooling first.

### 13.1 R dry-run: routes verified, audit done, reduction code built (2026-12-11)

Route verification (compiled catalog, `scripts/locator_r_budget.py --pooled-cap`):
the v4.1 pooled max is **111,616 estimate tokens** via `beatapi_deepseek_v4_1_flash_free`
(128k window less 16,384 output reserve, ratio default 1.0). The pool has no OrcaRouter
leg (NVIDIA retired its v4.1 leg, HTTP 410), so the max of the pooled v4.1 routes is
the BeatAPI 128k, not a 1M window: the 1M assumption in section 13 does not hold for
v4.1, and the v4.1 R budget targets 111,616. The v4 pooled max is 980,000 via
`orcarouter_deepseek_v4_flash_free`, but that leg is unvalidated for locator packets
(v4-flash too-large observed from 81,301; OrcaRouter's unpublished per-request prompt
cap rejected HY3 12/12), so the v4 arm measures admission as well as quality. MiniMax
recomputes to 650,738, matching `locator_overflow_max_input_tokens()`.

Content audit (repo-visible evidence; full transcripts need the maintainer state
tree/CDN): transcript units dominate (~95%+ of packet tokens); `locator_cues`
duplicates title plus evidence verbatim; ASR unit text carries whitespace noise,
filler repetition and hesitations; procedural units (pledge, roll call, recess,
adjourn, minutes approval) never hold substantive starts. Call-to-order and quorum
language is deliberately not removable (gold includes those chapters), and the first
600 s of every meeting is always kept.

Reduction code (default-off pure functions in `citypods/chapter_locator_split.py`,
tested in `tests/test_chapter_locator_split.py`): structural level (compact text, drop
cues, no content lost), boilerplate level (drop low-signal units outside the opening
window), stride level (evenly stride survivors to any keep fraction; deterministic,
global ids kept, so a reduced answer validates against its own reduced unit list).
Production derives the removal fraction from a fixed max with `removal_for_fixed_max`
(1 minus max over full, 0 when it fits).

Budget sweep (`--levels 1.0,0.75,0.5 --fixed-max 111616 --fixed-max 650738` on the
holdout-v1 packet index): at the v4.1 fixed max only 4 of 21 meetings need any removal
(41.7%, 37.1%, 10.1%, 1.1%), confirming that one fixed target would exercise removal
on only a few meetings -- hence the per-meeting multi-level sweep to find the recall
crossover. No live calls made; no transcripts fetched. Live dev run (v4.1 plus v4.0 on
v2 dev, then v3-dev test) still needs maintainer approval and quota.

### 13.2 Production-lane iteration: v4, MiniMax, Kimi K3.1 Pro (2026-12-11)

Maintainer redirect: do all iteration/development on the three
production `chapter-locator` lane models, not v4.1:

- `deepseek/deepseek-v4-flash` (pooled max 980,000 via
  `orcarouter_deepseek_v4_flash_free`; BeatAPI leg also pooled).
- `minimaxai/minimax-m3.1-flash` (pooled max 650,738 via
  `nvidia_minimaxai_minimax_m3_1_flash`; overflow trigger).
- `moonshotai/kimi-k3.1-pro` (pooled max 967,842 via
  `nvidia_moonshotai_kimi_k3_1_pro`).

v4.1 (`deepseek/deepseek-v4.1-flash`, pooled max 111,616 via BeatAPI
128k, no Orca leg) stays out of the lane (retired/reusable only) and
is not the iteration target. Fixed-max sweep on `holdout-v1` at the
three production caps needs zero removal (cohort max 191,294), so the
per-meeting 1.0/0.75/0.5 sweep still carries the crossover search.
Live R dev stays v2 dev then v3-dev test, one arm per production
model to compare quality, not just admission.

Smoke test (2026-12-11, live, 1-token Ping direct to provider):
`orcarouter_deepseek_v4_flash_free` 200 usable (healthy, lane has v4
capacity); `beatapi_deepseek_v4_flash_free` 404 `not_found` model not
available to this key (BeatAPI v4 leg dead; v4 pool still serves via
OrcaRouter); `nvidia_minimaxai_minimax_m3_1_flash` 200 with choices
(healthy); `nvidia_moonshotai_kimi_k3_1_pro` ReadTimeout at both 30 s
and 120 s (no first bytes; route slow/down, needs a dispatch-path or
longer-window recheck before R dev arms trust it). Note: the Phase 0
probe labels both 200s `request_defect/http-4xx` (it classifies on
status without the usable-choices check); the direct usable check
above is the health verdict. Live dev arms proceed on v4 (Orca) +
MiniMax; Kimi K3.1 Pro joins only after a successful ping.
Follow-up 2026-12-11: `beatapi_minimax_m3_1_flash_free` also Pinged
404 model-not-available-to-key (BeatAPI minimax leg dead too). It
lives in the compiled catalog under model key
`minimax/minimax-m3.1-flash` (BeatAPI vendor prefix) while the lane
pools `minimaxai/minimax-m3.1-flash`, so the lane selector never
matches it even were it alive -- no lane change warranted. NVIDIA
`GET /v1/models` (33 models) lists exactly one Kimi:
`moonshotai/kimi-k3.1-pro` (plus `minimaxai/minimax-m3.1-flash` and
the nemotron-3 family; no DeepSeek, no other Kimi).

### 13.3 Five-model eval set: Super VL dropped, runner ready (2026-12-11)

Maintainer named five evaluation models: v4 flash (OrcaRouter), MiniMax
3.1 flash (NVIDIA), `moonshotai/kimi-k3.1-pro` (deprioritized while its
lane stays problematic), `nvidia/nemotron-3-ultra-550b-a55b:free`, and
`openrouter/nvidia/nemotron-3.5-super-vl:free`.

Ultra verifies as a 1M-class route: 3 legs (kilo, OpenRouter, NVIDIA),
ctx 1,000,000 / hard 934,464 / out 65,536, pooled est cap 533,979 on
all three legs; the NVIDIA leg Pinged 200 usable. Super VL does not:
3 legs on a 262,144 window with a 131k-262k output reserve, pooled est
cap about 115,306 (per-leg math 62k-119k) -- below the dev cohort max
191,294 and nowhere near the 500k assumed. Per maintainer direction
Super VL is OUT of this evaluation; it is a small-context route. Final
eval set: v4, MiniMax, Ultra (+ Kimi only if its route recovers).

Runner: `run_model_arm.py` takes `--keep-fraction` (structural R at 1.0
-- compact text, no cues, no low-signal units -- plus deterministic
stride below 1.0; recorded in metadata, recipe hash, and answer).
Pilot status: the first v4 R-1.0 pilot invocation was interrupted
before completion, so no pilot results exist yet; its telemetry would
have landed outside the repo in any case. Next: one-meeting R-1.0 pilot
on v4, MiniMax, Ultra, then the per-meeting 1.0/0.75/0.5 sweep.

Pilot result 2026-12-11 (1 meeting `bfcdafa242d6f4aa`, baseline prompt,
`--keep-fraction 1.0`, route pause scope): all three models returned
valid first-attempt responses with 14/14 anchors -- v4 via OrcaRouter
(204 s, 56k prompt / 17k completion tokens), MiniMax via NVIDIA (66 s,
54k / 1k), Ultra via NVIDIA leg (126 s, 70k / 4k). Reduced packet same
across models (1,089 units, 14 agenda items, ~47k est). This UID's only
gold case carries no target agenda indices, so the pilot proves R-path
health (reduction -> valid schema answers on all three routes), not
recall. Next: the per-meeting 1.0/0.75/0.5 sweep on scored meetings.

### 13.4 12-meeting R-budget sweep (2026-12-11)

Sweep cohort: 12 meetings from `manual-review-v2` (116 scored boundary
groups across 11 scored UIDs plus `64d910657ceb47fa`; baseline prompt,
`--pause-scope route`, `FULL` vs `--keep-fraction` `1.0`, `0.75`, `0.5`).

| Model (route) | Arm | Valid | Timing recall (valid / full) | Item+timing (valid / full) | Med lat |
|---|---|---|---|---|---|
| MiniMax M3.1 Flash (`nvidia`) | FULL | 11/12 | 80.5% / 78.4% | 84.8% / 82.4% | 27.1 s |
| MiniMax M3.1 Flash (`nvidia`) | R-1.0 | 12/12 | 76.7% / 76.7% | 80.6% / 80.6% | 27.9 s |
| MiniMax M3.1 Flash (`nvidia`) | R-0.75 | 12/12 | 74.1% / 74.1% | 77.8% / 77.8% | 21.3 s |
| MiniMax M3.1 Flash (`nvidia`) | R-0.5 | 11/12 | 69.6% / 61.2% | 75.5% / 65.7% | 17.9 s |
| Nemotron Ultra 550B (`nvidia`) | FULL | 12/12 | 85.3% / 85.3% | 89.8% / 89.8% | 100.5 s |
| Nemotron Ultra 550B (`nvidia`) | R-1.0 | 12/12 | 71.6% / 71.6% | 73.1% / 73.1% | 70.7 s |
| Nemotron Ultra 550B (`nvidia`) | R-0.75 | 12/12 | 78.4% / 78.4% | 83.3% / 83.3% | 89.6 s |
| Nemotron Ultra 550B (`nvidia`) | R-0.5 | 11/12 | 67.6% / 59.5% | 67.0% / 58.3% | 71.0 s |
| DeepSeek v4 Flash (`orcarouter`) | FULL | 0/12 | n/a / 0.0% | n/a / 0.0% | n/a |
| DeepSeek v4 Flash (`orcarouter`) | R-1.0 | 7/12 | 68.6% / 41.4% | 75.8% / 43.5% | 140.7 s |
| DeepSeek v4 Flash (`orcarouter`) | R-0.75 | 8/12 | 70.9% / 48.3% | 77.5% / 50.9% | 150.4 s |
| DeepSeek v4 Flash (`orcarouter`) | R-0.5 | 6/12 | 63.5% / 34.5% | 68.4% / 36.1% | 141.1 s |

Key findings:

- **OrcaRouter `v4` admission cap & saturation:** Every `FULL` packet
  (81,301-191,705 est. tokens) was rejected by OrcaRouter's free-tier
  single-request cap (`max_ok=77,520`, `min_cap_fail=81,301`), confirming
  why `v4` cannot serve large unreduced packets. Five `R-0.5` calls also
  hit `RateLimitError` (`Free model capacity is limited right now`).
- **Why `R-1.0` dropped recall vs `FULL`:** `is_low_signal_unit` in
  `citypods/chapter_locator_split.py` drops any unit shorter than
  `R_FILLER_MIN_CHARS = 20` or matching `_BOILERPLATE_RE` (which includes
  `adjourn`) outside the first 600 s. On short-utterance / word-sourced
  meetings (`0bd43068860d23ac`: 4,793 -> 400 units; `ab1cfb601c5c94f0`:
  8,419 -> 619 units), `drop_low_signal=True` stripped ~92% of all units
  even at `keep_fraction=1.0`, removing real gold transitions (`adjourn`,
  `future agenda items`, `next meeting`) and collapsing `1.0` and `0.75`
  to identical survivor sets. On Ultra, `149e18205b342017` also returned
  only 1 anchor on its initial `R-1.0` run (76.5% -> 5.9% timing),
  driving the `R-1.0` dip below `R-0.75`.
- **Full-packet quality:** Without reduction, Nemotron Ultra (`nvidia`)
  reached 85.3% timing / 89.8% item+timing recall at 12/12 valid, ahead
  of MiniMax (`80.5% / 84.8%`, 11/12 valid, 3.7x faster at 27.1 s).

Next: fix `R` so `R-1.0` does not strip short word/utterance units or
 gold-bearing `adjourn` transitions (or separate structural-only from
 boilerplate-drop), then re-test `R-1.0` before deciding on `R` vs full
 1M-window routing.

 ### 13.5 Filler-rule fix and `R-1.0` re-test (2026-12-11)

 Root cause (verified per unit on `149e18205b342017`): all 1,703 dropped
 units came from the `len < R_FILLER_MIN_CHARS (20)` length rule; the
 procedural regex had 0 hits there. 7 of 17 gold boundaries sat on
 dropped short-transition units (`"Thank you."`, `"Appreciate it."`).
 Fix in `citypods/chapter_locator_split.py`: length is never a drop
 criterion (`is_low_signal_unit` keeps `"UM."`, `"Thank you."`, etc.),
 and the minutes-approval alternative was removed from
 `_BOILERPLATE_RE` -- gold chapters include minutes approvals
 (`9d84baa70ea96075` u00770, `b0255efe9b903f4c` u00059; 2 of 116
 groups). Pledge / roll call / recess / adjourn stay (0 gold hits in
 116 groups). Post-fix `R-1.0` drops ~0 units on transcript meetings:
 structural = compact + cue-drop only.

 Re-test (same 12-meeting cohort, `baseline` prompt):

 | Model (route) | Arm | Valid | Timing (valid/full) | Item+timing (valid/full) |
 |---|---|---|---|---|
 | MiniMax M3.1 (`nvidia`) | R-1.0 fixed | 12/12 | 79.3% / 79.3% | 83.3% / 83.3% |
 | Nemotron Ultra 550B (`nvidia`) | R-1.0 fixed | 12/12 | 84.5% / 84.5% | 87.0% / 87.0% |

 `149e18205b342017` recovered on both models (MiniMax: invalid x2 ->
 valid 11 anchors; Ultra: 1 anchor -> 13 anchors, matching `FULL`).
 Structural-tier cost vs `FULL`: MiniMax -1.2 / -1.5 pts, Ultra
 -0.8 / -2.8 pts. Stride tiers unchanged: -6..7 at 0.75, -10..23 at
 0.5 -- reduction never helps, only costs. `R-1.0` is now the honest
 structural baseline; v4 retry (27 Orca rate-limited runs) in progress.

 ### 13.6 R-1.0 set fix and token-proportioned stride (2026-12-12)

 Audit on the 12-meeting sweep cohort (transcript units rebuilt from
 the telemetry cache, gold groups from `score_model_arms`): post
 length-fix boilerplate hits are 0-9 units per meeting, but one gold
 boundary (`bb56b844c811808e` u02874, "I'll adjourn the meeting") sits
 on a unit the regex drops. So `adjourn` (and `recess`) leave the drop
 set: `_BOILERPLATE_RE` is now pledge + roll call only. `R-1.0` is now
 structural-only by construction (`drop_low_signal` defaults to
 `keep_fraction < 1.0`), and stride below 1.0 is token-proportioned:
 `keep_fraction` is a share of total packet tokens, sampled evenly, so
 the reduction tracks the input cap instead of unit count. Offline
 check: `R-1.0` keeps 100% units and tokens on all 12 meetings;
 `0.75`/`0.5` land on 0.75/0.50 token share exactly (unit counts vary
 where the kept 600 s opening dominates). Tests updated to the kept
 sets; `run_model_arm.py --keep-fraction` help now states the 1.0
 structural rule. New MiniMax + Ultra `R-1.0`/`0.75`/`0.5` sweep
 launched under this code (FULL unchanged, not re-run); v4 skipped
 this round (Orca cap + rate limits need a separate retry).

 ### 13.7 Fixed-R sweep result (2026-12-12)

 72 calls (MiniMax + Ultra x R-1.0/0.75/0.5, 12 meetings, baseline).
 FULL rows are the pre-fix runs (unchanged code path, not re-run);
 DeepSeek/v4 skipped this round.

 | Model | Arm | Valid | Timing (full) | Item+timing (full) | Agenda cover* | Med lat |
 |---|---|---|---|---|---|---|
 | MiniMax M3.1 | FULL | 11/12 | 91/116 = 78.4% | 89/108 = 82.4% | 97/108 = 89.8% | 27.1 s |
 | MiniMax M3.1 | R-1.0 | 12/12 | 96/116 = 82.8% | 94/108 = 87.0% | 102/108 = 94.4% | 33.1 s |
 | MiniMax M3.1 | R-0.75 | 12/12 | 86/116 = 74.1% | 85/108 = 78.7% | 97/108 = 89.8% | 33.4 s |
 | MiniMax M3.1 | R-0.5 | 12/12 | 85/116 = 73.3% | 72/108 = 66.7% | 92/108 = 85.2% | 25.0 s |
 | Nemotron Ultra | FULL | 12/12 | 99/116 = 85.3% | 97/108 = 89.8% | 103/108 = 95.4% | 100.5 s |
 | Nemotron Ultra | R-1.0 | 12/12 | 99/116 = 85.3% | 97/108 = 89.8% | 104/108 = 96.3% | 135.6 s |
 | Nemotron Ultra | R-0.75 | 10/12 | 41/116 = 35.3% | 40/108 = 37.0% | 42/108 = 38.9% | 108.4 s |
 | Nemotron Ultra | R-0.5 | 12/12 | 64/116 = 55.2% | 61/108 = 56.5% | 67/108 = 62.0% | 116.2 s |

 *Agenda cover (lenient): gold groups with a manual agenda link where
 the model named the same agenda item at any time (no 60 s rule).
 Item+timing above is the strict version (right item AND within 60 s).

 Findings: R-1.0 now ties or beats FULL on both models (MiniMax +4.4
 timing / +4.6 item pts with 12/12 valid; Ultra ties FULL exactly).
 Structural-only reduction costs nothing. Stride reduction only costs:
 MiniMax -8.7 item pts at 0.75, -20.3 at 0.5; Ultra collapses at 0.75
 (2 invalid + 38.9% cover, worse than 0.5 -- sampling noise on top of
 a real drop, not a ranking to trust). Reduction never helps recall.
 Decision input: route by window (Ultra FULL or MiniMax R-1.0), not
 by reduction; keep R-1.0 as the compact packet format.

 ### 13.8 S4 + bundled-judge sweep (2026-12-12) and the invalid-meeting correction

 72 calls on MiniMax (12 U + 48 S4 parts + 12 bundled judge calls,
 `evals/chapter-locator/results/2026-12-12-locator-split-eval/`):

 | Arm | Valid | Recall | Seam | False-anchor | vs U |
 |---|---|---|---|---|---|
 | U | 12/12 | 78.9% (86/109) | n/a | 0.9% | n/a |
 | S4 | 10/12 | 76.1% (83/109) | 50.0% of 4 | 20.3% | -2.8 pts |
 | S4+J | 10/12 | 76.1% (83/109) | 50.0% of 4 | 20.3% | -2.8 pts |

 The judge ran on all 12 meetings (one bundled decision call each,
 mostly high confidence) but changed almost nothing: its winners matched
 the code merge on 11 of 12 meetings, so S4+J == S4. The pass bar failed
 on validity (needs 12/12), non-inferiority lower bound, and seam.

 Correction (maintainer point): the two invalid meetings did NOT fail
 for empty parts. `64d910657ceb47fa` part 2 and `9d84baa70ea96075`
 part 2 each named one unit outside their own window (`u00021`,
 `u01130`); strict validation fails the whole part, and the merge fails
 the meeting. An empty part is legitimate -- a long chapter can fill a
 whole section, and the contract already accepts zero anchors
 (verified: `"anchors": []` validates). So the invalid verdict blamed
 the wrong cause: one bad anchor vetoed good parts, not "no anchors".

 Fix (pure, default-off, no production wiring):
 `parse_part_anchors_tolerant` drops out-of-window unit ids (and clears
 unknown `alternative_unit_id` hints) while strict errors (bad schema,
 duplicate item, non-increasing times) still raise; an empty survivor
 list is valid. Wired into `merge_arm_responses`, `obtain_part` (tolerant
 accept saves a repair call), `obtain_bundled_judge`, and the `_execute`
 revalidation. Offline re-merge of the saved S4 responses (units rebuilt
 from the local transcript cache, agendas from the frozen manifests, no
 new calls): **S4-tolerant is 12/12 valid, recall 82.6% (90/109),
 +3.7 pts vs U (95% -3.5 to +11.3)**. Pass bar: validity True,
 non-inferiority True, seam False (2/4, tiny sample), false-anchor True
 (21.1% vs U wrong-anchor 20.4%, excess 0.7 <= 5). The two recovered
 meetings each dropped exactly one out-of-window anchor from part 2.

 False-anchor shape (27 part-level extras on the 10 valid meetings): 18
 of 27 sit within 150 s of a cut (the overlap zone); the rest are far
 (up to ~2,800 s out). Quote length does NOT separate true from false
 (medians 51 vs 55 chars), and confidence does not either (both ~0.99),
 so neither is a usable filter -- both were measured and rejected.

 ### 13.9 Idea 1: double coverage with agreement-as-trust (offline design + cost)

 Proposal: extend the overlap so every transcript section sits in two
 windows, and require both windows to agree on an anchor.

 Offline analysis against the tolerant S4 sets says strict agreement
 (drop everything unagreed) would be a recall disaster: of 100 scored
 targets in valid meetings, only 3 had multi-part candidates, while 66
 hits are singletons (95.7% of claimed singletons are correct) and 16
 are disagreements the code merge already resolves 15/16 correctly.
 Strict agreement keeps ~2 + judge-saves-disagreements and drops the 66
 correct singletons. So agreement is a TRUST signal, not a filter:
 agreed pairs auto-accept (no judge call), everything else goes to the
 veto judge. This is what `merge_agreement_anchors` implements (agreed
 anchors pass, singletons + far-apart groups return as pending veto
 questions), with `collect_veto_candidates` as the shared predicate.

 New pure planner `plan_double_coverage_windows(units, 4)`: sliding
 token-space windows, width `2T / (parts + 1)`, stride half that, so each
 interior unit sits in exactly two parts (edges once); same call count
 as S4. Measured cost on the 12-meeting cohort (estimate tokens, agenda
 + 400 reserve included): total 1.16x to 1.48x of S4-300, max part up
 (e.g. `9d84baa70ea96075` 54.9k -> 72.9k). A live double-coverage sweep
 still needs quota approval (48 part calls + up to 12 judge calls) and
 is NOT run here; the planner, note (`double_coverage_part_note`), and
 agreement merge are unit-tested pure functions waiting for it.

 ### 13.10 Idea 2: veto judge with a NONE escape (offline design, no live calls yet)

 Proposal: feed single-section anchors to the decision model and ask for
 relative confidence, to filter false anchors into true ones.

 Design answer: a forced pick cannot veto, so each pending item becomes
 one `choice` question with candidate letters PLUS a final NONE option
 ("not a true start -- drop it"). `build_veto_decision` supports 1 to 25
 candidates per item (singletons become A-vs-NONE); `parse_judge_reply`
 is reused unchanged; `apply_veto_winners` drops NONE verdicts (reason
 `"judge-veto"`), takes matching candidates (`"judge-choice"`), and
 falls back to the code rule when the judge has no usable winner.

 Sizing on the tolerant S4 sets: full veto = 109 questions (still one
 bundled call per meeting); the recommended scope trusts singletons
 (95.7% correct) and veto-judges only the 22 far-apart groups -- same
 12-call cost as the S4+J sweep but strictly more powerful, because NONE
 lets the judge reject both candidates instead of picking the least
 wrong one. The veto path is wired into `run_split_arms.py` as
 `--with-veto` (`+V` buckets); its live result is in 13.11.

 Other investigated ideas and their verdicts: quote-length gate --
 rejected by measurement (medians overlap); cut-proximity veto --
 rejected as a drop rule (18/27 falses are near-cut, but so are true
 seam anchors the overlap exists for); confidence gate -- rejected
 (both sides ~0.99); agenda-order prior -- not tried (the prompt only
 promises a soft prior, so it cannot veto).

 ### 13.11 Variant A (judge every item) and a chat-model judge: neither beats D4+V (2026-12-12)

 Two maintainer-directed follow-ups on the saved parts (no part calls, judge
 calls only; the whole sweep cost $0.016):

 - **Variant A (agreement-trust).** `collect_veto_candidates(...,
   include_singletons=True)` sends every unproven item to the judge, so a
   lone claim becomes an A-vs-NONE question instead of being trusted. Wired
   as the `+A` buckets (`--with-agree`).
 - **Chat-model judge.** `--judge-transport chat` renders the same veto body
   as chat messages (`build_veto_chat_messages`) and reads the reply letters
   (`parse_chat_letters`) into the decisions answers shape. Run with
   `z-ai/glm-5.3-flash` (high reasoning, low cost), buckets `+Vc` / `+Ac`.

 Results on the 12-meeting cohort (109 gold cases; all arms 12/12 valid):

 | arm | judge scope | recall | false-anchor | wrong-anchor |
 |---|---|---|---|---|
 | U | none | 78.9% | 0.9% | 20.4% |
 | S4 | none | 82.6% | 21.1% | 19.6% |
 | S4+V | far-apart (decisions) | 82.6% | 21.1% | 19.6% |
 | S4+A | all items (decisions) | 79.8% | 21.1% | 18.7% |
 | D4 | none | 81.7% | 14.6% | 20.5% |
 | D4+V | far-apart (decisions) | 83.5% | 14.6% | 19.5% |
 | D4+A | all items (decisions) | 83.5% | 14.6% | 18.8% |
 | S4+Vc | far-apart (GLM chat) | 81.7% | 21.1% | 20.5% |
 | S4+Ac | all items (GLM chat) | 79.8% | 21.1% | 19.4% |
 | D4+Vc | far-apart (GLM chat) | 83.5% | 14.6% | 18.8% |
 | D4+Ac | all items (GLM chat) | 81.7% | 14.6% | 19.1% |

 NONE verdicts (judge chose "drop this item"): decisions judge 5/109 items
 on S4+A and 2/90 on D4+A; GLM 4/109 and 4/90; per-meeting far-apart scope
 0/22 and 2/23 on GLM. The judge still rejects very few items, so most of
 the wrong-anchor share is its choice of the wrong unit, not a dropped one.

 Verdict: judging singletons does not pay. It costs 2.8 pts of recall on S4
 (82.6 -> 79.8) and buys 0.9 pts of wrong-anchor; on D4 it is a wash
 (83.5%, wrong-anchor 18.8 vs 19.5). Trusting singletons stays the default
 (`include_singletons=False`). A chat model is a viable stand-in for the
 decisions endpoint -- GLM 5.3 flash ties it on D4 (83.5%, wrong-anchor
 18.8) at about $0.001 per meeting -- but it is not better, and S4 loses
 0.9 pts with it. Best arm stays D4+V (decisions) or D4+Vc (GLM), tied.

 Operational notes for a rerun: the free decisions endpoint answers 429 on
 bursts, so `post_json` retries 429/5xx with backoff; GLM spends reply
 tokens on reasoning before the JSON, so the chat call asks for
 `reasoning.effort=low` and 16k max tokens (empty content at 8000 on the
 largest bundles); a failed judge call leaves that meeting on the code
 merge and is retried on the next run because invalid rows are not reused.

 Frozen data, scores and the report for every arm in this section live in
 `evals/chapter-locator/results/2026-12-12-locator-split-eval/`; a
 judge-only rerun now keeps earlier buckets in the report
 (`prior_results`).

### 13.12 Strict two-part agreement and a false-anchor profile (2026-12-12, offline)

The strict intersection ("keep only items two overlapping parts both reported") had never been
scored; 13.8 only counted the singletons it would drop. It can be derived from the saved part
responses: `merge_agreement_anchors` minus the pending items, scored with section 8.

| arm | anchors kept | recall | wrong-anchor |
|---|---|---|---|
| D4 strict agreement | 24 | 18.3% (20/109) | 16.7% |
| S4 strict agreement | 3 | 1.8% (2/109) | 33.3% |

Why it fails: a part anchors an item only when the start is inside its own window, and the per-part
note says "it is fine to return no anchors", so the model does not repeat a claim in the
neighbouring window. S4's 300 s overlap is a small share of a 2 to 4 h meeting (3 agreed claims).
D4 covers every interior unit twice, yet only 24 of 112 items got two claims. Agreement also does
not filter: 4 of its 24 anchors are wrong (16.7%), against 20.5% for the full D4 merge.

Wrong-anchor classes (frozen merged anchors, 60 s tolerance, 109 gold cases):

| arm | anchors | wrong | a chapter starts there, other item | item has gold, no chapter there | item has no gold, no chapter there |
|---|---|---|---|---|---|
| U | 108 | 22 (20.4%) | 8 | 2 | 12 |
| S4 | 112 | 22 (19.6%) | 8 | 1 | 13 |
| D4 | 112 | 23 (20.5%) | 10 | 1 | 12 |
| D4+V | 113 | 22 (19.5%) | 9 | 1 | 12 |

The split adds no false anchors: unsplit U has the same profile. Almost every "false" anchor marks
a real moment. 10 of the 23 D4 wrong anchors sit on a published chapter start but carry the wrong
agenda item: two items at 12741 s and 12759 s both point at the "Adjourn" chapter at 12766 s, and
item 13 at 7434.6 s matches the chapter the human bundled to item 12. The other 12 mark items the
provider never published a chapter for: 5 adjourn/adjournment, 1 roll call, 1 minutes approval, 2
substantive hearings, 2 continued zoning cases, and 1 meeting with no scored chapter at all. Only
1 D4 anchor is a displaced time with no chapter near it.

Format-level signals (D4 part anchors: 178 anchors, 32.0% false). These separate, confidence does
not:
- anchored the part's first or last unit: 9 of 11 false;
- quote not found in the unit or its neighbours: 9 of 16 false;
- no title word in the quote/unit: 43.9% false, against 17.6% at 40 to 80% overlap;
- procedural item title: 52.6% false;
- unit text above 400 chars: 3 of 3 false;
- item in the last 10% of the agenda: 52.6% false;
- confidence 0.95 or more: 29.6% false, and below 0.95 is worse. Confidence carries no signal.

Disagreement is already handled: 45 far-apart groups, gold among the candidates in 34, the code
rule picks 32, earliest 28, latest 5. Earliest-wins is not better even though gold is an item's
first discussion.

Post-filters on the frozen anchors all trade about one hit for one false anchor, so none is
adopted: drop procedural items 89 to 80 hits and 23 to 16 wrong; enforce item order 84/18; drop
anchors under 30 s apart 75/22.

Rerun (offline; reads the cached transcripts and the saved part responses):

```text
python evals/chapter-locator/manual-review-v2/analyze_false_anchors.py \
    --results evals/chapter-locator/results/2026-12-12-locator-split-eval --arms D4 S4 U
```

Open questions for the maintainer (do not decide these in code):
1. Should the locator emit a chapter for an administrative item (adjourn, roll call, minutes,
   reports) when the provider publishes none? That is 12 of D4's 23 wrong anchors.
2. The score counts a right time on the wrong item as a false anchor. An item-attribution rule
   would move 10 of the 23.

### 13.13 Repairing wrong labels: word, order and judge checks (2026-12-12, offline + 12 judge calls)

The §13.12 open question 2 (right time, wrong item) was tested three ways. A chapter keeps its
time; only its title can change. Tool:
`evals/chapter-locator/manual-review-v2/relabel_anchors.py`.

Rules tested
- **Word check.** If the claimed item's title words are absent from the transcript near the
  anchored unit and exactly one unanchored item's words are present, move the chapter to it.
- **Word + order check.** The same, allowed only when the new item's agenda index fits between
  the items anchored before and after it in time.
- **Judge check.** One chat-judge call per meeting (GLM 5.3 flash, 12 calls) asks, for every merged
  anchor, which agenda item truly starts at that time. Options are the claimed item, the items
  whose words match the nearby text, and NONE.

Result (D4: 112 chapters, 89 hits of 109, 23 wrong):

| rule | chapters | hits | wrong |
|---|---|---|---|
| base (code merge) | 112 | 89 | 23 (20.5%) |
| word check | 112 | 88 | 24 (21.4%) |
| word + order | 112 | 89 | 23 (20.5%) |
| drop administrative titles | 102 | 82 | 20 (19.6%) |
| drop short administrative (<60 s) | 104 | 84 | 20 (19.2%) |
| judge relabel | 109 | 87 | 22 (20.2%) |

S4 and U move the same way (S4 word 89/23, judge not run; U word 85/23).

Why the word check cannot work. A meeting rarely says the agenda item's own title words: the
clerk reads a case number, not the ordinance title. With the anchored unit plus eight units of
text, the claimed item's words are absent for only 2 of 89 right anchors and 9 of 23 wrong
ones. Presence is the norm, so absence does not mark a wrong label. Where the words are absent,
the competing item's words are usually absent too. The check fired on 1 to 3 anchors per arm and
lost a hit.

Why the judge cannot work either. It answered "keep the claimed item" on 106 of 109 questions and
NONE on 3. Of those 3, 1 was a wrong label and 2 were right chapters (b713de3 item 3 at 5766 s,
eb5eb0ee item 6 at 3941 s). Its two attempted moves (bb56b844 item 4 to 5, eb5eb0ee item 12 to 14)
were rejected because the target item already had a chapter. Two cases never had the right item on
the option list, because the title words gave no match (21451e2 item 2 at 04:42, 3fd0769 item 2 at
03:19; both offered only NONE). In the one case where the true owner was offered (cbdae79 item 13
at 123:55, option B = item 12) the judge kept the wrong label anyway.

So a wrong label is not repairable from title words or from this judge. It comes from the locator
choosing the wrong item out of the agenda, the same failure the unsplit run makes at the same rate.

Administrative markers (14 of the 23). 12 have no published chapter at the time (5 adjourn, 1 roll
call, 1 minutes, 2 hearings, 2 continued cases, 1 meeting with zero published chapters) and 2 sit on
the Adjourn chapter with the wrong item. Their effect is small but real: each extra chapter ends the
previous chapter's span early and adds a title tile the publication set does not have. A title
filter costs more than it saves, because gold publishes adjourn and call-to-order chapters in other
meetings: dropping administrative titles removes 7 hits for 3 wrong, and a 60 s span limit removes
5 hits for 3 wrong. The judge veto does not touch them either (§13.12: D4+V class split 9/1/12).

Rerun (offline; `--judge chat` makes the 12 calls, `--judge replay` reuses them):

```text
python evals/chapter-locator/manual-review-v2/relabel_anchors.py \
    --results evals/chapter-locator/results/2026-12-12-locator-split-eval \
    --arms D4 S4 U --text-after 8 --judge replay
```

### 13.14 Why the split adds few false anchors (2026-12-12, offline)

Question raised by the maintainer: why did the single-meeting packet not create these false anchors
when the split does? It mostly does. The item-level diff against the unsplit arm (U) puts the size
of the split's own share at 5 of D4's 23 wrong anchors. Tool:
`evals/chapter-locator/manual-review-v2/compare_unsplit_split.py`.

Claim density per hour of transcript actually seen (a part re-sends overlap text, so a split run
sends more minutes than the meeting has):

| arm | parts | part anchors | coverage | anchors per hour seen |
|---|---|---|---|---|
| U (one packet) | 12 | 108 | 1.00x | 2.9 |
| D4 (double coverage, 4 parts) | 48 | 178 | 1.59x | 3.1 |
| S4 (4 parts, 300 s overlap) | 48 | 147 | 1.08x | 3.7 |

Item-level diff against U, scored on gold:

| arm | same spot as U | moved | added | dropped | new wrong anchors | moved to right |
|---|---|---|---|---|---|---|
| D4 | 100 (82 right, 18 wrong) | 3 (1 right) | 9 (6 right) | 5 | 5 | 1 |
| S4 | 95 (80 right, 15 wrong) | 7 (2 right) | 10 (8 right) | 6 | 7 | 2 |

Where D4's 23 wrong merged anchors come from:

- **18 sit where U also put them** (11 claimed by one part, 4 far-apart pairs the merge
  resolved to the same spot, 3 claimed by two parts at the same spot). These are not split
  artifacts: the same claim, at the same unit, with the same wrong label or missing published
  chapter as §13.12/§13.13.
- **3 are items U never anchored at all** (S4: 4).
- **2 are items U anchored elsewhere** and the merge moved into a wrong spot (S4: 5).

The split's own channels, all measured small:

1. **Local best fit.** A part sees 1/4 to 1/2 of the meeting and the whole agenda,
   and the part note says to anchor only starts inside the window. An item the model
   recognises but whose true start is outside the window gets the nearest plausible unit
   inside it. Density shows this: S4's small parts claim 3.7 anchors per hour seen against
   2.9 for the full packet, and 10 items U never anchored.
2. **Edge claims.** 9 of 11 part anchors on a part's first or last unit are false (§13.12): the cut
   took the real start out of the window and the boundary unit became the anchor.
3. **Merge decisions.** 45 far-apart groups: gold is among the candidates in 34, the code rule takes
   32, so at most 2 anchors are lost to the merge where the right candidate was available. Earliest
   and highest-confidence rules are not better (§13.12).
4. **Overlap does not confirm.** Only 24 of 112 items got two claims in D4, and where
   both parts made the same local fit, agreement confirms the wrong spot (18 of the 23 above
   include such a claim).

One tweak was measured on the frozen anchors: drop a lone claim that sits on a part's first or last
unit (a lone claim always survives the merge, so it is the only place an edge rule can act). It
removes 2 anchors in D4 and 2 in S4, and all 4 are right, so it costs 4 hits and removes 0 wrong
anchors. The false edge claims always arrive inside a two-part group, where the merge already has a
choice.

So the split does not create the false-anchor population. It adds about one anchor per 20 claims,
mostly at window edges, and it inherits the rest from the single call: the label choice (right time,
wrong item) and the items with no published chapter. Mitigating the inherited part is a policy or
product question (§13.12 open questions); the edge share has no cheap fix left in the merge.

Limit of this cohort: every one of the 12 meetings fits in a single call, so the split is measured
where it is not needed. The largest part packet sent was 39,211 estimated tokens against the
191,294 scored ceiling (5 times smaller), and the whole meeting is about 100k. The route cap itself
is 650,738 estimated tokens (`locator_overflow_max_input_tokens()` from the compiled catalog), so
production still sends 191k to 650k meetings as one unscored call. The unsplit arm therefore has an
advantage here that it cannot have above the cap, where no single call exists at all. Equality on
this cohort is a floor, not a proof: the design still has to be scored on real over-cap meetings,
which carry no gold labels (§8 criterion 5). The first such run is §15.

Rerun (offline, no model call):

```text
python evals/chapter-locator/manual-review-v2/compare_unsplit_split.py \
    --results evals/chapter-locator/results/2026-12-12-locator-split-eval
```

### 13.15 First run on real oversized meetings (2026-12-12, live, no gold)

The scored cohort is capped at 191,294 estimated tokens, so the split had never run on a meeting
sized like the ones it exists for. The 12-meeting split cohort is itself a subset of
`evals/chapter-locator/holdout-v1` (23 packets, 15,288 to 191,294 estimated tokens, provider gold
plus a human crosswalk), so the large-meeting set was scored before — at the single call, and only
up to that ceiling. This run does that on two meetings from the durable archive. The
route cap is now **650,738** estimated tokens, so the population splits in two again: above the cap
(no single call exists), and 191,294 to 650,738 (production sends one unscored call today).

Selection: 4,738 archive episodes have accepted agenda items and a transcript; 380 run 4 hours or
more. Sizing the 40 longest found 2 above the hard cap:

| uid | title | hours | agenda items | estimated tokens | single call |
|---|---|---|---|---|---|
| `56450832da0ac0fe` | City Council Meetings – Oct 18, 2012 | 11.7 | 14 | 709,545 | over cap (skipped) |
| `1d3412d84968b853` | City Council Meetings – Jun 28, 2018 | 14.3 | 42 | 510,589 | sent (1 call) |

Run (production path, production routes; both parts land on MiniMax M3.1 Flash above 76k):

| uid | arm | parts | valid parts | anchors | merge conflicts | wall time |
|---|---|---|---|---|---|---|
| `56450832da0ac0fe` | split | 5 | 5/5 | 11 | 3 | 105 s total |
| `1d3412d84968b853` | split | 3 | 3/3 | 11 | 0 | 58 s total |
| `1d3412d84968b853` | single | 1 | 1/1 | 27 | — | 34 s |

Neither meeting has gold labels, so the only automatic check is timing against the provider's own
published chapters (60 s tolerance, 47 and 40 chapters): 10 of 11 split anchors land on a published
chapter start on both meetings, and 11 of 27 for the single call. That is a reference, not a score:
a published chapter at that time can belong to another item (§13.12).

The shape difference is the interesting result and needs the hand score:

- On `1d3412d84968b853` the single call put 16 of its 27 anchors inside one 250-second window
  (01:55:27 to 01:59:38) on consent-hearing items, following the clerk reading the list. The split
  put one anchor there (item 27, the composite consent item) and spent its 11 anchors on other
  items. The single call also gave two consent items 82 to 255 seconds of spread; the split gave the
  same items one start each.
- The split's 3 disagreements on `56450832da0ac0fe` are items 5 and 6 (a second location in part 5)
  and item 13 (a 0.18-confidence claim the code rule rejected).
- Part 4 of `56450832da0ac0fe` returned no anchor at all, which the contract allows: that hour held
  no item start the model accepted.

Hand-scoring sheet:
`evals/chapter-locator/results/2026-12-12-oversize-split/scoring-sheet.md` — one row per anchor with
the item, the predicted time, the nearest published chapter, and the transcript text. A reviewer
marks each row true or false; that verdict is the first accuracy number for a split on a meeting
that genuinely needs one.

Tools: `evals/chapter-locator/manual-review-v2/run_oversize_split.py` (production split and, where
it fits under the cap, the single call; `--dry-run` plans windows without a model call) and
`build_oversize_scoring_sheet.py`. Rerun:

```text
python evals/chapter-locator/manual-review-v2/run_oversize_split.py \
    --uid 56450832da0ac0fe --uid 1d3412d84968b853 --mode both \
    --out evals/chapter-locator/results/2026-12-12-oversize-split
python evals/chapter-locator/manual-review-v2/build_oversize_scoring_sheet.py \
    --results evals/chapter-locator/results/2026-12-12-oversize-split \
    --out evals/chapter-locator/results/2026-12-12-oversize-split/scoring-sheet.md
```

The same anchors are also served as an interactive page for scoring:
`oversize_review_server.py` plus `oversize_review_app.html` (stdlib only, no dependency). It plays
the meeting audio from 20 s before each anchor, shows the transcript around the anchor and the
agenda evidence for the claimed item, and writes a `verdicts.json` next to the results. A run on
2026-12-12 was reachable through a temporary `cloudflared tunnel --url` (quick tunnel, no account);
the quick-tunnel service rate-limits bursts with HTTP 429, so start it after a short retry loop.

**The public audio host does not honour byte ranges.** A request with `Range: bytes=0-2047` to
`audio.citymeetings.fyi` answers `200` with the whole object (645,588,327 bytes for
`1d3412d84968b853`) and no `content-range`, although it still advertises `accept-ranges: bytes`.
A browser that seeks into such a response plays about one second and then stalls, because the
bytes it needs are far beyond what has arrived. So the page does not link the CDN directly: the
server copies each meeting once into an audio cache (`--audio-cache`, default `/tmp/review-audio`,
about 0.5-0.65 GB per meeting) and shows the copy progress. Two smaller details from the same run:
the host answers `403` to `urllib` without a `User-Agent`, so the copy sends one, and the same
episode can appear in more than one source, so the server prefers the record whose audio object is
verified.

**Playback uses short clips, not the whole file.** Serving the local copy with real `206` responses
still stalled about one second after a seek in a real browser: the media element streams a 600 MB
response through the quick tunnel, and the tunnel does not carry that stream. Measured on the same
run: a `206` with `content-range: bytes 25908000-25908199/645588327` arrives correctly through the
tunnel, and `ffmpeg` decodes 20 s from the tunnel at offset 3600 s in 5.6 s, so the range support
itself is sound; the large streaming response is what fails. The server therefore cuts a clip from
the local copy with `ffmpeg -ss <start> -t <length> -c copy` (0.1 s per clip, 1.5 MB for 2 min) and
serves that as one small file (`/api/clip/<uid>?start=<s>&length=<s>`, cache `--clip-cache`, default
`/tmp/review-clips`). The page offers a 1 min, 3 min or 10 min clip that starts 20 s before the
anchor, so the listener hears the transition into the item.

**The clips are re-encoded, because a phone on cellular stalls where a desktop does not.** A
stream-copied clip keeps the source bitrate (about 100 kbit/s, 12.5 KB/s, 2.25 MB for 3 min): a
link that delivers less than that plays the first buffered second and then waits forever. Each
clip is therefore decoded and re-encoded as mono AAC at 40 kbit/s (about 5.2 KB/s, 313 KB for
1 min, 935 KB for 3 min), which is clear for speech and survives a weak link. Measured on the
served page, all through the same quick tunnel: Chrome with an iPhone profile at 10 KB/s played a
60 s clip from 2.8 s to 35.8 s with no stop, and the whole clip was buffered at 27 s; WebKit with
the `iPhone 13` profile played from 1.6 s to 19.8 s with no error, and 20 s of audio played in
20 s. So the earlier one-second stop was not the tunnel, the range support or Safari; it was the
bitrate against the link. The page also shows the player state under the controls (`player:
playing, 3.4 s of 60 s, 60 s buffered`), so a stall or a browser block is visible instead of silent.

**Two times, two labels (2026-12-12).** The page shows two clock values per anchor and they were
unlabelled, which made the scoring question unclear: which time does the verdict apply to? The
value under test is the **marker**, the model's predicted start for the claimed agenda item
(`start_seconds` in `merged.json` / `anchors.json`), drawn in a blue box. The other value is a
**provider chapter**: the published chapter whose start is nearest to the marker, printed with its
own clock time, its signed gap to the marker ("25 s before the marker"), and, when the marker does
not sit on that start, the chapter the marker falls inside with that chapter's span. Both are
reference for the verdict: a chapter at the marker time can belong to a different item (§13.12), and
the two meetings publish 47 and 40 chapters for 14 and 42 agenda items, so most items have no
chapter of their own. The scoring sheet uses the same words ("marker (item start)", "gap").

**The audio clock is the marker clock (2026-12-12).** A reviewer reported that the marker time and
the transcript did not line up. Two faults, both display-only, and the timestamps themselves are
sound. First, unit ids are one-based (`u00001` is the first unit) and the page read the suffix as a
list position, so it drew the transcript of the unit *after* the marker: an anchor at 02:40:54
showed text that starts at 02:41:00 (`56450832da0ac0fe`, item 11, `u10050`). The scoring sheet had
the same lookup. Second, the player counts seconds from the start of the clip, so nothing on the
page ever showed the meeting time being played. The page now prints the meeting time under the
player ("meeting 02:40:43 (marker in 11 s)"), the clip window, and a meeting time on every
transcript line; the sheet uses the same lookup.

A marker time is a position in the audio the page plays, on the served timeline. The word sidecar
declares `basis: served`, its last segment ends at 51,649.22 s against a 51,649.59 s audio
duration, and the provider chapter "Citizen Communications: General" at 5,350.9 s lands on the
transcript's "Let's go to Citizens Communication". Decoding the served audio from 9,634 s and
transcribing that clip independently gives "Item number 82, case MPA-2012-0028.01" at 9,654.5 s for
a marker of 9,653.78 s.

The verdicts turn into a score with
`evals/chapter-locator/manual-review-v2/score_oversize_verdicts.py` (offline): per arm and per
meeting it counts true, false and unsure, gives the correct and wrong shares over the judged
anchors, splits the false anchors into "right time, wrong or unpublished item" (within 60 s of a
published chapter start) and "wrong time", and lists the items both arms anchor together with the
verdict on each. It reads the keys the page writes (`<uid>:<arm>:<item>:<unit_id>`) and writes
`summary.md` next to the results.

```text
python evals/chapter-locator/manual-review-v2/oversize_review_server.py \
    --results evals/chapter-locator/results/2026-12-12-oversize-split --port 8787
cloudflared tunnel --url http://127.0.0.1:8787
python evals/chapter-locator/manual-review-v2/score_oversize_verdicts.py \
    --results evals/chapter-locator/results/2026-12-12-oversize-split
```

### 13.16 The hand score on the two oversized meetings (2026-12-12)

All 49 anchors were hand-scored against the audio (22 split, 27 single). Verdicts:
`evals/chapter-locator/results/2026-12-12-oversize-split/verdicts.json`, score:
`summary.md` from the same directory.

| arm | anchors | scored | true | false | correct |
|---|---|---|---|---|---|
| split, `1d3412d84968b853` | 11 | 11 | 8 | 3 | 72.7 % |
| single, `1d3412d84968b853` | 27 | 27 | 26 | 1 | 96.3 % |
| split, `56450832da0ac0fe` | 11 | 11 | 11 | 0 | 100 % |
| split, both | 22 | 22 | 19 | 3 | 86.4 % |

`56450832da0ac0fe` has no single arm: 709,545 estimated tokens is over the 650,738 route cap, so
no single call exists for it. That is the population the split exists for.

**Precision alone hides the main difference: coverage.** On `1d3412d84968b853` the single call
anchored 27 of the 42 agenda items and the split anchored 11. The split adds one item the single
call missed (39) and drops 17 that it found (9, 16–20, 22–25, 30, 33–37, 41), and the reviewer
marked every one of those 17 single anchors true. So the two arms differ less in where they put
a start than in how many items they start at all. An item with no anchor is not scored, and the
score is precision over emitted anchors, not recall against a gold item list.

The scorer now prints that second number. Taking the hand-true anchors as the confirmed item starts,
27 items are confirmed on `1d3412d84968b853`: the single call covers 26 of them (96.3 %) and the
split 10 (37.0 %). The split's 17 misses are 16 items it never anchors and item 11, where its own
anchor is 71 s out. The single call's one miss is item 39, which only the split found. On
`56450832da0ac0fe`, 11 items are confirmed and the split covers all 11. The same section lists any
item a reviewer marked true at two times more than 120 s apart, because only one of those can be the
start: item 26 is the one such case in this run.

Where both arms anchor the same item (10 items) they agree closely: identical on items 0, 1, 21, 32
and 38; +6 s on 27, +8 s on 10, +40 s on 40, −71 s on 11, +191 s on 26. So the split does not
invent a new start for a shared item; it shifts a few, and it emits far fewer.

Three verdict pairs do not fit one 60 s rule and need a decision before this score is final:

- item 11: split 5,280.0 s is 71 s before the single anchor and the published chapter at 5,350.9 s.
  Marked false, correctly: a real early anchor.
- item 27: split is 6 s after the single anchor, which was marked true; the split was marked false.
- item 40: split is 40 s after the single anchor, which was marked true; the split was marked false.
- item 26: split is 191 s after the single anchor and both were marked true; 191 s cannot sit inside
  one 60 s window twice.

Items 27 and 40 were scored while the transcript box showed the unit after the marker (§13.15), so
that pair is suspect. Item 26 was scored after the fix.

**A number in this section is a position in the parsed agenda list, not a printed agenda number.**
The printed agenda starts a new number series in each section: on `1d3412d84968b853` the Consent
Agenda is 1–71, the zoning cases print as 73, 95, 97–99, 101–110, and the second readings as
82–84, 88 and 92, so the same number appears in more than one section and none of them names a row.
The page and the scoring sheet therefore print the list position plus one, as `agenda row N of 42`,
with the printed ref when the parser found one. Item 27 here is **agenda row 28** (the Consent
Agenda composite including approval of minutes and items 1–71), item 26 is **row 27**
(Smoot/Terrace Park Historic District rezoning, C14H-2018-0013, printed ref 110), and item 40 is
**row 41** (Chalmers Court East plan amendment, NPA-2018-0002.01, printed ref `No. 19990513-70`),
which sits directly before row 42, the separate Chalmers Courts East rezoning (C14-2017-0050.SH).
A reader who looks for "item 40" in the agenda finds two different Chalmers Courts East rows and
neither of them carries that number, which is what made the row hard to find.

**Finding a row to re-score (`clips-v11`).** The page reads a link of the form
`https://<tunnel>/#<uid>/<arm>/<row>` and opens that anchor, and the header has an `agenda row` box
with a Go button. It writes the same hash as you move, so the address bar always names the row on
screen. Checked in headless Chrome at a phone width: the links open the named arm and row (split 28
at 01:54:05, split 41 at 03:33:00, split 27 at 02:02:49, single 27 at 01:59:38), and a row the arm
does not anchor says `no split anchor on agenda row 99 in this meeting` under the audio bar instead
of moving. The opening hash must be read before the first render, which rewrites it: a first load
that ignored its own hash was the first version of this change. Verdict keys keep the zero-based
list position (`<uid>:<arm>:<item>:<unit_id>`), so the numbers on screen changed and the score did
not.

**The 60 s window overlaps its neighbours on most of the dense block.** Of the 26 gaps between
consecutive confirmed starts on `1d3412d84968b853`, 16 are under 120 s, and the smallest are 7.5,
8.6 and 10.3 s. Where two confirmed starts are 8 s apart, one marker sits inside both windows, so a
single anchor can be "true" for two different items. That is how 13 anchors 7 to 29 s apart on
consent items all passed. Against the provider's chapters, the median true anchor sits 34.8 s from
the nearest chapter start on the 14.3 h meeting and 17.9 s on the 11.7 h one, so most true
anchors do not land on a chapter start; a published chapter is not a stand-in for a gold item start
here.

**The card names the other arm.** Re-scoring an item that both arms anchor used to mean opening two
links and remembering the first time. The card now prints, under the chapter lines, what the other
arm says for the same item: its marker, its signed gap to the one under test, its unit id and its
current verdict (`other arm · single · marker 01:53:58 (6 s earlier than this marker, u02848) ·
marked true`). The row read is the first other arm that has the item, so the wording on the 11.7 h
meeting, which has no single call, is absent. The payload gained `unit_id` for this line.

Open questions for the maintainer (resolved 2026-12-13):

1. Items 27, 40 and 26 (agenda rows 28, 41 and 27): re-scored on the page; verdicts stand as
   recorded. Row 12 (index 11, Citizen Communications) is an acceptable near-miss — 70.9 s before
   its own confirmed start, one cue early — and is not counted as wrong. Row 41 (index 40,
   Chalmers Court East plan amendment) is a confirmed error. Row 28 (index 27, consent composite)
       stays false: its marker is 6.2 s from the single arm's true anchor but names a different
    moment.
   Precision stays 19 of 22 (86.4 %); the "21 of 22 if flipped" case does not apply.
2. Should an item with no anchor count as a miss? Yes — coverage is now reported beside precision,
   and the 14.3 h meeting shows 10 of 27 (37.0 %) against 26 of 27 (96.3 %).
3. Items 33–37 and 16–25 start 10 to 20 s apart. Inside such a block a 60 s tolerance marks
   almost any anchor in the block true. Is 60 s still the right window there? Open: the maintainer
   has not changed the window; 60 s stays the rule for this run.

### 13.17 Where the split's lost items and false anchors come from (2026-12-13)

Offline reading of the saved parts of the 2026-12-12 run: no new model call, no change to the score.
`python evals/chapter-locator/manual-review-v2/analyze_oversize_parts.py --results
evals/chapter-locator/results/2026-12-12-oversize-split` prints every number below.

**The 17 coverage misses are one block, not 17 misses.** Every confirmed start except row 10
(02:17:07) sits inside one 4-minute consent walk-through: 16 rows between 01:55:27 and 01:59:38,
with gaps up to 66 s, in the order 34, 35, 36, 37, 17, 38, 18, 19, 20, 42, 21, 23, 24, 25, 26, 27.
The split anchors one of those 16 rows: row 27 (Smoot/Terrace Park) at 02:02:49, 191 s after the
row's confirmed start of 01:59:38. Everything else it emits there is the single composite anchor
at 01:54:05 on row 28 (“do you want to do the consent agenda on zoning planning?”). So the arms
differ on one motion: the single call follows the per-item calls, and the split treats the block
as the one composite row that the parser also lists. Inside a 250 s span the 60 s window cannot
separate the rows, so 16 of the single call's 27 true anchors are also interchangeable with each
other under that rule.

**Part 2 of the 14.3 h meeting returned nothing, and the loop accepted it.**

| part | window | confirmed rows inside | split anchors | reply |
|---|---|---|---|---|
| 1 | 00:00:00–04:01:49 (4.0 h) | 23 | 7 | 440 completion tokens, 22.8 s |
| 2 | 04:01:49–07:57:48 (3.9 h) | 0 | 0 | 6 completion tokens, 12.6 s |
| 3 | 07:57:48–14:20:49 (6.4 h) | 4 | 4 | 351 completion tokens, 34.5 s |

Part 2 saw 257,512 prompt tokens and answered with 6 completion tokens, with `error: null` and
`dropped: []`. A 6-token reply matches an empty `{"anchors": []}`; the run saves the usage and not
the reply text, so the wording is not quotable. No confirmed row lies in that window, so coverage
does not move, but 3.9 h of the meeting (28 % of it) was scored by a reply that said nothing, and
nothing in the run flagged it. Part 4 of the 11.7 h meeting did the same: 6 tokens, 0 anchors,
1.8 h. A part that returns no anchor is not evidence that no row starts there.

**Of the three false split anchors, one is a real error.** Each is measured against the same
60 s rule the scorer applies to the anchors it calls true:

- row 12 (Citizen Communications), 01:28:00 against a confirmed 01:29:11: 70.9 s before its own
  start, so outside the window. A real miss: the marker sits on the chair's cue “let's go on into
  citizens' communication”, one cue early.
- row 28 (consent composite), 01:54:05 against a confirmed 01:53:58: 6.2 s after the anchor the
  same reviewer marked true on the single arm. Inside its own window, so by the stated rule it is
  true; the two verdicts cannot both hold.
- row 41 (Chalmers Court East plan amendment, NPA-2018-0002.01), 03:33:00: 39.9 s after its own
  confirmed start of 03:32:20 (the single anchor, marked true), and 5.1 s after the publisher's
  chapter “Item 129”, a number that is not this item's. Inside its own window too.

Re-score (2026-12-13): row 12 stays an acceptable near-miss (not counted wrong), row 41 is a
confirmed error, and row 28 stays false — its marker is 6.2 s from the single arm's true anchor
but names a different moment, so the pair is a genuine case the 60 s rule does not catch rather
than a
bad marker. Precision stays 19 of 22 (86.4 %); the "21 of 22 if flipped" case does not apply. The
run's only plainly wrong-item anchor is still the single call's row 31 (14:05:32): 0.5 s from the
chapter “Item 100 (Part 1 of 2)”, no confirmed start for its own row, and the speaker asks about
Ferguson Crossing.

**What this says about the split.** The split did not add time errors: one of its 22 anchors is a
genuine early cue, and the other two sit 6.2 s and 39.9 s from anchors the same reviewer accepted.
Its loss is content, in two places: the consent walk-through collapsed to one anchor, and one part
in eight returned an empty reply that the run took as a valid answer. A retry on an empty part would
not change coverage here, because that window holds no confirmed row, but it is the only silent
failure in the run. Decisions (2026-12-13):

- Empty part: retry on a different model when one is available; if the retry is also empty, flag the
  part as un-scored instead of recording it as a valid zero-anchor answer. The 6-token reply is not
  evidence that no row starts in that window.
- Consent block: one composite row (row 28) is preferred and accepted; 16 separate rows are also
  acceptable. The split's collapse to the composite row is not a bug under this choice, and row 28
  stays a single agenda item rather than being split into 16.

### 13.18 Empty-part Nemotron Ultra check & Option B pool routing (2026-12-13)

- **Empty-part verification (`nvidia_nemotron_3_ultra_550b_a55b_free`)**: re-running the two
  0-anchor split parts (`56450832da0ac0fe` part 4: 330,227 prompt tokens, 2,023 completion / 2,020
  reasoning tokens, 51.11 s; `1d3412d84968b853` part 2: 354,088 prompt tokens, 11,286 completion /
  11,283 reasoning tokens, 368.22 s) returned `{}` on both with explicit reasoning confirming zero
  agenda-item starts in either window.
- **Re-enabled Nemotron Ultra across `chapter-locator` (Option B)**: added
  `nvidia/nemotron-3-ultra-550b-a55b:free` to `llm_lanes.chapter-locator` in
  `config/site_config.yml` (recompiled `workers/llm-dispatch-v2/src/ingress_reservations.json`) and
  pooled it after the primary in `select_production_locator_models` up to
  `LOCATOR_NEMOTRON_MAX_INPUT_TOKENS` (522,550 est. tokens), preserving `models[0]` and existing
  recipe hashes (zero catalog backfill).
- **Empty-part cross-model verification in split flow**: `merge_split_parts` now reports
  `empty_parts`, and `_drive_locator_split` calls `resolve_empty_split_parts` to dispatch one
  alternate-model verification job (`verify_empty_split_part_job`, excluding the model that returned
  empty) before accepting a 0-anchor split part.

### 13.19 Split-design refinement experiments (2026-12-13)

Live experiments via `/usr/local/bin/citypods-env` on `1d3412d84968b853` (510,589 est. tokens, 27
confirmed starts) and `56450832da0ac0fe` (709,545 est. tokens, 11 confirmed starts):

| Experiment | Meeting | Anchors | True | False | Precision | Coverage | Notes |
|---|---|---|---|---|---|---|---|
| MiniMax `191k` (3 parts, baseline) | `1d3412d84968b853` | 11 | 8 | 3 | 72.7% | 37.0% | Missed 16-item consent block in part 1 |
| MiniMax `350k` (2 parts) | `1d3412d84968b853` | 8 | 7 | 1 | 87.5% | 25.9% | Larger parts reduced coverage further |
| MiniMax `191k` + prompt guard | `1d3412d84968b853` | 16 | 9 | 7 | 56.2% | 33.3% | Extra prompt guard hurt precision |
| Nemotron `191k` (`reasoning: off` + guard) | `1d3412d84968b853` | 8 | 6 | 2 | 75.0% | 22.2% | Fast (19–30 s/part) but recall collapsed |
| Nemotron `191k` part 1 (`reasoning: on`) | `1d3412d84968b853` | 31 | 22 | 9 | 71.0% | 81.5% | Found 22/23 part-1 confirmed items (337.2 s) |
| Nemotron `191k` part 1 + MiniMax part 3 | `1d3412d84968b853` | 32 | 26 | 6 | 81.2% | 96.3% | `_pick()` resolved 3 pulled-item conflicts; matches single-call 96.3% coverage |
| MiniMax `191k` (5 parts, baseline) | `56450832da0ac0fe` | 11 | 11 | 0 | 100.0% | 100.0% | Baseline |
| MiniMax `400k` (2 parts) | `56450832da0ac0fe` | 13 | 10 | 3 | 76.9% | 90.9% | Larger parts degraded both precision and coverage |

Offline `R-1.0` structural compaction saved only 1.3% on `1d3412d84968b853` (510,589 -> 504,150)
and 0.3% on `56450832da0ac0fe` (709,544 -> 707,552). Conclusions: keep `SCORED_CEILING = 191,294`,
keep Nemotron Ultra reasoning ON for `chapter-locator`, do not add the extra prompt guard to
`split_part_note`, and rely on the pooled MiniMax + Nemotron Ultra routing with empty-part
cross-model verification. Also hardened `parse_chat_letters` for `None` content.
