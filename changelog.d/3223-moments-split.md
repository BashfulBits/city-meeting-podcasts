### Added

- Moments packet split for oversize `r6-moments` episodes (GH#3223,
  review/68): a chapter-boundary window planner, per-part split recipes,
  a code merge of summary points and decisions, deduplication of pull
  quotes by transcript-match identity, and two merge model calls
  (episode summary write, global quote ranking). The split runs only
  behind the default-off `CITYPODS_MOMENTS_SPLIT` flag and only for
  episodes the unsplit path holds or the Worker refuses; unsplit behavior
  is otherwise unchanged (see the pipeline-version note under Changed). An offline
  evaluation harness (`scripts/eval_moments_split.py`, gold sets under
  `evals/moments-split/`) scores coverage, validity, seam loss, and
  dedupe against stored unsplit output. Rollout waits on the review/68
  section 8 eval pass bar over a production gold set, then a monitored
  ship to the refused population.

- **Shadow judging for summary and decision candidates** (GH#3272,
  [review/71](../review/71-judged-summary-and-decision-tasks.md)): two tasks
  join the judge stack under `judging.tasks` in `config/site_config.yml` as
  `shadow`, with no thresholds. `summary` judges each per-chapter summary
  point and the stored whole-meeting summary (`supported`, `neutral`);
  `decision` judges each recorded outcome (`supported`, `final` — the vote
  decides the item, not a procedural step). Evidence helpers live in
  `citypods/judging/evidence.py`; `TaskSpec` declares `candidate_attrs` and
  audit `claims`, so reports and audit tickets no longer hardcode task names.
  A human decision labeling sheet (`scripts/build_decision_labeling_sheet.py`
  -> `evals/judge/decision/labeling/`) and converter
  (`scripts/decision_labels_to_gold.py`) write validated probes for
  `evals/judge/decision/gold.json` and report the measured error rate. No
  judgment gates anything; candidates and rendering are unchanged.

### Changed

- Moments split summary merge (GH#3223): the final summary limit rises from 1,200 to
  3,000 characters in both the merge contract and the unsplit `episode_summary` contract
  (about 900-2,000 for a long meeting; replies up to 3,000 are accepted and stored
  as written). The merge prompt now states the range and asks for a JSON-only reply, and
  `SUMMARY_MERGE_PROMPT_VERSION` is bumped to `v2`. The retry note previously asked for a
  plain-text paragraph, which conflicts with the JSON contract; it now asks for JSON only.
  Live BeatAPI DeepSeek V4.1 evals (2026-12-17) showed 8 of 12 first merge attempts failing:
  most were reasoning exhausting a small `max_tokens`, the rest summaries over 1,200 characters.


- **Moments episode summary is now stored, and `MOMENTS_PIPELINE_VERSION` is bumped "2" -> "3"**
  (GH#3272). The `r6-moments` call already wrote a whole-meeting `episode_summary`, but the unsplit
  stage discarded it and the split path kept it only in the call-attempt audit record. Both paths
  now store it in `Episode.moment_episode_summary` (`moments.episode_summary` in the record: text,
  provider model, prompt and pipeline versions, source `single-call` or `split-merge`, recipe hash),
  as written, with no trimming. It is not wired to `ep.summary`, RSS or search.
  **Backfill story: the bump auto-invalidates every episode with stored moments.** The moments
  recipe hash includes the pipeline version, so each rollout-family episode (`council`,
  `planning_and_zoning`) re-extracts gradually under the `r6-moments` lane's rate limits, and its
  pull-quote `candidate_id`s change because they hash the recipe. Judge `subject_id`s hash the
  quote text, timing, producer model and prompt version (not the pipeline version), so a
  re-extracted identical quote keeps its judgments; changed quotes are judged anew. The extraction
  prompt text and `MOMENTS_PROMPT_VERSION` are unchanged. Episodes that completed before the bump
  keep their old candidates until their turn. The merge prompt (`SUMMARY_MERGE_PROMPT_VERSION`
  "v2") now asks for a JSON-only reply, and its retry note asks for JSON too (it used to ask for
  plain text).

- **Per-chapter summary points**: the hard validation limit on `summary_points[].text` rises from
  400 to 1,200 characters (GH#3272). The schema shown to the model, the prompt text and every
  request payload and digest still say 400, so nothing is re-requested differently; a point over
  400 is tolerated, and a reply over 1,200 fails validation and retries as before. Observed:
  2 of 262 part calls failed on this limit, each costing minutes on a large part.

- **Decisions and summary limits** (GH#3272): the per-extraction decisions cap rises from 20 to
  500, a backstop against a runaway reply (long meetings have more than 20 outcomes; the merge
  used the same 20). The model is shown 1,200 characters for the unsplit `episode_summary` and the
  merge summary (schema and merge prompt, `SUMMARY_MERGE_PROMPT_VERSION` "v3"); validation still
  fails only above 3,000. The split scorer now counts a stored quote or decision as kept when an
  overlapping region or 0.8-similar text exists, and dedupes decisions by (chapter, region).
- **Scorer quote gate** (GH#3272): the quote seam-loss gate now counts only stored quotes within 150
  s of a window cut (the split plan's cuts are recorded with each scored episode); the all-quote
  loss stays reported.
- **Split merge decisions** (GH#3272): decisions that share a chapter and transcript region now
  collapse into one row (highest confidence) with the other distinct explanations kept in
  `also_explanations`, instead of dropping them.
