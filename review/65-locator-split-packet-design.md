# 65 — Split scheme for chapter-locator packets above the largest route's input capacity

Status: **will not implement for now (2026-11-30).** The design and the default-off code (PRs 1 to 4)
stay merged as history. The live evaluation ran 2026-11-30 and failed the section 8 pass bar (see
"Outcome" below); splitting is not enabled and no rollout is planned. No meeting has exceeded the
1M-token context of MiniMax or Nemotron Ultra, so the capability is not required today. Reopen if a
packet is held as deferred for being over the route-derived cap. Issue: [GH#2651](https://github.com/BashfulBits/city-meeting-podcasts/issues/2651).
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
