# 68 — Split scheme for r6-moments packets the Worker refuses

Status: **L2 — designed, not development-ready.** No code in this change.
Do not implement until the evaluation in section 8 passes and the
maintainer approves the live-call budget. Key decisions were taken
by the maintainer on 2026-12-14: split-if-too-big trigger, small
overlap (30-60 s) tested first, extra model calls for the final
summary and for pull-quote ranking, offline production gold set
before a monitored ship.

Parent: [review/11](11-technical-design-roadmap.md) (catalog entry added
with this doc). Prior art: [review/65](65-locator-split-packet-design.md)
(chapter-locator split, shipped pattern this design adapts) and
[review/48](48-provider-catalog-reconciliation.md) section 8.5 ("do not
split agenda/moments inputs by guesswork" — this doc is the measured
plan that line requires before any moments split is built).

Evidence base: tracker issue #3223 (`r6-moments`, `refused_by_worker`),
`citypods/moments.py` (`MOMENTS_PROMPT_VERSION`,
`MOMENTS_PIPELINE_VERSION`, `split_moments_request`,
`select_moment_models_fit_smallest`), `citypods/stages.py`
(`MomentsStage`, ~line 1295), `citypods/tags.py` (unadmissible re-split
pattern, lines 504/544/1598), and review/65 sections 3–8, 13.

## 1. Summary and recommendation

Recommend a **chapter-boundary time-window split into the existing
moments schema** ("moments-window-v1"), with two extra model calls in
the merge (maintainer decisions, 2026-12-14):

- Cut the transcript at served-chapter boundaries into windows whose
  estimated size fits the measured route ceilings (section 6).
- Each part sees its chapters, its transcript slice, and the agenda
  text (agenda is small next to transcript; indices stay global).
- Parts are ordinary `r6-moments` jobs. Summary points concatenate
  per chapter in code. The response schema does not change.
- One extra model call writes the final `episode_summary` from the
  per-part summaries. A second extra model call ranks all deduplicated
  pull quotes and selects the final top 10 (section 5). Do not trust
  relative scores from different part calls for global ranking.
- Overlap: test small overlaps (30-60 s) first. The aim is that a
  quotable moment near a cut is fully inside at least one part
  (section 3, section 8).

The split applies only to packets that do not fit as one call. It must
not roll out until the split-vs-unsplit evaluation in section 8 passes.

## 2. The problem, with numbers

Tracker #3223 (digest `453fe6f4ad`, `refused_by_worker`):

| Quantity | Value |
|---|---:|
| Consolidated episodes | 66 |
| Estimated input tokens (chars/4) | 100,211–212,953 |
| Episodes below the stated static limit | 66/66 |

The Worker returned an `unadmissible` terminal: under live admission
(learned prompt caps, learned accepted/rejected sizes, per-minute
input quota, backup thresholds) no eligible route existed, even
though a 1M-context route is in the lane. PR #3220 made the reports
output-aware, policy-aware, and schema-aware, so these numbers are
the current reporting basis. Companion trackers #3221/#3222
(chapter-locator) already have the shipped split pattern (review/65)
and are out of scope here.

Why not a larger model: the packets were refused at 100k–213k
estimated tokens with 128k/501k/1M routes already eligible. Refusal
at those sizes is a live-admission result, not a context-size result.
A bigger route does not fix learned caps or quota. Smaller parts do.

Current producer behavior (`MomentsStage` in `citypods/stages.py`):

- One request carries all chapters, the full transcript text, and up
  to 80,000 chars of agenda text (`agenda_text[:80_000]`).
- `select_moment_models` uses a static 45,000-token threshold unless
  `CITYPODS_MOMENTS_FIT_SMALLEST=1` (off by default). When nothing
  fits under fit-smallest, the packet is submitted anyway and the
  Worker refusal is the terminal outcome; the opt-in hold only fires
  when fit-smallest is enabled.
