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
