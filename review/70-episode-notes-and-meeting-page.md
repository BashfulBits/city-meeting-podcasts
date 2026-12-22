# 70 — Episode notes from moments data: page first, then summaries

Status: **L2 — design note + throwaway prototype; no code path, config, lane or production change.**
Tracks [GH#3272](https://github.com/BashfulBits/city-meeting-podcasts/issues/3272). Evidence from
the GH#3223 moments-split evals (2026-12-17). Numbering note: 70 is the next free number; renumber
at merge if another doc lands first.

## 1. Goal and sequencing

Each episode should get short, scannable notes (a lede, sections sized by how long the topic ran,
grouped short updates, decisions and a few pull quotes), not long prose, for RSS show notes
(`feeds.episode_notes_html`) and the meeting page.

**Do this after the meeting-page design.** Build the page first, with every stored layer visible,
and use it to decide what the notes may draw on. The prototype below shows the notes are bounded
by how rich the stored data is, not by prompt wording.

## 2. What exists today (verified in code)

- `r6-moments` asks for an `episode_summary` plus per-chapter `summary_points`
  (`moments.py`). The unsplit stage never reads `episode_summary`; the split path (review/68) keeps
  its merged summary only in `moments_llm_call_attempts`. Nothing renders it.
- `ep.summary` (read by RSS show notes and search) is copied from provider records. There is no
  summarization lane (review/64 section 2.1).
- Per-chapter points render on the meeting page once admitted.
- A single over-length `episode_summary` fails the whole extraction response even though the
  field is unused (the cap was 1,200 characters; the GH#3223 work raises it to 3,000, which the maintainer judged reasonable for long meetings).

## 3. Findings (GLM 5.3 Flash via OrcaRouter, four stored meetings)

| Question | Result |
|---|---|
| Single-call `episode_summary` vs a summary built from the same call's chapter points | Not very different. Single call is tighter (about 1,070 to 1,270 chars against 1,030 to 1,950) and carries framing (body, date, presiding officer). The points version is more detailed but never says which meeting it is. Neither was fact-checked against transcripts. |
| Two of four single-call summaries over the old 1,200 cap | Yes (1,216 and 1,266 chars). |
| Summary-merge call on GLM | 5 of 6 failures took 366 to 408 s with no valid JSON; successful merges took under 10 s. Suspected default reasoning (see section 6). |

## 4. Prototype: sectioned notes (`scripts/prototype_episode_notes.py`)

Structure is decided in code from chapter minutes, and only the wording is written by one model
call from per-chapter points:

- a chapter with at least 12% of the meeting and at least 6 minutes gets a section; others are
  grouped into short "Also covered" bullets;
- bullets per section scale with minutes (about minutes / 8, up to 6); pull quotes per section grow
  from 0 (under 10 min) to 3, chosen from stored candidates by code;
- Decisions are listed by code from stored decision candidates; the model cannot add a quote or a
  decision.

What the four outputs showed:

1. **Padding.** Each chapter has one point of at most 400 characters, so a 49-minute section got
   six near-duplicate bullets. More minutes cannot create more content than the data holds.
2. **Minutes are not importance.** The Fort Worth lede led with an employee recognition and a
   cafeteria introduction and buried a bond sale and a pulled agenda item. Decisions and votes
   should outrank length.
3. **Pull quotes are raw ASR** (lowercase, disfluent) on some transcript sources, and one did not
   match its section's bullets (a quote chosen from a consent-agenda bundle).
4. **Outcome labels.** "approved" was applied to non-final outcomes ("cleared to proceed");
   the decision vocabulary needs a label for advancing actions.

## 5. Plan

1. **Meeting page first.** Show every layer: chapter timeline with minutes, per-chapter points,
   admitted decisions, pull quotes and speakers. Reuses the review/32 design cycle.
2. **List the gaps the page exposes.** Likely: several timestamped key points per long chapter
   (second pass over the chapter's transcript slice or an extra field), quote cleanup, an outcome
   vocabulary that separates final from advancing actions, and an importance signal beyond minutes.
3. **Then notes:** a short model-written lede, sections assembled by code from verified data,
   sized by minutes but ordered by importance, with admitted quotes only.
4. **Persist before wiring.** Store the notes in a new episode field and evaluate before touching
   `ep.summary`, RSS or search. A new job also needs an `llm_lanes` purpose and a row-budget
   review (review/58); neither has been checked.

Out of scope here: resource links (GH#2250, review/64), which feed the same notes block later.

## 6. Summary-merge test (2026-12-17)

Five stored meetings' chapter points through the review/68 summary-merge prompt (v2, 2,000-character
cap), one direct call each, GLM 5.3 Flash through OrcaRouter and DeepSeek V4.1 through BeatAPI:

| Arm | Calls ok | Median time (ok) | Failures | Reasoning tokens |
|---|---|---|---|---|
| GLM 5.3, default reasoning (3 meetings) | 2 of 3 | 108 s (27 s and 189 s) | 1 after 396 s, no valid JSON | 722 and 28,378 |
| GLM 5.3, `reasoning: low` (10 calls) | 5 of 10 | 22 s | 5, all over-length (`string_too_long`), in 8 to 30 s | 0 to 7 |
| DeepSeek V4.1 (BeatAPI), thinking off (5 meetings) | 3 of 5 | 78 s | 2, both over-length | 0 |

- **Reasoning low removes the stall.** The default can run tens of thousands of reasoning tokens on a
  tiny input and then return nothing usable; `low` does not. The adjudicator lane already sets GLM to
  `low` for the same reason (review/58 12.5).
- **It does not fix length.** All seven failures in the `low` and DeepSeek arms were summaries over
  the 2,000-character cap. The prompt asks for about 900 to 1,800 characters; GLM and DeepSeek exceed
  it about half the time.
- **DeepSeek V4.1 works as a merge path but is no better** than GLM `low` here, and slower.
- Not measured: the production single retry's recovery rate, and anything beyond five meetings.

GLM split-run follow-up (16 dev meetings, `reasoning: low` on the merge calls only): the merge call
took a median 4 s (7 of 11 succeeded, the rest over the 2,000-character cap in force when that
rerun started) against a median 19 s and a 417 s maximum at default reasoning (27 calls, 15 ok).
No low-reasoning merge stalled. Large extraction parts used 30,000 to 35,000 completion tokens each,
so a 16,384-token output cap (BeatAPI) cannot carry them.

Decisions after this test (maintainer, in the GH#3223 work, not this PR): accept summaries up to
3,000 characters as written (no trimming); store the whole-meeting summary on the episode
(`Episode.moment_episode_summary`); bump `MOMENTS_PIPELINE_VERSION` so existing episodes regenerate
it. Still open: setting `reasoning: low` for the moments merge on GLM in the lane config.

## 7. Open questions

- Whether the single-call summary is worth persisting as a fallback when no sections exist.