- `split_moments_request` in `citypods/moments.py` exists and is
  tested, but no production code calls it. It splits chapter rows by
  title length and returns `None` for a single chapter. Its own
  docstring states the transcript-half split lives with the full
  message builder. Title-only splitting would not shrink a
  transcript-dominated packet, so wiring it up as-is is not the fix.

**Recount tool (required before L3):** like review/65 section 2, the
exact population cannot be counted from this repository (packet sizes
need real transcripts and agenda artifacts). Before implementation,
run a recount over tracked episodes: build the producer's messages,
estimate tokens, and report the band histogram (fits smallest main
route; fits largest main route; over largest main route but seen
refused; part counts at the section 6 budget). Record the exact
counts in this section. The 66-episode tracker is the floor, not the
recount.

## 3. How to split: chapter-boundary windows

Options considered:

| Scheme | Verdict |
|---|---|
| A. Contiguous windows cut at chapter boundaries, transcript sliced
| by segment time | **Recommended** |
| B. Split chapter rows only (existing helper) | Rejected: does not
| shrink the transcript |
| C. Truncate transcript or agenda | Rejected: silently drops
| evidence; quotes/summaries would cover only part of the meeting
| with no marker |
| D. Two-pass: coarse pass picks regions, fine pass extracts |
| Rejected for v1: serializes calls, doubles failure surface,
| unmeasured coarse stage (same reasoning as review/65 scheme C) |
| E. LLM merge of per-part answers | **Adopted for two fields only:**
| final summary and pull-quote ranking (maintainer decision). Code
| still dedupes quotes and assembles summary points and decisions,
| so identity stays deterministic |

Scheme A mirrors review/65 (time windows, code merge, schema
unchanged) with one adaptation: moments already have served
chapters with start/end times, and the stage already joins segment
text. Cut at chapter boundaries first; only split inside a chapter
when a single chapter alone exceeds the part budget. Segments are
assigned whole to a window by segment start time; a segment is
never cut in half.

Window construction:

- Let `B` be the part budget (section 6), `A` the measured estimate
  of system prompt + agenda text + chapter rows for this episode,
  and `T` the transcript estimate. Part transcript capacity is
  `B - A`, the same accounting shape as review/65 section 3.
- Greedily pack whole chapters into windows up to capacity. If one
  chapter exceeds capacity alone, split its segments into
  consecutive sub-windows at segment boundaries, snapped to the
  longest inter-segment silence gap near the target cut when the
  transcript carries timing gaps (same snap rule as review/65).
- Windows are equal in tokens, not seconds.

Overlap (maintainer decision, 2026-12-14): review/65 uses 300 s so
a boundary near a cut stays fully inside one part. For moments the
risk is different: a quote or decision whose evidence straddles a
cut. Test small overlaps first (30-60 s). The aim: a quotable moment
near a cut is fully inside at least one part. The merge dedupes by
transcript-match identity (section 5), so overlap duplicates are
safe. Sweep overlap sizes in the section 8 evaluation (none, 30 s,
60 s, and 300 s as the review/65 control). Overlap is a recipe
parameter, not a constant buried in code. If the eval shows seam
losses at small overlap, raise overlap before raising the budget.

## 4. What each part sees

- **Its chapters only** (global `chapter_id`s unchanged), its
  transcript slice, the full agenda text, and the unchanged system
  prompt. Agenda text is capped at 80,000 chars in the producer
  today; in split parts it stays the same block, so agenda evidence
  is identical across parts and indices never need re-mapping.
- **One prompt addition, only in split recipes:** "This transcript
  is part K of N, covering chapters X to Y of the meeting. Return
  summary points only for the chapters shown. Return pull quotes
  and decisions only from the transcript shown." The unsplit prompt
  is unchanged, so unsplit recipes keep their identity.
- **Absence is expressed by omission, as today.** A part's response
  validates against the existing schema
  (`episode_summary`, `summary_points`, `pull_quotes` max 10,
  `decisions` max 20). The stage's current coverage gate requires
  the summary chapter set to equal the full chapter set; under a
  split that gate becomes per-part (each part must cover exactly
  its own chapters) plus a merged gate (union of parts equals the
  full set). A part that fails its gate fails as today; siblings
  are not re-run (section 7).

## 5. Merging partial answers

Code assembles the deterministic fields. Two extra model calls
handle the judgement fields (maintainer decisions, 2026-12-14):

- **episode_summary:** one extra model call reads all per-part
  summaries (and the agenda text) and writes the single final
  summary. Do not concatenate summaries (they would contradict)
  and do not pick longest or first. The final summary is validated
  against the existing schema limits (hard limit 3000 chars, while the schema and merge prompt
  show the model 1,200; raised from 1200 on 2026-12-17 after
  GLM and DeepSeek summaries routinely ran 1,200-2,000 and a long meeting can legitimately run
  longer; a reply up to 3,000 is accepted and stored as written). The per-chapter
  `summary_points[].text` hard limit is likewise 1,200 characters while the schema the model is
  shown stays at 400 (`json_schema_extra`), so an overlong point is tolerated, not requested;
  a reply over 1,200 fails validation and the call retries.
- **summary_points:** concatenate per chapter. Each part returns its
  chapters' points; chapter ids are global, so the merged list is
  the union. If two parts return the same chapter (overlap), keep
  the part whose window fully contains the chapter, else the
  higher-confidence row. Order by chapter order.
- **pull_quotes:** normalize each candidate exactly as today
  (`normalize_quote_candidate`: exact transcript match supplies
  timing; unmatched quotes are dropped). Dedupe by normalized quote
  text + matched transcript region (the identity
  `transcript_region` already computes), keeping the highest
  quality score. Then one extra model call sees all deduplicated
  candidates and ranks them globally, selecting the final top 10
  (schema max). Do not rank by relative `quality_score` or
  `confidence` across part calls: scores from different calls are
  not comparable. The ranking call returns an ordered list of
  candidate ids; code checks every id exists, is unique, and maps
  to a valid normalized quote, then takes the first 10 in order.
  An invalid ranking response fails the merge, never falls back to
  per-part scores silently. This ranking step is the main quality
  risk and is why this design stays L2 until section 8 measures it.
- **decisions:** concatenate, dedupe by (`chapter_id`, normalized
  quote), cap at schema max (20) by confidence. A decision found in
  two overlapping parts is one decision.
- **Provenance:** the merged record keeps every part's recipe hash
  and model in its call-attempt log (same shape as today's
  `moments_llm_call_attempts`), plus the two merge-call recipes
  (summary call and ranking call, section 7). Both merge calls are
  `r6-moments` lane jobs with their own retry budgets.

## 6. Threshold and part budget

The trigger must follow measured ceilings, not the static catalog:

- **Fit test (producer-side, before submit):** a packet is unsplit
  only if `moment_packet_counted_fits` (tokenizer-first counts
  against main-route caps, the helper that already exists) returns
  true for the models `select_moment_models` would choose. This is
  the same test the opt-in hold uses today, minus the hold.
- **Part budget `B`:** the largest main-route tested cap that the
  fit-smallest ranking (`select_moment_models_fit_smallest`) can
  actually use, minus the output budget, computed with the existing
  `_moment_model_static_cap` / counted-cap helpers. Do not hardcode
  a token number: route caps and learned ceilings move. The recount
  (section 2) records the value in force when measured.
Decision (maintainer, 2026-12-14): split if too big, checked
before sending. Do not send an oversize packet first and split only
after a refusal. A part that passes the fit test but is still
refused as `unadmissible` at submit time follows the escalation in
section 9 (re-split that part), because live caps can refuse a
packet that fits statically.

- **Escalation:** if a part is still refused as `unadmissible`,
  re-split that part in half at a segment boundary (the tags
  pattern, section 9) down to a floor of one chapter or a minimum
  segment count. Below the floor, hold as oversize with reason
  `refused_by_worker` and file through the existing tracker path —
  never submit a packet known not to fit.

## 7. Recipe identity, versions, and backfill

Binding repo rule: a pipeline-version bump must state its backfill
story in the PR and changelog. **Amended 2026-12-17 (maintainer decision, GH#3272):
`MOMENTS_PIPELINE_VERSION` is bumped "2" -> "3" so every episode regenerates and stores the
whole-meeting `episode_summary` the unsplit call already wrote and the stage discarded, and the
`episode_summary`/`summary_text` limit moves from 1,200 to 3,000 characters (this touches the
response schema on the do-not-modify list below, by explicit decision). The bullets below describe
the original no-bump design; the bump re-hashes unsplit packets once and queues the backfill
described in the changelog.** The original design avoided the bump:

- **No `MOMENTS_PIPELINE_VERSION` bump.** Unsplit packets keep
  today's recipe hash exactly (same inputs, same
  `MOMENTS_PROMPT_VERSION="2"`), so every completed unsplit result
  stays reusable and zero backfill is queued.
- **Split parts** add one key to the recipe inputs (mirroring
  review/65 `recipe_parts`): part index, part chapter-id list, and
  window start/end. Each part gets its own recipe hash, result, and
  retry budget; a failed part never re-runs its siblings.
- **Merged result** gets a merge recipe: a hash over the ordered
  part hashes plus the split-rule version string (e.g.
  `moments-split-v1`). The two merge calls (final summary and
  pull-quote ranking, section 5) each get their own recipe hash
  (part hashes + merge prompt version + model). The episode stores
  the list of part recipes plus the merge recipes, replacing
  today's single `moments_llm_recipe_hash` bookkeeping for split
  episodes only. Unsplit episodes keep the single-hash shape.
- **Backfill story:** already-stored unsplit artifacts are untouched
  and remain valid. Only refused/held episodes (never completed)
  produce split work, so there is nothing to invalidate and no
  catalog rework. If a later change bumps `MOMENTS_PIPELINE_VERSION`
  for quality reasons, that PR must restate this story explicitly.

Do-not-modify list for the implementation PRs: the moments response
schema, `MOMENTS_SYSTEM_PROMPT` for unsplit recipes, quote
normalization/timing rules, and any lane route config. The split
prompt note (section 4) and the two merge prompts are added only
inside split recipes.

## 8. Evaluation plan, iteration loop, and pass bar

`r6-moments` has no generator eval set today (review/11 coverage
inventory: decision gold exists, no generator inputs/gold/scorer).
The split cannot be validated by guesswork — review/48 section 8.5
is the standing warning. Required before enablement
(maintainer decision, 2026-12-14: offline gold set from production
data first, then ship and monitor).

### 8.1 Test data: three disjoint sets from production

Build one offline gold set from production data, then split it
into three disjoint sets by whole episode. One meeting never
appears in two sets. Stratify by length band (short / medium /
long) so each set spans the range. Proposed shares: dev 50%,
validation 25%, held-out test 25%. Confirm sizes at L3 from the
section 2 recount and the approved live-call budget.

- **Dev set (tune here):** episodes that fit unsplit, with stored
  unsplit moments output as the reference gold. Tune overlap,
  part budget `B`, and the two merge prompts on this set only.
- **Validation set (confirm here):** episodes not in dev. Run the
  chosen setting once per round. Make no tuning change between
  the dev pick and the validation run.
- **Held-out test set (final gate, run once):** episodes in
  neither dev nor validation. Run it only after the setting is
  frozen. Do not tune on a test result. If the test fails, the
  set is spent for tuning: return to dev/validation, and replace
  or expand the test set before the next final run.
- **Live arm:** the refused tracker-66 population (#3223) has no
  unsplit reference. Use it only after the test gate passes, to
  confirm parts are admitted and output validates (section 8.6).

Freeze each set as an episode list with a content hash under
`evals/moments-split/` (same pattern as `evals/remedy/`). Record
the set hashes in every run log. A run without a set hash did not
happen.

### 8.2 Scorer: mechanical checks plus a fixed judge

Two scorer layers, both pinned before round 1:

- **Mechanical scorer (code, no model calls):** (a) summary
  chapter coverage after merge; (b) quote validity — every kept
  quote exact-matches the full transcript, false-quote rate must
  not rise; (c) seam losses — unsplit quotes/decisions missing
  after split, by transcript region; (e) dedupe correctness —
  no duplicate regions in merged output. These run on every
  episode in the set and are hard gates.
- **Judge checks (one fixed judge):** (d) ranking — compare the
  split top 10 against the unsplit top 10; (f) final summary —
  check the merge summary covers all chapter topics against the
  unsplit summary. Pin judge model, prompt, and rubric (0-5 like
  review/62 section 14) in the eval dir. Hide arm labels and
  randomize left/right order. Use the same judge for both arms.
  Write per-episode scores to a `scores.json` per run. Human
  spot-check a sample of judge verdicts (proposed: at least 10
  episodes per set, or 20% if larger) before trusting a round.

### 8.3 Iteration loop (max 3 tuning rounds)

One round is one pass through this loop. Stop after 3 rounds
with no pass and re-plan at L2; do not keep tuning by quota drift.

1. **Tune on dev.** Change one knob family per round, in this
   order: overlap (none / 30 s / 60 s / 300 s), then part budget
   `B`, then merge prompts. Score with section 8.2. Keep the
   setting only if dev improves on the prior round or holds the
   bar at lower cost (smallest passing overlap wins).
2. **Confirm on validation.** Run the dev pick unchanged.
   Validation must meet the full pass bar (section 8.4). A dev
   gain that validation rejects is overfitting: revert to the
   prior setting and change the knob, do not tune on validation.
3. **Log the round.** Config (overlap, `B`, prompt versions,
   models), set hashes, mechanical scores, judge scores, call
   counts and estimated tokens, and the keep/revert decision.
   No log line, no round.
4. **Freeze, then test once.** When a setting passes validation,
   freeze it (config hash recorded). Run the held-out test set
   once. Test pass moves to section 8.6. Test fail returns to
   step 1 with a fresh or expanded test set (section 8.1); the
   failed setting is not patched on test data.

Stop rules: pass validation -> freeze and test. No dev
improvement in a round -> revert and stop tuning that knob.
Any invalid quote introduced -> hard fail, fix the cause, do not
tune around it. Quota cap hit -> pause for a new budget approval.

### 8.4 Pass bar

Dev uses the bar for direction (improve or hold at lower cost).
Validation and held-out test must meet all of it:

- Merged chapter coverage equals unsplit coverage.
- Zero invalid quotes introduced; false-quote rate does not rise.
- Seam-loss rate at or below the maintainer-set threshold
  (proposed: 2% of unsplit quotes, none of them decision quotes).
- Ranking and summary judge checks show no systematic regression
  against unsplit (proposed: mean judge delta >= -0.2 on the
  0-5 rubric, and no episode class below -1.0).
- Dedupe exact: no duplicate transcript regions in merged output.

### 8.5 Live-call budget per round

Split arms multiply calls: per episode, N part calls + 2 merge
calls, times the overlap arms in dev rounds. Estimate calls and
input tokens per round from the recount before running. Corpus
sizes, arm counts, and the 3-round cap need explicit maintainer
approval before any live run, as in review/65 section 8.
Offline-only steps (window builder, code merge, dedupe, mechanical
scorer) run on stored data with no calls and need no approval.
Record actual calls/tokens per round in the round log.

### 8.6 After pass: monitored ship

Ship to the refused population first. Monitor tracker #3223,
refusal rates, and output quality for the first few days to a
week (maintainer decision, 2026-12-14). Stop and roll back the
flag if quality regresses; widen the trigger only after that
monitoring window passes.

## 9. Re-split on refusal (tags pattern)

The trigger decision is split-if-too-big (section 6). This section
covers only the safety net for a part that passes the fit test but
is refused live. `citypods/tags.py` already solves the "fits
statically, refused live" case: `_tag_recipe_unadmissible` reads
the Worker's terminal state, and `split_unadmissible_tag_request`
halves the request. Moments should mirror it: when a split part
comes back `unadmissible`, halve its segment range at a boundary
and resubmit as two parts with derived recipe hashes. Bound the
depth (proposed: 3 re-splits), then hold with the existing oversize
reporting. This bounds the blast radius of learned-cap surprises
without a Worker change.

## 10. Throughput cost

A split episode costs N parts instead of 1 call, plus overlap
tokens, plus 2 merge calls (final summary and pull-quote ranking,
section 5). For the tracker population (100k–213k estimated tokens)
at a part budget in the tens of thousands, expect roughly 3–6
parts per episode. That is the lane's existing per-episode budget
rule (`_admit_r6_dispatch`) applied per part and per merge call;
ingress accounting must count parts and merge calls, not episodes,
or the lane budget silently multiplies. Accepted cost: these
episodes currently produce nothing. Rejected cost guardrail: if
the recount (section 2) shows the split population is catalog-wide
rather than a long tail, stop and re-plan before enabling — do not
absorb it silently.

## 11. Rejected alternatives (summary)

- Title-only split (existing helper): does not shrink transcript.
- Bigger/overflow models: refusals are live-admission results.
- Truncation: drops evidence silently; breaks chapter coverage.
- Full LLM merge of all fields: loses deterministic quote identity.
  Two merge calls for judgement fields only are adopted (section 5).
- Coarse-then-fine two-pass: serial, unmeasured first stage.

## 12. Decisions taken (2026-12-14) and open questions

Decided:

1. Trigger: split if too big, checked before sending (section 6).
   Section 9 re-split is only the live-refusal safety net.
2. Overlap: test small overlaps (30-60 s) first; the section 8
   sweep picks the smallest overlap that passes (section 3).
3. Final summary: extra model call over per-part summaries
   (section 5).
4. Pull-quote ranking: extra model call over all deduplicated
   candidates. Do not compare per-part scores across calls
   (section 5).
5. Testing: offline gold set from production data before shipping;
   then monitor stats and quality for the first few days to a week
   after enabling (section 8).

Still open:

1. Re-split depth and floor for live refusals (section 9):
   proposed depth 3, floor one chapter or a minimum segment count.
2. Which model runs the two merge calls: same lane ranking as
   parts (fit-smallest per call) is the default proposal.
3. Should split parts prefer the same model as the unsplit packet
   would have used, or fit-smallest per part?
4. Seam-loss threshold in the pass bar (proposed: 2% of unsplit
   quotes, none of them decision quotes) — maintainer to confirm.
5. Gold-set sizes per split (proposed 50/25/25), judge sample
   size, the -0.2 mean judge-delta bar, and the 3-round cap —
   confirm at L3 with the recount and the approved budget.

## 13. Implementation sequence (when L3 is approved)

1. Recount (section 2); record bands and part budget here.
2. Pure window-builder + code merge/dedupe functions in
   `citypods/moments.py`, default off, unit-tested offline
   (synthetic transcripts; coverage, seam, dedupe cases). This is
   where the transcript-half split that `split_moments_request`
   leaves to "the full message builder" actually lives. The two
   merge prompts (final summary, pull-quote ranking) are defined
   here too, for split recipes only.
3. Section 8 evaluation loop on the offline production gold set:
   build and freeze the dev / validation / held-out test sets,
   tune on dev (max 3 rounds), confirm on validation, then run
   the held-out test once on the frozen setting. Live arms only
   with approved budget per round. Pass bar must pass.
4. Producer wiring in `MomentsStage`: fit test, per-part recipes,
   code merge, the two merge calls, merged bookkeeping, re-split
   on `unadmissible` (section 9), behind a default-off env flag
   mirroring `CITYPODS_MOMENTS_FIT_SMALLEST`.
5. Enable for the refused population only. Monitor tracker #3223,
   refusals, and output quality for the first few days to a week;
   roll back the flag on regression. Widen the trigger only after
   that window passes.
6. Cut the GitHub issue(s) at L3; review/11 entry moves to L3 with
   links. Changelog fragment per PR; no pipeline-version bump
   (section 7) unless a PR states a different backfill story.

## 14. Risks

- **Ranking regression:** per-window quote pools are not globally
  comparable, and per-part scores must not be compared across calls.
  Mitigated by one ranking call over all candidates (section 5) and
  section 8.2; residual risk remains until live spot-checks pass.
- **Merge-call failure:** either merge call can fail or return an
  invalid ranking. Mitigated by strict validation and fail (not
  silent fallback) per section 5; merged bookkeeping keeps the
  merge recipes so a retry re-runs only the failed merge call.
- **Final summary drift:** the summary call can miss a chapter
  topic. Mitigated by section 8.2(f) check against the unsplit
  summary.
- **Seam losses:** decisions/quotes straddling cuts. Mitigated by
  overlap + dedupe; measured in section 8.2(c).
- **Quota multiplication:** parts multiply lane ingress (section
  10). Mitigated by per-part budget accounting and the recount
  gate.
- **Learned-cap drift:** a part budget that fits today can be
  refused tomorrow. Mitigated by section 9 re-split and held
  (not failed) packets below the floor.


## Amendments (2026-12-17, GH#3272, maintainer decisions)

- **Decisions cap.** The 20-decision cap (response schema `max_length=20` and the merge's `cap`)
  is replaced by `MOMENTS_DECISIONS_MAX = 500`, a backstop against a runaway reply, not a target:
  a long meeting can have more than 20 recorded outcomes (the GLM run on a 309-minute meeting hit
  the old cap at exactly 20).
- **Summary length asked vs enforced.** The model is shown 1,200 characters (schema
  `maxLength` and the merge prompt, `SUMMARY_MERGE_PROMPT_VERSION` v3) for both the unsplit
  `episode_summary` and the merge `summary_text`; validation fails only above 3,000. Per-chapter
  summary points are shown 400 and fail above 1,200.
- **Scorer (8.2(c) and (e)).** Seam loss no longer needs an identical transcript region: a stored
  quote or decision counts as kept when the split has a region overlapping at least half of the
  shorter span, or text at least 0.8 similar. The exact-region counts stay in the output as
  `*_exact`. Dedupe for decisions keys on (chapter, region), the key the merge uses; quote
  duplicates are still by region. A reference whose chapter ids share nothing with the meeting's
  chapters (`reference_unaligned`) only requires the split to cover every chapter.
- **Quote seam gate counts only near-cut quotes.** 8.2(c) now gates on stored quotes within 150 s
  of a window cut (`cuts` come from the split plan; without them every quote counts, as before).
  A quote picked differently far from any cut is run-to-run variation, not a seam effect. The
  all-quote loss is still reported (`seam_losses`, `seam_loss_pct_all`), as are near-cut decision
  losses (reported, not gating; the decision gate is unchanged). Caveat: on the GLM dev set no
  stored quote sits near a cut, so this gate is vacuous there; seam evidence comes from the
  near-cut decisions (two stored, both kept) and needs a gold set with quotes near cuts.
- **Same-region decisions collapse, explanations kept.** Decisions sharing a chapter and matched
  region (one vote the model described twice, or one vote that decided several things) become one
  row, the highest-confidence one, with the other distinct explanations in `also_explanations`.
  Different regions never collapse. Rationale: in the 0096be4f check the stored reference
  described one procedural "motion to separate" vote as two approvals; keeping a row per
  explanation would repeat that, while dropping the extra explanations would lose any real second
  outcome.

**Shadow judged tasks:** the `summary` and `decision` task specs, evidence, and the
decision labeling sheet that measure these candidates are in
[review/71](71-judged-summary-and-decision-tasks.md).

## Enablement and validation (2026-12-21, GH#3223)

- **Deployment proof.** Cherry-picked `f323028c` and `56dc303b` into `review/70` §6: the
  summary-merge test table and the GLM split-run follow-up (16 dev meetings). The follow-up
  recorded merge median 4 s with `reasoning: low` on merge calls only (7 of 11 ok; the rest over
  the old 2,000-character cap) against default-reasoning median 19 s and max 417 s (27 calls, 15
  ok); large extraction parts used 30,000 to 35,000 completion tokens. The round log in
  `evals/moments-split/README.md` records these facts and states where scores are absent:
  mechanical scores and judge checks (8.2 d/f) are not in this repo copy and the pass bar is not
  recorded as met (`review/11`). Enablement is limited to oversize packets and monitored, not a
  claim that the full pass bar passed. **Maintainer decision (2026-12-21):** the maintainer
  explicitly directed enabling the split for oversize packets now with monitoring and rollback
  per §8.6, as a recorded exception to the §1/§8 validation and held-out-test gate.
- **Pending unsplit job cancellation.** After the fit test and window plan confirm the packet is
  oversize and has at least two split windows, `_moments_split_path` looks up the unsplit
  recipe's deferred record. A queued v2 `JobHandle` is cancelled with `cancel_batch([ref])` (new
  pass-through on `BatchingDispatchBackend`) and removed with `discard_deferred(...,
  expected_ref=ref)`. A Worker `not_found` also counts as removed so a lost cancel response
  recovers on retry. Unsubmitted capsules have no Worker job: legacy capsules use
  `discard_legacy_moments_request`, and current ingress-deferred capsules are removed with
  `discard_deferred` without calling `cancel_batch`. If cancellation or discard is not confirmed,
  the episode stays deferred as `llm-pending` and no split parts queue. A fitting packet keeps
  its pending unsplit job and waits on it. Tests cover the fitting-packet no-cancel regression,
  ingress-deferred capsule discard, Worker-missing recovery, cancel-and-split, and `in_flight`
  wait paths in `tests/test_moments_split.py`.
- **Enablement and rollback.** `.github/workflows/moments.yml` sets
  `CITYPODS_MOMENTS_SPLIT: "1"` on the moments step; `CITYPODS_MOMENTS_FIT_SMALLEST` stays off.
  The split path runs only for packets that fail the fit test on every usable primary route
  (section 6); packets that fit any primary route stay unsplit. Rollback is removing the env var
  (section 8.6). Monitor tracker #3223, refusals, merge failures, and quality; at the last live
  check the `r6-moments` ingress was closed with `purpose_queue_full` (558/558 queued), so new
  split parts queue only after capacity frees.
- **Eval scripts captured.** All CLI eval scripts now live in `evals/moments-split/`:
  `build_moments_golden.py`, `eval_moments_split.py`, `validate_moments_split.py`,
  `run_moments_split_live.py`, and `serve_moments_scorer.py`; path defaults resolve from the repo
  root or script directory. Library helpers stay in `citypods/moments_split_eval.py` and
  `citypods/moments_split_scorer.py` because tests and scripts import them.
- **Additional validation/test run (2026-12-21).** Command:
  `python evals/moments-split/validate_moments_split.py` (Python 3.13). Offline deterministic set,
  no network or live calls: 6 scenarios, budget 3,000, overhead 300, overlap 60 s, seam threshold
  2%, set hash `d9693481284e941a215b27c9`; full output in
  `evals/moments-split/results-validation.json`. Results: 6/6 checks as expected. Positive cases
  (3/3 pass): `base-three-chapter-split` (3/3 quotes, 2 windows, cut 800 s),
  `near-cut-quote-and-decision` (1 near-cut quote and 1 near-cut decision, 0 losses),
  `dedupe-cross-part-quote` (2 unique quotes, 0 duplicate regions). Negative controls (3/3 caught):
  `missing-chapter-control` returns `summary-chapter-coverage`, `near-cut-loss-control` fails with
  1 near-cut quote loss and 1 decision loss, `invented-quote-control` fails with
  `validity_ok=false`. Also ran `pytest -q tests/test_moments_split.py
  tests/test_workflows.py::test_moments_workflow_is_bounded_and_uses_v2_dispatch` (43 passed) and
  `ruff check .` + `ruff format --check .` (both pass). Limit: the fake per-chapter model checks
  the planner, merge, dedupe, gates, and workflow wiring, not live model quality; judge checks d/f
  and live validation/test arms were not run.
