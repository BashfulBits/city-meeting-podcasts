# 62 — Agenda-grounded titles for provider chapters

Status: **Implemented** — tracked in GH#2859; chaptered-MP3 serving enabled 2026-12-17,
FLAME 64 kbps rollover shipped 2026-12-21 (§15, GH#3348; PRs #3350, #3360, #3361, #3363).
Design frozen 2026-11-29 (§12); later dated sections amend it. Tracks
[GH#2859](https://github.com/BashfulBits/city-meeting-podcasts/issues/2859). Builds on the
reference-only overlay of [GH#1855](https://github.com/BashfulBits/city-meeting-podcasts/issues/1855)
(review/11 row "Reference-only provider chapter titles") and reuses the whole-agenda extraction of
[review/40](40-generated-agenda-chapters.md). The production overlay is a follow-up PR, opened only
after blind human ranking picks a winner (§10).

## 1. Question

Provider chapters (Swagit, Granicus, CivicClerk) carry the provider's own titles. Many are bare
positions (`Item 3A`) or long, line-wrapped legal text. Can Citypods give each one a short title
grounded in the agenda (about 35 characters) and a standard one (about 65), with these properties?

- Provider titles, timing, order, identity and the source record stay authoritative.
- An ambiguous, unsupported or unmatched result leaves the provider title in place.
- No outcome is invented. An agenda proposal is not a vote.
- Audio is not re-encoded.
- The work fits the shared free-tier route capacity.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| D1 | This PR is design + eval only. The overlay ships default-off in a follow-up once the rankings pick a winner | The issue asks for a reviewed design first. Pilot rankings were exploratory |
| D2 | The provider-chapter gate in `GeneratedAgendaCandidates` (stages.py, `reason: provider_chapters`) **stays unchanged**. Titles arrive as an additive overlay through the #1855 mechanism | The gate stops generated chapters from *replacing* provider chapters. An overlay never changes chapter timing, order or count, so the gate needs no change and no roadmap deviation (§9) |
| D3 | Every call returns both lengths (`short_title`, `standard_title`) | One call for two display surfaces (podcast app, website). Both are scored |
| D4 | Variant (c), backup documents, is tested **only on an exploratory supplement**. Fixing production backup attribution is a separate follow-up | Production's own attribution finds no real backup document for any main-set chapter (§4). Maintainer chose "both" on 2026-11-28: defer (c) in the main comparison and run a labeled supplement |
| D5 | The test split is sealed until `evals/chapter-titles/DESIGN_FROZEN` exists. The chapter-agenda holdout is not used | Keeps one untouched measurement for the overlay PR |
| D6 | **Variant d** (one call per meeting) is the design; r2 picks the model (§10.1) | Ties b on quality in r1, won the pilot cases, ~12× fewer calls and ~65% fewer tokens |
| D7 | Backup documents are an **optional per-item layer on d** (variant e), not a separate design. r2 ranks e beside d of the same model on supplement chapters | Maintainer, 2026-11-28: c is valuable, but not every chapter has backup material. e degrades to d exactly where none exists |

## 3. Eval set

`evals/chapter-titles/` (README there). The set is a stratified sample of 193 **main-set** provider
chapters from `evals/chapter-agenda`, split **by meeting** into dev (128) and test (65). The issue's
pilot examples are pinned to dev. The strata are:

- position-only titles;
- overlong descriptive titles;
- descriptive titles;
- procedural titles;
- the three providers.

Gold anchors (`spans.json`) come from two sources:

- **auto**: the deterministic locator, production's `locate_expected` with four fixes (§5).
- **agent**: labeled by the agent from the agenda text (9 dev chapters). These are **agent
  judgments, not human labels**, and are marked `method: agent`.

`status: absent` means the correct behavior is to abstain. Procedural chapters and agenda-addendum
items not in the stored agenda text are both counted as absent. Dev coverage, including the
supplement: 139 auto-located, 2 agent-located, 7 agent-absent.

## 4. Finding: backup documents are not attributed in production

Variant (c) was meant to add each item's first backup document. To check that, the harness re-ran
production's `AgendaTextStage` attribution against capture storage. It found **no real document for
any main-set chapter**: the Granicus "attachments" it attributes are MediaPlayer video-index pages,
and Swagit feeds in the set carry no per-item documents.

Real per-item documents do exist where Granicus MetaViewer links follow each item's MediaPlayer
link in the manifest. Denton County Commissioners Court is one example: "AGENDA PLACEMENT MEMO"
staff summaries, resolutions and proclamations.

The supplement (`supplement.json`) has 30 chapters from 6 recent Denton County meetings. That feed
is in neither chapter-agenda split. Its backup documents are attributed by **harness-only manifest
order** (20 dev chapters / 10 test). The supplement's numbers are exploratory: one feed, harness
attribution, small n.

Follow-up: attribute MetaViewer documents to items by manifest order in production
(`AgendaTextStage`), with its own tests. That is a separate issue, not part of this design.

## 5. Variants

| Variant | Calls | Input |
|---|---|---|
| **a** | none (reuse) | Stored whole-agenda extraction from `evals/chapter-agenda/results/` (review/40) + the crosswalk matcher |
| **b** | one per chapter | Agenda window chosen from the provider title alone (production locator; several candidates widen the window, none falls back to a proportional slice), + neighbor chapter titles |
| **c** | one per chapter | (b) + the first backup document, capped (supplement only) |
| **d** | one per meeting | Full numbered agenda + every set chapter of that meeting |
| **e** | one per meeting | (d) + each chapter's first backup document, when it has one, under that chapter (capped at 2,500 characters each). A chapter without one is exactly as in (d). Supplement meetings only |

The window in (b) and (c) never uses a gold label, so the input does not leak the answer. Prompt
`titles-v1` (scripts/eval_chapter_titles.py) asks for `match` (item / multiple / section /
procedural / none), the matched line numbers, a verbatim evidence quote, and both titles. It
forbids outcome words and guessed facts, asks for acronyms to be spelled out, and forbids clipped
endings.

Locator fixes made while building gold spans. These are eval-harness changes; the production
locator is unchanged:

- skip blank lines as anchors;
- resolve look-alike items by longest shared prefix;
- prefer a child under the capital-letter heading (`C8` under `C.`);
- dedupe after the prefix filter;
- sibling-overreach tests number vs. letter only (`c.` is not a roman numeral).

## 6. Mechanical validation

Every check is deterministic. None is a quality judgment. **Hard failures** never reach ranking:

- unknown `match`;
- empty title;
- clipped ending or unbalanced parenthesis;
- evidence not verbatim in the cited lines (`chapter_titles._evidence_span`, ±4-line drift);
- an outcome word not present in the evidence;
- a wrong item against the gold anchor, including a span that runs into a sibling (3B → 3C).

**Soft flags**:

- overlong (short > 45, standard > 75);
- unexplained acronym;
- title unchanged from the provider's.

**Route failures** are provider or transport errors after two retries (20 s, 60 s). They are
counted separately and never scored as quality. Answered calls are checkpointed, so a run resumes
without repeating them.

## 7. Results (dev)

Mechanical scores on dev (148 chapters: 128 main-set + 20 supplement; variant a has main-set
only; c has supplement only). These are deterministic validator rates, not quality: quality is
decided by the blind rankings (§10). Four more models (Gemma 4 31B, gpt-oss-120b, Qwen 3.8 27B,
Step 5 preview) are still running b/c/d; their rows are added as they finish.

| Variant · model | n | Clean | Item match | Evidence unverified | Invented outcome | Short > 45 | Standard > 75 | Unchanged | Acronym |
|---|---|---|---|---|---|---|---|---|---|
| a · Nemotron 3 Ultra (stored extraction) | 128 | 0.648 | 0.648 | 0.055 | 0 | 0.453 | 0.219 | 0.336 | 0.062 |
| b · Particle 1 | 148 | 0.980 | 0.980 | 0 | 0 | 0.007 | 0.041 | 0.115 | 0.122 |
| c · Particle 1 (supplement) | 20 | 1.000 | 1.000 | 0 | 0 | 0 | 0 | 0 | 0.100 |
| d · Particle 1 | 148 | 0.980 | 0.980 | 0 | 0 | 0 | 0 | 0.108 | 0.074 |
| e · Particle 1 (supplement) | 20 | 1.000 | 1.000 | 0 | 0 | 0 | 0 | 0 | 0.050 |

No route failures and no unparseable replies on these runs.

Readings (agent's, preliminary; the rankings decide):

- **Reuse (a) is not enough on its own.** A third of chapters stay unmatched (the crosswalk
  abstains or the stored extraction has no item for them), 5.5% cite non-verbatim evidence, and the
  stored titles were written as chapter titles with no length target, so 45% exceed the short
  limit. Only 12 of 30 round-r1 chapters have a clean (a) candidate.
- **Targeted calls (b, d) fix matching and length.** With the same model, (b) and (d) score the
  same clean rate. (d) has fewer overlong and acronym flags, because it sees the whole agenda at
  once.
- **(c) is too small to separate from (b)** on 20 chapters. The rankings compare (c) against (b)
  of the same model on the same chapters.

## 8. Throughput, capacity and cost

Catalog on 2026-11-28 (read-only count over records):

| Measure | Value |
|---|---|
| Episodes | 18,126 |
| Provider chapters | 210,466 (Swagit 108,927 · Granicus 101,426 · CivicClerk 113) |
| …with agenda text | 183,731 chapters in 15,654 episodes |
| …overlong provider titles | 78,526 |
| …position-only | 41,721 |
| …procedural | 33,329 |
| Arrival, last 30 days | 77 episodes / 699 chapters (≈ 2.6 episodes, 23 chapters per day) |

Measured tokens per call (Particle runs; the other models are similar, see §7):

| Variant | Median prompt tokens | Median completion tokens | Max prompt tokens |
|---|---|---|---|
| b | 1,084 | 387 | 2,275 |
| c | 1,792 | 412 | 2,400 |
| d | 4,267 | 1,956 | 13,276 |

Backfill arithmetic (eligible chapters with agenda text; tokens = measured mean prompt +
completion; capacity = a route's whole daily limit, which production also uses, so real backfill
takes a fraction of it):

| | Variant b (per chapter) | Variant d (per meeting) |
|---|---|---|
| Calls | 183,731 | 15,654 |
| Tokens per call (mean) | ≈ 1,555 | ≈ 6,480 |
| Total tokens | ≈ 286 M | ≈ 101 M |
| Days at Gemma 4 31B limits (14,400 RPD; 14,400 TPM ≈ 20.7 M tokens/day) | ≥ 13.8 (TPM-bound) | ≥ 4.9 (TPM-bound) |
| Days at gpt-oss-120b limits (1,000 RPD) | ≥ 184 | ≥ 16 |
| Steady state (last 30 days) | ≈ 23 calls/day | ≈ 2.6 calls/day |

- **Backup documents (e) cost about 52% more prompt tokens** than d on meetings that have them
  (supplement: 31.6k vs 20.8k prompt tokens over 4 calls; largest call 8.6k vs 5.7k). A meeting
  with no documents costs exactly d.
- **Steady state is trivial** for either variant on any route. The backfill is what needs
  metering.
- **(d) is about 12× fewer calls and about 65% fewer tokens.** The neighbors and section headings
  that (b) repeats in every per-chapter window are sent once per meeting.
- **(d)'s risk is the per-request ceiling.** The largest dev agenda is 13.3k prompt tokens. That
  is more than one minute of TPM on Groq (gpt-oss 7,200; Qwen 6,300), so such a call cannot
  succeed there. If (d) wins, the overlay PR sends agendas above a route's per-request ceiling
  either as section chunks (each with its chapters) or to a route with headroom (Gemma). It
  records them as route failures, never as quality failures.
- **Cost.** Every route used is free tier: no marginal money cost. Shared capacity is the binding
  cost.
- **Latency observed (direct mode, shared quota reservations).** Particle answered in about 1.5 s
  (b) and 5 s (d). Gemma's single calls took 14 to 105 s, with 503 "high demand" bursts. Groq
  calls queued for many minutes behind production's use of the same daily quota. The harness's
  route reservations stay in place; it never bypasses them.

## 9. Backfill, pipeline version and reversibility

The overlay follows #1855 exactly:

- **Storage.** Titles are stored keyed by `tags.chapter_id(ep, chapter, index)` (source index),
  with provenance: recipe/prompt version, route, model, evidence lines and quote, and `match`. The
  provider title stays in the chapter. Serving projects the overlay (`chapters.py`,
  `_provider_title` kept). *As built (§12.2):* in their own block, `ep.provider_chapter_titles`,
  not in `ep.reference_chapter_overlays`.
- **Flag.** `reference_chapter_overlays_enabled` (site config, default **false**). Off means the
  feed and pages are byte-identical to today's.
- **Hashes.** The overlay feeds `feed_content_hash` and `page_hash` (run.py) only. Audio embeds
  `episode_served_chapters(ep)` *without* the overlay (media.py), so the overlay never changes
  audio bytes or `audio_spec_hash`, and no audio is re-encoded.
- **Version.** Its own recipe/prompt version (`titles-v1`), not the pipeline version. Changing the
  prompt re-titles only episodes whose overlay recipe differs, and no other stage is invalidated.
- **Backfill.** Metered through the shared LLM dispatch Worker / CAS quota controls (review/41,
  review/58), at a low share of each route's daily limit, newest episodes first. Nothing bypasses
  pacing or content filters.

**Risk (unverified): embedded titles vs sidecar titles.** With the overlay on, the M4A's embedded
chapters keep the provider titles and the `<podcast:chapters>` JSON carries the new ones. Neither
Apple's chapter documentation nor Pocket Casts' says which source wins when both exist, or whether
they merge (researched 2026-11-28). The overlay PR therefore starts with a conflicting-title check:
one test episode whose embedded and JSON titles differ, viewed in Apple Podcasts, Pocket Casts,
Overcast, AntennaPod and Podverse. Re-muxing chapter metadata into the audio is the fallback,
decided on that evidence (decided 2026-11-30: embed, see §13). It changes audio bytes and storage keys, so it needs its own cost plan,
as with review/61 D3.

**Corroboration so far (2026-11-30, reading only; no app was run).** AntennaPod's source
(`ChapterUtils.loadChapters`, `ChapterMerger.merge`) merges the embedded list with the
`<podcast:chapters>` list and applies the JSON list last. When both have the same number of
chapters with starts within one second, the JSON titles win and an embedded title is used only to
fill an empty one; when the counts differ, the longer list wins. So the sidecar overlay should show
there as long as the chapter count and starts match, which the overlay guarantees (provider timing,
order and count are unchanged). For Apple Podcasts, Pocket Casts, Overcast and Podverse, no source
documents which one wins (Apple reads both; its docs and Buzzsprout's note are silent on conflict),
and the iOS Simulator has no Podcasts app, so those need a real-device check. The gate below stands
for them. Caching caveat (CodeRabbit note): AntennaPod's loaded-chapters cache key includes the
chapters URL and the feed's last refresh time, so an overlay update that rewrites the sidecar at
the same URL may not reach listeners who already cached it; check that the sidecar URL changes with
its content, or accept that it updates on the next feed refresh.

**Reversibility, as tests in the overlay PR:**

1. Flag off ⇒ the rendered feed and page equal the pre-overlay output, even with overlays stored.
2. Flag on/off ⇒ `audio_spec_hash` and audio bytes unchanged.
3. Deleting `reference_chapter_overlays` restores the provider titles exactly.
4. A chapter with `match` none / ambiguous / failed validation gets no overlay entry.
5. Provider timing, order, count and `chapter_id` are identical with and without overlays.

**Roadmap gate.** This design doesn't remove or weaken the provider-chapter gate. Generated
chapters still never replace provider chapters, and the overlay changes display text only, behind
#1855's default-off flag. So it is not a deviation under AGENTS.md "When a change deviates from the
plan". If a later change wants generated *chapters* (timing or splitting) for provider episodes,
that change is a deviation and goes through the gate.

## 10. Rounds and next steps

Ranking page: a private claude.ai artifact (database-backed, readable only by the
maintainer). It shows one chapter at a time:

- the provider title, its neighbors, the agenda excerpt and, on supplement chapters, the backup
  document;
- candidates shuffled by a per-round hash and unlabeled, with the provider title as one of them;
- ranking best to worst, per-candidate flags (wrong item, unsupported, misleading, awkward),
  "none acceptable" and notes.

Answers are written to `rounds/<round>/answers/<chapter>` and read back by `score-round`, which
joins them to `rounds/<round>/key.json`.

- **r1: which variant.** 30 dev chapters (stratified, pilot examples included). Candidates: (a),
  Particle (b), (c) where there is backup text, (d), and the provider title. Holding the model
  fixed isolates the variant.
- **r2: which model, on the r1 winner.** Seeded once the four other models finish.

### 10.1 Round r1 result (maintainer ranking, 2026-11-28; 30 of 30 chapters)

Ranks are normalized per chapter (0 = best, 1 = worst), so chapters with fewer candidates weigh
the same. Head-to-head counts only chapters where the two cells wrote different text; identical
text is merged into one candidate and is a tie.

| Cell | Shown | Mean rank | Ranked first | Flags |
|---|---|---|---|---|
| c · Particle (supplement only) | 8 | 0.167 | 5 | none |
| b · Particle | 28 | 0.232 | 13 | none |
| d · Particle | 28 | 0.280 | 13 | 1 awkward |
| a · stored extraction | 12 | 0.472 | 3 | 1 awkward |
| Provider title | 30 | 0.922 | 2 | 6 awkward |

| Head-to-head | Result |
|---|---|
| b vs d | 13–10 |
| c vs b | 6–2 |
| c vs d | 6–2 |
| b vs a | 9–2 |
| d vs a | 7–3 |
| b, c, d vs provider | 28–0, 8–0, 27–0 |
| a vs provider | 10–1 |

- **Generated titles beat the provider's on every chapter where one was shown.** The provider
  title came first only twice. Both times it was the only candidate: one correct abstention, and
  one validator bug.
- **b and d are statistically tied.** b leads d 13–10 over 23 decided pairs, which is well within
  chance.
- **d won all three pilot cases the issue names:**
  - 1615 6th Avenue: d wrote "COA11-78 solar panel at 1615 6th Avenue", the only candidate to
    surface the solar detail.
  - DLA Piper: d wrote "Legal advice on Dallas Police and Fire Pension System issues".
  - Item 3B: d spelled out "Dirty Materials Recovery Facility"; b kept "MRF".
- **c (backup document) beat b and d 6–2 on the supplement.** That is 8 chapters from one feed
  with harness-only attribution, so it is exploratory only. It supports doing the attribution
  follow-up (§4); it does not settle whether to use backup documents.
- **The one "none acceptable"** was `Addendum Item 16`. The stored agenda has no addendum text, so
  abstaining is the designed behavior and the provider title is all that can be shown. b titled it
  with Item 16's subject (DLA Piper); the validator correctly rejected that as the wrong item.
- **Validator bug found and fixed.** On "III. ADJOURNMENT: … Page 1 of 3 …", b and d both answered
  `Adjournment` (`procedural`, citing the gold line). The validator rejected them because the gold
  expected `item`. A procedural answer now passes when its verified span covers the gold anchor
  and that line is itself procedural (regression test added). Re-scoring changed only this
  chapter: b and d go from 0.973 to 0.980 clean.

**Agent's recommendation:** take **d** (one call per meeting) to r2.

- Its quality matches b.
- It handled the pilot cases that b missed.
- It needs about 12× fewer calls and about 65% fewer tokens (§8).
- The cost is the per-request ceiling on large agendas (§8). If d is chosen, the overlay PR adds
  section chunking. Backup documents come back as a later variant once production attribution
  lands.

**Decision (D6, maintainer, 2026-11-28): variant d goes to r2.**

- b runs were stopped. Their checkpoints are kept: Gemma and Step finished all 148 dev calls,
  gpt-oss 18 and Qwen 17.
- r2 compares the five models on d.
- r2 keeps the pinned pilot chapters and draws the rest fresh from dev chapters not ranked in r1,
  so the ranker never re-judges candidates already seen. Each chapter shows every model's clean d
  candidate.

- **Freeze.** After r2: create `DESIGN_FROZEN`, add test-split anchors, run the winner on the
  sealed test split once, and report those numbers in the overlay PR.

Follow-ups:

1. Production backup attribution by manifest order (§4).
2. The overlay PR. It covers the matching/abstention rules from §6 as production validators,
   storage under `reference_chapter_overlays` with provenance, the default-off flag, the five
   reversibility tests (§9), and metered backfill.

## 11. Route findings (2026-11-28)

Five models were picked for uncontested capacity, at the maintainer's direction ("prioritize
uncontested capacity and pick five models"). The first picks failed on their routes and were
replaced. These are route failures, not quality results:

| Model | Route | Failure |
|---|---|---|
| ERNIE | kilo | Kilo auth token rejected |
| Ling | openrouter | No longer free |
| Mistral | nvidia | "Invalid request" on every call |
| GLM-4.7-flash | zai | Rejects `response_format` |
| DeepSeek v4.1 | beatapi | Provider not recognized by LiteLLM |
| Gemini 3.8 flash | gemini | 20 RPD: too low for even the dev set |

Replacements:

| Model | Route | Status 2026-11-28 |
|---|---|---|
| Particle 1 | openrouter / kilo | Fast; all b/c/d dev calls answered |
| Gemma 4 31B | gemini | Answers, slowly. Intermittent 503 "high demand", recorded as route failures and retried on resume |
| gpt-oss-120b | groq | Answers in about 2 s once admitted; admission waits behind production's shared daily quota |
| Qwen 3.8 27B | groq | As gpt-oss. TPD 180,000 also caps it at about 115 (b) calls per day |
| Step 5 preview | nvidia | 1 RPM; steady |

Variant d route findings (r2 runs, 2026-11-28). These are capacity results, not quality:

- **Groq (gpt-oss-120b, Qwen 3.8 27B).** A 10-chapter meeting is about 7k prompt tokens plus a
  4.4k output budget. That is above the per-minute token limit (7,200 and 6,300), so the
  provider answers 429 on every attempt; retrying cannot help. Without agenda chunking, d on Groq
  only works for small meetings. This is the §8 per-request ceiling, observed.
- **Step 5 preview (NVIDIA).** The route returns at most 4,080 output tokens. The harness first
  asked for 400 per chapter plus 400 (4,400 for 10 chapters), which the backend refuses locally.
  The harness now clamps the budget to the route's output limit. That was a harness bug, not a
  route failure.
- **Step 5 preview: reasoning exhausts the output budget.** It is a reasoning model whose hidden
  reasoning counts against its 4,080-token output cap. Results:
  - With 600 tokens per chapter (b), 116 of 148 replies were empty: `finish_reason=length`, all
    600 tokens spent on reasoning.
  - A probe with 3,000 tokens returned valid JSON after 2,868 reasoning tokens for **one** chapter.
  - On d, 145 of 148 chapters were empty.

  These are budget exhaustions, not title-quality results. The harness now records the backend's
  safe diagnostic, so empty replies are visible. Step cannot run d on this route, so it is
  **excluded from r2**.
- **Gemma 4 31B (Gemini).** 503 "high demand" bursts, unrelated to request size. Failed calls are
  retried on resume.

Only the primary route is tried in direct mode: `ROUTE_CANDIDATES[model][0]`. Gemma also has
SambaNova (90,000 TPM) and OpenRouter routes that the overlay's metered backfill could use.

### 11.1 r2 pruning by lane subscription (2026-11-29)

After two passes, Gemma 4 31B had answered 12 of 22 d calls, Qwen 3.8 27B 10 and gpt-oss-120b 8.
At the maintainer's direction, every model that was not near complete was pruned from r2. Each was
replaced only by a high-volume model that the existing lanes do not already heavily subscribe.

**Subscription measure (corrected).** A first pass summed 2× `LaneConfig.max_jobs_per_day`, but
that limit is computed from the shared `daily_write_units` (all lanes together), so it read like a
write-unit reservation, not a lane's jobs. The corrected measure uses each lane's own reserved
jobs per day, `reserved_write_units // ingress_write_units_per_job` (chapter-agenda, chapter-locator,
r6-moments and judge:adjudicator 329; judge:anchor 658; judge:sibling 988; topic-tags:tagger 1,317;
remedy:p3 100; interactive-classify 50), doubled.

A model's feasible jobs per day is the smallest of `rpd`, `rpm`×1,440, `tpm`×1,440/6,500 and
`tpd`/6,500 (6,500 tokens is the mean d request), capped by any shared provider pool. *Remaining*
subtracts the doubled lane load. Each lane's jobs are split evenly across its eligible models; the
number in brackets is the worst case, where one model takes a lane's whole reservation. Only models
still offered by their providers (live-catalog check below) are listed.

| AA | Model (route) | Max input | Remaining d jobs/day |
|---|---|---|---|
| 46.6 | Kimi K3.1 Pro | 967,842 | 1,220 (782) |
| ≈32.4 | DeepSeek v4.1 flash (BeatAPI) | 128k | 1,571 (1,011): BeatAPI not usable in direct mode |
| 31.3 | ERNIE | 957,162 | 1,818 (1,440) |
| 29.1 | MiniMax (NVIDIA) | — | 1,220 (782) |
| ≈28.5 | Step 5 preview (NVIDIA) | — | 1,440 |
| 27.7 | GLM 5.3 flash (NVIDIA) | 501,462 | 1,440 |
| ≈26.1 | Mistral Large 4 | — | 1,440 |
| 13.6 | Nemotron 3.5 Super VL | — | 5,589 (4,223) |
| 11.8 | Nemotron 3 Ultra | — | 6,191 |
| 4.4 | Gemma 4 31B | — | 6,778 (pruned: Gemini 503s) |
| 4.0 | Gemma 4 26B-A4B | — | 6,758 |
| — | Particle 1 | — | 1,818 (1,440) |
| — | Gemini decision 1 | — | 18,622 (Decision API, 1-token output) |

Qwen 3.8 27B, HY3 and DeepSeek v4 flash have no remaining capacity; the Gemini flash family has
20–40. AA is the Artificial Analysis quality index (≈ marks a near-name match). The NVIDIA pool
(35 RPM shared, about 50,400 requests/day) holds most of the usable spare capacity.

At the maintainer's direction, r2 runs d on Gemma 4 26B and, with reasoning turned down, on three
NVIDIA models (Nemotron 3.5 Super VL, Step 5, GLM 5.3 flash; results below). r2 ranks:

- Particle d, and Particle e on supplement chapters;
- GLM 5.3 flash d;
- Nemotron 3.5 Super VL d;
- Gemma 4 26B d, only where its candidates pass validation.

The pruned models' partial results stay in `results/` as capacity evidence and are not ranked.

**Gemma 4 26B d result (2026-11-29).** All 22 calls finished, but only 0.266 of chapters are clean:

- 11 calls (86 chapters) were unparseable. The backend recorded a `ValueError` with no Pydantic validation errors, meaning the reply was not JSON at all.
- 20 chapters were route failures.

Most of its replies are unusable, so Gemma 26B is not a d candidate. It is ranked in r2 only where its candidates pass validation.

**Live-catalog check (2026-11-29).** Every route was checked against its provider's `/models` list. Nine models are no longer offered by any provider:

- GPT-6.1 Sol, GPT-6 Astra, DeepSeek v4 pro, jev-1.13, and BeatAPI's MiniMax M3.1 flash and Gemini 3.8 flash-free;
- pplx-decider-v1.3;
- GLM-4.7 flash;
- Ling 3.2 flash.

DeepSeek v4-flash's BeatAPI route is also gone. The production lanes `judge:anchor` (pplx-decider) and `remedy:p3` (Sol, jev) still list removed models. That is outside this PR and needs a lane fix of its own.

**Reasoning controls on NVIDIA (2026-11-29).** At the maintainer's direction, r2 also runs d on Nemotron 3.5 Super VL, Step 5 and GLM 5.3 flash, with reasoning turned down so the output budget holds the answer.

None of these routes declares a reasoning control in config. The harness therefore applies one per run in process only (`run --route`, `--request-param`), and records it in the result file's `route_override`. Production routes are unchanged.

Probe results: a one-line prompt first, then a real d prompt.

| Model (NVIDIA route) | Control | Tiny prompt | Real d prompt | d result |
|---|---|---|---|---|
| Nemotron 3.5 Super VL | `chat_template_kwargs.enable_thinking: false` | — | 0 reasoning tokens, valid JSON | **valid 1.0, clean 0.824** |
| Nemotron 3.5 Super VL | `reasoning_effort: low` | — | 1,200 of 1,200 spent on reasoning | (not run) |
| Nemotron 3.5 Super VL | none (route default) | — | 1,200 of 1,200 reasoning, empty | valid 0.0 (all 22 calls empty) |
| Step 5 preview | `reasoning_effort: low` | 209 reasoning tokens, valid | 2,400 of 2,400 reasoning, empty | valid 0.169 (17 of 22 calls empty) |
| Step 5 preview | `none`, template flag | Budget exhausted | — | — |
| Step 5 preview | `reasoning` object | HTTP 400 | — | — |
| GLM 5.3 flash | `reasoning_effort: low` | 9 reasoning tokens, valid, but 247 s | valid JSON | **valid 1.0, clean 0.973** |
| GLM 5.3 flash | template flag | HTTP 504 | — | — |

Step 5 cannot run d on this route even at low effort. Its reasoning grows with the agenda and still fills the 4,080-token output cap, so it stays excluded. Its valid chapters are not ranked.

GLM 5.3 flash at low effort finished all 22 calls with no route failures: clean 0.973, evidence
unverified 0.007, standard overlong 0.027. That is close to Particle's 0.980, but each call is slow
(minutes, not seconds) on the shared NVIDIA pool.

**Round r2 (exported 2026-11-29, re-drawn the same day).** The first export repeated r1's seven
pinned chapters at the front, and Particle's deterministic d titles on them matched r1. GLM often
wrote the same text, which merges into one candidate. So r2 looked like r1 again. Later rounds now
draw only chapters not ranked in any earlier round, pinned ones included.

The re-drawn r2 has 30 chapters, none from r1, with 4 LLM slots. Cell usage:

| Cell | Chapters |
|---|---|
| Particle d | 30 |
| GLM d | 27 |
| Nemotron d | 22 |
| Particle e (all 8 supplement chapters, each paired with Particle d) | 8 |
| Gemma 26B d | 6 |

The two pinned chapters already ranked in the first export are kept apart as `rounds/r2-pinned`
(in the artifact database and in the repo). They are scored separately, because their keys belong
to that first draw.

**Round r2 result (maintainer ranking, 2026-11-29; 30 of 30 chapters).** Same scoring as §10.1:
mean rank 0 is best, and head-to-head counts only chapters where the two wrote different text.
No candidate was flagged, no chapter was marked "none acceptable", and no notes were left.

| Cell (variant d unless noted) | Shown | Mean rank | Ranked first | Mechanical clean rate |
|---|---|---|---|---|
| Nemotron 3.5 Super VL (thinking off) | 22 | 0.261 | 11 | 0.824 |
| GLM 5.3 flash (low reasoning) | 27 | 0.299 | 11 | 0.973 |
| Particle | 30 | 0.306 | 11 | 0.980 |
| Particle e (supplement only) | 8 | 0.312 | 3 | 1.000 |
| Gemma 4 26B | 6 | 0.458 | 2 | 0.266 |
| Provider title | 30 | 0.975 | 0 | — |

Head-to-head:

- Nemotron beat Particle 12–8 and GLM 9–8.
- Particle beat GLM 12–9.
- Every model beat the provider title on 21 or more of its chapters; Particle lost to it once and
  Nemotron once.
- Particle e vs. Particle d: 3–4. On these 8 supplement chapters, the backup documents did not
  help (r1's c vs. b leaned the other way, also on 8 chapters).

The two `r2-pinned` chapters, ranked from the first draw, put Particle first on both.

**Reading.** With one ranker and 22–30 chapters per cell, the three leading models are within
noise of each other on preference. The difference that matters is mechanical:

- Nemotron's titles fail validation on 17.6% of chapters. Those chapters would fall back to the
  provider title, which loses nearly every comparison.
- Particle and GLM fail on 2–3%.
- GLM takes minutes per meeting on the shared NVIDIA pool.

The overlay PR should therefore run Particle d as the primary model, with backups in this order:

1. Nemotron 3.5 Super VL (thinking off), which has the most spare NVIDIA capacity (about 5,600
   jobs/day);
2. GLM 5.3 flash (low reasoning).

Variant e is not adopted, since it showed no gain. This is a recommendation for the maintainer to
confirm before `DESIGN_FROZEN` and the sealed test-split run.

## 12. Frozen design (2026-11-29)

The maintainer accepted the r2 recommendation, with one change: **a validation failure goes to
the next model, not back to the provider title.**

- **Variant d:** one call per meeting, with the full numbered agenda and every chapter in that
  meeting. Prompt `titles-v1`, unchanged.
- **Model chain (`FROZEN_CHAIN` in the harness):**

  | Order | Model | Route | Request setting |
  |---|---|---|---|
  | 1 | Particle 1 | primary route | none |
  | 2 | Nemotron 3.5 Super VL | NVIDIA | `chat_template_kwargs.enable_thinking: false` |
  | 3 | GLM 5.3 flash | NVIDIA | `reasoning_effort: low` |

  The overlay PR must declare these settings on the routes themselves. Here they are eval-only
  overrides.
- **Per-chapter fallback.** After each model answers, any chapter that fails a run-time check is
  sent to the next model. That later call covers the same meeting and agenda, but asks only for
  the failed chapters. The provider title is kept only when every model in the chain has failed
  that chapter.

  The run-time checks (`runtime_failures`) are:
  - a route failure;
  - an unparseable reply, or a chapter id omitted or changed;
  - any hard failure other than wrong item: unknown match kind, empty title, clipped title or
    unbalanced parenthesis, unverified evidence quote, or an outcome word not in the evidence.

  An abstention (`match: none`) is a valid answer and is not retried.
- **Wrong item is not a run-time check.** It is measured against the gold anchor, which
  production does not have. The deterministic locator that produced most gold anchors could serve
  as a run-time cross-check, but scoring with it here would be circular. It is left to the overlay
  PR as an option.
- **Variant e is not adopted.** Backup documents showed no gain in r2.

Composed offline from the dev runs (`compose-chain`, no new calls), Particle passes the run-time
checks on all 148 dev chapters, so the fallback never fires on dev. Its 2% wrong items are
invisible at run time. The sealed test split is the first real exercise of the chain
(`chain --split test`).

### 12.1 Sealed test-split result (2026-11-29, run once)

Before the run, test-split gold anchors were built with `spans --split test`. The locator placed
74 of 75 chapters. The one it could not, a Travis County "Consent Motion" whose agenda has no
consent item, was agent-labeled `absent`, so abstaining counts as correct. The labels were made
from agenda text before any model saw the test split.

`chain --split test` sent 13 meeting calls to Particle, covering 75 chapters (65 main, 10
supplement), with no route failures:

| Measure | Test | Dev (composed) |
|---|---|---|
| Chapters titled by Particle / Nemotron / GLM / provider | 75 / 0 / 0 / 0 | 148 / 0 / 0 / 0 |
| Clean (no hard failure, wrong item included) | 0.960 | 0.980 |
| Wrong item (gold only; not a run-time check) | 0.040 (3 chapters) | 0.020 |
| Unchanged from the provider title | 0.080 | 0.108 |
| Standard title overlong | 0.000 | 0.000 |

Particle passed every run-time check, so the fallback stages were never called. The chain is
covered by unit tests (`test_chain_sends_failed_chapters_to_next_model_before_provider_title`)
but has not yet fired on real traffic.

Its only failures are wrong items, which the fallback cannot see. That makes a run-time item
check the overlay PR's main open question, for example cross-checking the cited span against the
deterministic locator. The three test chapters were not opened, to keep the split's outputs
uninspected. Results: `results/chain-d-test.json`.

### 12.2 Implementation: the default-off overlay (GH#2859)

The overlay PR builds §12 into production, with generation and serving both off by default.

- **Code.** `citypods/provider_chapter_titles.py` holds the prompt, validators, locator, job
  builder and answer finalizer. The eval harness now imports these from that module instead of
  keeping its own copies. Re-scoring all ten dev runs with the shared code gave byte-identical
  results. `ProviderChapterTitlesStage` (`stages.py`) runs alone in the new `chapter-titles`
  lane (`enrich --lane chapter-titles`, `.github/workflows/chapter-titles.yml`). The workflow is
  manual dispatch only; the rollout step adds a schedule and a `producer_triggers.yml` entry.
- **Its own block, not `reference_chapter_overlays`.** The audio lane owns the #1855 block, and
  that block is rebuilt deterministically. The titles live in `ep.provider_chapter_titles`, which
  only the `chapter-titles` lane writes (`_LANE_OWNED_BLOCKS`), so other lanes' merges never
  touch it. Deleting the block restores what was served before.
- **Serving precedence.** `episode_public_chapters` serves the validated standard title first,
  then the #1855 reference overlay, then the provider title. Serving stays behind
  `reference_chapter_overlays_enabled`. The feed chapters JSON and the meeting page get the
  standard title. The short title is stored for later use. Audio is unchanged: the M4A still
  embeds the provider titles.
- **Generation flag.** `provider_chapter_titles_enabled` (site config, default false). While it
  is false, the lane opens no work and queues nothing.
- **Per-chapter chain.** Each job is pinned to one model (`dispatch_shape: per_model`) and titles
  up to 10 chapters of one meeting. A chapter's next model is the first one in the lane's
  `models` order that has not failed it. Failures are recorded per chapter and model, and a
  chapter keeps its provider title (`provider_fallbacks`) only when every model has failed it.
  - **Model failures** move the chapter on: a terminal dispatch error, a rejected job, a
    malformed or unparseable reply, a missing chapter, or a run-time check failure.
  - **Transient failures** do not spend a model: transport, storage, or a lost Worker handle
    retries the same recipe on a later run.
  - **Resets.** A new agenda artifact (the key is content-addressed), a provider chapter change
    (`chapters_hash` over ids and titles), a prompt version change or a pipeline version change
    discards the state and cancels any queued jobs.
- **Run-time item check (locator cross-check).** When `locate_expected` finds exactly one anchor
  line for the provider title, the answer must cite it: its verified span covers that line, with
  no sibling overreach for `item`. Otherwise the chapter fails with `locator_disagrees` and goes
  to the next model. An abstention at a located anchor fails the same way. With no single anchor
  (absent or ambiguous), no item check applies.

  Dev split only, using the stored runs (no new calls):

  | Model | Wrong items caught | Wrong items missed | Correct answers rejected |
  |---|---|---|---|
  | Particle 1 | 3 | 0 | 1 of 145 |
  | Nemotron 3.5 Super VL | 11 | 1 | 1 of 122 |
  | GLM 5.3 flash | 3 | 0 | 1 of 144 |

  Chain on 148 dev chapters:

  | Checks | Wrong items | Titled by Particle / Nemotron | Provider fallbacks |
  |---|---|---|---|
  | Without the cross-check | 3 | 148 / 0 | 0 |
  | With the cross-check | 0 | 144 / 2 | 2 |

  This is circular in part, and so optimistic. Most gold anchors came from the same locator,
  with ambiguous and absent cases reviewed by hand (§12). The sealed test split was not
  re-scored with it.
- **Routes.** The reasoning settings from §12 are declared on the routes themselves
  (`reasoning_controls` in `provider_limits.yml`) and selected only by this lane's `reasoning`
  map. The tagger and `judge:sibling` also route to Nemotron but set no level, so they are
  unchanged. Verification status per route:

  | Route | Request setting | Verified |
  |---|---|---|
  | Nemotron, OpenRouter | `reasoning_effort: none` | 2026-11-29 |
  | Nemotron, NVIDIA | `chat_template_kwargs.enable_thinking: false` | in the eval |
  | Nemotron, Kilo | `reasoning_effort: none` | **no**: the Kilo token was invalid. The same setting was verified on Kilo's Nemotron Ultra route |
  | GLM 5.3 flash, NVIDIA | `reasoning_effort: low` | in the eval |

  GLM's `enable_thinking: false` returned HTTP 504, so `low` is used instead.
- **Reservation.** Ratio 25. It is sized to title about as many meetings a day as `chapter-agenda`
  and `chapter-locator` serve, one job each at ratio 10. A meeting needs ceil(chapters / 10)
  jobs, 2.23 on the eval's 35 meetings, plus roughly one fallback round (agent estimate).
  - **This lane:** at the 90,000-row cap, 701 jobs/day, about 280 meetings.
  - **Every other non-live lane** shrinks by about 15%, from 32.95 to 28.08 jobs per ratio
    point: `chapter-agenda` and `chapter-locator` go from 329 to 280 jobs/day, and
    `topic-tags:tagger` from 1,317 to 1,123.
  - **Live pool:** unchanged.
- **Reversibility.** The five tests from §9 are in `tests/test_provider_chapter_titles.py`, along
  with tests for the chain, transient failures, the resets and the locator check.
- **Gate before serving.** Before `reference_chapter_overlays_enabled` is turned on, the §9 check
  of embedded versus sidecar titles in podcast apps must pass.

### 2026-11-30 correction — GLM is named by its canonical model

This lane listed GLM as `z-ai/glm-5.3-flash`, the NVIDIA route's own model key. That spelling only
reached the NVIDIA leg because no other route used it; `nvidia_z_ai_glm_5_3_flash` lacked a
`model_key`, so the compiler keyed it under that spelling while every other lane's
`zai/glm-5.3-flash` list held only OrcaRouter and the stood-down BeatAPI legs. Giving the route
`model_key: zai/glm-5.3-flash` (2026-11-30) makes the spelling an alias of the canonical model, so
the lane now names `zai/glm-5.3-flash` directly, as every other lane does. The lane is still
disabled (`provider_chapter_titles_enabled` false), so nothing has run on the widened route set.

**Consequence when it is enabled.** A GLM fallback attempt may now be claimed on any GLM route, not
only NVIDIA. Only NVIDIA carries the verified `reasoning_controls.low` (§11); OrcaRouter and the
BeatAPI legs declare none, so a GLM attempt that lands there runs at its default reasoning, which
§11 measured as minutes-long and, with default thinking on, ending in a 504. Re-run the §11
measurement for those legs, or pin the attempt's route, before turning this lane on.

## 13. Final slice: embedded chapters carry the overlay, titles and images together (2026-11-30)

> **Superseded in part by §13.1 (2026-12-01):** the container is MP3 with ID3 chapters, not an M4A
> rewrite, and no ChapterForge dependency is needed. The renderer, sync-audit, backfill and GC
> requirements below still apply.

**Evidence.** A test feed (embedded titles `EMBEDDED: …`, sidecar titles `JSON: …`, same count and
starts) was run in podcast apps on 2026-11-30. **Overcast shows only embedded chapters**, so a
sidecar-only overlay is invisible there. AntennaPod prefers the sidecar when counts and starts match
(read from source, §12.2). Apple Podcasts, Pocket Casts and Podverse results were not reported when
this was written; do not assume them. Maintainer decision: the embedded chapters must carry the
overlay titles, and chapter titles and chapter images ship in the same slice, because both change
the same audio artifact.

**Requirements.**
1. **One renderer.** The embedded chapters and the `<podcast:chapters>` JSON are produced from
   one function over one chapter list (provider timing, order and count, overlay titles, slide
   images), so the two cannot drift. Flag off keeps today's output (format included) byte for byte.
2. **Titles and images together.** Review/61 D3 ("no embedded chapter artwork") is superseded for
   chapter images in this slice. A feasibility spike comes first: ffmpeg writes MP4 chapter text
   but not per-chapter image tracks, so the image path needs an MP4 tool (for example a QuickTime
   chapter-thumbnail track) or is dropped, and each target app must be shown to display it. No
   claim of image support until an app shows it.
3. **No audio re-encode.** *(Superseded by §13.1 item 5 for the MP3 container: an AAC M4A cannot be
   copied into an MP3 stream, so existing episodes are re-encoded.)* Embedding is a metadata rewrite
   of the existing audio (`-c copy`), not a new encode. It still changes the file's bytes, hash and storage key, so it is its own derived
   step keyed by the audio content hash and the chapter-set hash, and the enclosure URL, length and
   `audio_spec_hash` effects are decided in the PR (existing downloads keep their GUID).
4. **Orphan GC and storage.** The old object becomes an orphan the moment the feed points at the new
   one: `audio-gc.yml` and the reclaim windows (GH#496) must learn the new keys and keep the old
   object for its quarantine window; the cost plan states bytes added, egress, and rollback.
5. **Backfill, metered.** Newest episodes first through the shared pacing; nothing bypasses it.
6. **Sync audit.** A feed-health check compares embedded chapters (`ffprobe`) with the sidecar JSON
   for every episode that has an overlay (count, starts, titles, images) and files an issue when
   they differ; enabling serving waits on it being green over a sampled backfill.

**Order.** (a) Unify the renderer behind a default-off `embedded_chapter_overlays_enabled` flag,
tests as §9; (b) image feasibility spike with a per-app result table; (c) the metadata-rewrite step,
storage keys and GC; (d) backfill plus the sync audit; (e) enable. The remaining
`reference_chapter_overlays_enabled` gate (sidecar) is now satisfied by app evidence for the
embedded path; Overcast, Apple Podcasts, Pocket Casts and Podverse results go in a table here as
they are collected.

### 13.1 Podcast-app test results and decision (2026-12-01)

Test feeds on a temporary Cloudflare Worker (correct content types, byte ranges), tested by the
maintainer in Overcast and Apple Podcasts (iOS 27.0.1, followed by URL). Slides were labelled by time.

| Test | File and chapter data | Overcast | Apple Podcasts |
|---|---|---|---|
| Empty-title art chapters | M4A, ChapterForge | entries hidden, show art during them | art by time; no chapter list |
| Single-space title art chapters | M4A, ChapterForge | blank entries; art correct | as above |
| Independently timed image track | M4A, 3 titles, 6 images | index of 3; art on slides 1, 3, 5 only | art by time; no chapter list |
| Art-only CHAP, no title, listed in CTOC | MP3, ID3 | wrong | titles; no mid-chapter art |
| **C1:** art-only CHAP not in CTOC | MP3, ID3 | **fully correct** | correct chapters; art at chapter starts only |
| G1: C1 plus JSON sidecar | MP3, ID3, JSON | same as C1 | same as C1 |
| J1: JSON only | M4A, JSON | nothing | nothing |
| M1: embedded art plus JSON | M4A, ChapterForge, JSON | nothing | art at chapter starts; no list |
| X1: ffmpeg chapters (today's production writer) | M4A | nothing | nothing |
| X2: ChapterForge, no JSON | M4A | chapters 1, 3, 5 with art | art on 1, 3, 5; no list |
| X4: every art entry listed as "(cont.)" | MP3, ID3 | all six chapters and slides | all six chapters and slides |

Request log: the Apple Podcasts client fetched the feed and played the audio but **never fetched the
chapters JSON**; Overcast did fetch it (yet J1 showed nothing there). Apple's creator documentation
says feed chapters are ingested at its next crawl of the RSS feed, so the JSON is expected to take
effect only for a show in the Apple Podcasts catalog, which a followed-by-URL feed is not. That is
unverified.

**Decision (maintainer): MP3 with ID3 chapters as in C1, plus a spec-correct JSON sidecar that is
hoped to work once shows are in the Apple Podcasts directory.**

1. **One chapter list, two renderings.** ID3: a CHAP frame (title and image) for every titled chapter
   and every art change; the top-level CTOC lists only the titled chapters; art-only CHAP frames are
   left out of the CTOC. JSON: titled chapters, plus art changes as `"toc": false` entries that repeat
   the parent title, with absolute https image URLs, referenced by `<podcast:chapters
   type="application/json+chapters">`.
2. **Expectations.** Overcast: fully correct (C1). Apple Podcasts today: correct chapters with art at
   chapter starts (C1). Mid-chapter art in Apple depends on its server-side JSON ingestion honoring
   `toc: false`, which is not documented and cannot be tested without a catalog-listed show; if it
   ignores them, C1 behavior stands. X4's visible "(cont.)" entries remain an opt-in per feed.
3. **Apple's guidelines clash with item-level chapters:** at least three chapters, no more than six an
   hour, at least two minutes each, titles under 45 characters and five words, and 3000 x 3000
   chapter art. Slides are captured at video resolution (review/61), so the art is not 3000 px.
   Verify in Apple Podcasts Connect before relying on the sidecar there.
4. **Overcast reads the JSON as well**, but J1 showed nothing from it. The minimal-JSON test
   (§13.2) found no JSON-only path, so Overcast cannot depend on the sidecar. Keep the JSON and the ID3
   chapters identical so the two sources cannot disagree.
5. **Container change, gated by the flag.** With `embedded_chapter_overlays_enabled` off, the pipeline
   keeps writing today's M4A byte for byte. With it on, new encodes go straight to MP3 from the source
   audio. Existing episodes are **re-encoded** to MP3 (AAC cannot be stream-copied into MP3); the plan
   states the quality loss (transcode from AAC versus re-encode from source), bytes, egress and
   rollback, new storage keys and enclosure type, and orphan-GC learning the new keys (GH#496). Both
   flags stay default off until the sync audit (§13, requirement 6) is green.
6. **Open check.** X1 suggests the chapters the pipeline writes today do not appear in Apple Podcasts
   or Overcast. Confirm with one real production episode.
7. **Audit tooling.** `ffprobe` may not read the images inside CHAP frames (FFmpeg's ID3 chapter
   reader skips non-text subframes such as APIC; the deployed version is unchecked). The sync audit
   therefore reads the ID3 tag with a tag library or its own parser, and a fixture test with
   distinct images per CHAP must pass before serving is enabled.
8. **Audit comparison rule.** An art-only entry is a CHAP frame with no TIT2 that is absent from the
   top-level CTOC. It is matched by start time to a JSON `"toc": false` entry, and its expected JSON
   title is the title of the preceding titled chapter (the parent). Titled chapters compare title,
   start and image; art-only entries compare start, image and the parent-title rule (as amended by §13.4: `<parent title> - s<n>`).

### 13.2 Minimal-JSON test result (2026-12-01)

Question: does either app show chapters from `<podcast:chapters>` when the audio has no embedded
chapters and the JSON is as simple as possible? Four M4A episodes on a throwaway Worker, followed by
URL in Overcast and Apple Podcasts: N1 JSON served as `application/json+chapters`, N2 as
`application/json`, N3 and N4 variants of the same minimal text-only chapter list.

Result: **no chapters and no chapter art in any of the four episodes, in either app**, and the Worker
logs showed no fetch of the JSON files. This confirms J1 (§13.1): on a plain custom feed neither app
uses the JSON. The earlier Overcast fetch of the JSON (G1) happened for an MP3 that already had ID3
chapters.

Consequences: ID3 chapters in the MP3 remain the only verified path in Overcast. Whether Overcast or
Apple Podcasts read the JSON for a show listed in the Apple Podcasts directory is still untested; a
question to the Overcast developer is open. Do not describe the sidecar as working in any app until a
directory-listed show proves it. The test Worker was deleted after the result.

### 13.3 Distribution plan: chapters, titles and art (2026-12-01)

Inputs: the app tests in §13.1–13.2 and a third-party research pass on app behavior (2026-12-01),
which gives a primary source and a confidence label for every claim. Code reads are of the apps'
default branches on 2026-12-01. Maintainer approved this plan on 2026-12-01. It **replaces §13.1
item 1's JSON slide entries**; everything else in §13.1 stands.

**Evidence that shaped it.**

| App | Embedded ID3 (C1 layout) | `<podcast:chapters>` JSON | Source |
|---|---|---|---|
| Overcast | Titles and slide art correct; art-only CHAP hidden | Nothing on a URL-followed feed | §13.1 C1, §13.2 |
| Apple Podcasts | Titles correct; art only at chapter starts | Nothing on a URL-followed feed; catalog shows ingest at crawl | §13.1, Apple creator docs |
| Pocket Casts iOS | Reads CTOC; hides off-CTOC entries, shows their art | Decoder ignores `img` and `toc` | Source code |
| Pocket Casts Android | Ignores CTOC: every CHAP becomes a chapter (blank title) | Drops whole `toc: false` entries; embedded wins | Source code (`EpisodeFileMetadata.kt`) |
| AntennaPod | Ignores CTOC: every CHAP is a chapter, untitled ones named by index | Ignores `toc` and `endTime`; the longer list wins | Source code (`ChapterReader`, `ChapterUtils`, `ChapterMerger`) |
| Podcast Addict | Shows images inside a chapter without listing them (2020, sample from the Overcast developer) | Supported | Release notes |
| Podverse | Unverified | Honors `toc`; `toc: false` entries need `endTime` | Source code |
| Spotify | Unverified | Unverified | Reads description timestamps only (creator docs) |

The C1 layout is the one Overcast's own encoder, Forecast, writes.

**Plan.**

1. **Embedded ID3 in MP3 is the primary path** (C1): a titled CHAP in the top-level CTOC for every
   agenda chapter, and an art-only CHAP outside the CTOC for every slide change. Embedded chapters
   also win over JSON in Pocket Casts on both platforms.
2. **The JSON sidecar carries titled chapters only.** Each entry has `startTime`, `endTime`, the
   title, and the image showing at its start (absolute https URL). Slide entries (`toc: false`)
   are left out: AntennaPod would list them as chapters and its longer list would win, Pocket Casts
   Android drops them, Pocket Casts iOS ignores their images, and Apple's handling is undocumented.
   A per-feed opt-in may add them later, only after a catalog-listed show proves Apple uses them.
3. **Episode description timestamps** from the same chapter list (start at 00:00:00, at least
   three), for the agenda chapters only; slide entries never appear there. They are the only
   chapter source Spotify documents, and Apple and Podcast Republic also read them.
4. **One renderer** writes all three from one chapter list (§13 requirement 1); the sync audit
   (§13 requirement 6, §13.1 items 7–8) compares ID3, JSON and description.
5. **Titles.** Chapters (ID3, JSON, description) use the short title, at most 45 characters (Apple's
   recommendation; its five-word guideline is advice and does not fit agenda items). The website
   and meeting page use the standard title (about 65). Item-level chapters stay, although Apple
   recommends at most six an hour and two minutes each: those are advice, not limits. Title quality
   was reworked on the dev split before any of this is enabled (§14).
6. **Art.** Each slide is centered on a square, opaque background (no alpha), JPEG at about
   1400 px. Apple recommends 3000 x 3000, but no minimum is enforced and the slides come from video,
   so upscaling adds bytes without detail. Consecutive duplicate slides are dropped, and slides on
   screen for under about 10 seconds are skipped. A titled chapter with no slide uses the meeting or
   feed art, since Apple expects art on every chapter.

**Known limitation (Android).** Pocket Casts Android and AntennaPod ignore the CTOC, so the art-only
CHAP frames show as extra chapters there: blank titles in Pocket Casts, index numbers in AntennaPod.
The maintainer cannot test Android apps, so this rests on source code. A mitigation testable on iOS
is **C2**: give each art-only CHAP a TIT2 that repeats its parent chapter's title, still outside the
CTOC. Android lists would then show readable repeats instead of blanks. C2 ships only if Overcast,
Apple Podcasts and Pocket Casts iOS behave as they do with C1.

**Remaining checks before enabling.**
- ~~C2 on iOS~~ done, see §13.4 (C4 layout adopted).
- §13.1 item 6: confirm with one production episode that today's M4A chapters show in neither
  Overcast nor Apple Podcasts. FFmpeg writes both a Nero `chpl` atom and a QuickTime chapter track,
  so earlier M4A results do not show which of the two an app read.
- Apple catalog behavior for the JSON (needs a catalog-listed show or the Overcast developer's
  answer); it only decides the per-feed slide opt-in.

**Order** (superseded by §13.5)**.** (a) `titles-v2` on dev; (b) the renderer behind `embedded_chapter_overlays_enabled`
(ID3, JSON, description); (c) the slide-art pipeline; (d) the C2 iOS test (done, §13.4); (e) MP3 re-encode
backfill with orphan GC and the sync audit (§13.1 item 5); (f) enable.

### 13.4 Slide-entry layout test: C1–C4 (2026-12-01)

Test feed on a throwaway Worker (deleted after the results), five 90-second MP3 episodes. Each has
three agenda chapters and six numbered, time-stamped slides, all as ID3 CHAP frames with images;
only the three agenda chapters are listed in the top-level CTOC. Followed by URL on iOS by the
maintainer.

| Episode | Agenda chapter end | Slide entries | Overcast | Pocket Casts iOS | Apple Podcasts |
|---|---|---|---|---|---|
| C1 | its first slide's end (15 s) | untitled | all slides; chapter progress ends at 15 s | slides 1, 3, 5 only; fallback title during 2, 4, 6 | as Pocket Casts |
| C2 | 15 s | repeat the chapter title | as C1 | as C1 | as C1 |
| CJ | 15 s | as C2, plus titled-only JSON | as C1 | as C1 | as C1 |
| **C3** | **next agenda chapter's start** | **untitled, nested inside it** | **all slides; correct progress** | **all slides; correct titles** | chapters correct; slides 1, 3, 5 only |
| **C4** | next agenda chapter's start | repeat the chapter title, nested | as C3 | as C3 | as C3 |

Request log: Overcast's server and Pocket Casts fetched the titled-only JSON; Apple Podcasts did
not. Overcast's server also downloaded each MP3 itself, so it appears to read chapters server side.
The JSON changed nothing visible (CJ matched C2).

**Finding.** The fault in C1/C2 was the agenda chapter's end time, not the slide entries' titles.
When each agenda CHAP runs until the next agenda chapter starts and the slide CHAPs sit inside it
(overlapping, outside the CTOC), Overcast and Pocket Casts iOS show every slide with the right title
and progress. Apple Podcasts shows the right chapters but art only at chapter starts, the same
limit as §13.1; nothing tested changes that.

**Layout (amends §13.3 item 1).** Agenda chapters span to the next agenda chapter's start (the last
to the end of the audio). Slide entries are nested inside them, outside the CTOC, each ending at
the next slide change or the parent's end. Slide entries are titled
**`<parent title> - s<n>`** (maintainer decision, 2026-12-02), where `n` counts the slides within
that agenda chapter and starts at 2, because the agenda chapter's own entry carries its first slide
(so a chapter with ten slides has entries `- s2` to `- s10`). Titles on slide entries cost nothing
on iOS (C3 and C4 behave the same); they are only seen in players that ignore the CTOC, such as
Pocket Casts Android and AntennaPod (§13.3), where they read as numbered slides of the right agenda
item instead of blank or index-numbered entries. The 45-character limit applies to the agenda title;
the suffix may run past it. The C2 check in §13.3's remaining checks and order is done. The sync
audit (§13.1 item 8) compares slide entries by start time, image and this title rule, and also
checks that each agenda chapter's end equals the next agenda chapter's start.

### 13.5 LLM-titles-only gate, encode phasing and slide fill (2026-12-01)

Maintainer decisions, 2026-12-01. They amend §13.3 items 5–6 and its order.

**Only LLM titles are embedded.** Provider titles are never written into the MP3's chapters, the
JSON sidecar or the description timestamps. LLM short titles are better, and they are the only ones
checked against the 45-character limit.

**Encode gate.** An episode becomes eligible for the MP3 step only when the `chapter-titles` lane has
**finished** it: every chapter carries a validated LLM short title (at most 45 characters) for the
episode's current chapter set (`chapters_hash`), agenda artifact and prompt version.
- **Pending.** Titles not yet generated (queued, running, retrying): the episode keeps its current
  M4A and the MP3 step does not run. There is no timeout that falls back to provider titles.
- **Provider fallback.** *Superseded by §14.19:* a chapter that every model in the chain failed
  (`provider_fallbacks`) no longer blocks the episode. It is encoded with the provider title,
  title-cased and clipped to 45 characters, and counted on the status page.
- **Invalidated.** A reset (new agenda artifact, chapter change, prompt or pipeline version change,
  §12.2) makes the episode pending again. An episode already on MP3 keeps serving its current file
  until the new titles finish, then gets one ID3 tag rewrite (no audio re-encode).
- **Scope.** *Amended by §13.8: the gate and the lane cover every episode with chapters, from any
  source.* As first written, the gate applied to episodes with provider chapters, the only ones this
  lane titled.
  Episodes whose chapters come from another source keep their current behavior until that source
  is held to the same short-title rule; this section does not change them.

**Why gate instead of rewrite later.** Changing chapter titles in an MP3 only rewrites the ID3 tag,
but it still produces a new file, a new storage key, a full re-upload and an orphan for GC. Waiting
for the titles means each episode is uploaded once.

**Order (replaces §13.3's).** (a) `titles-v2` evaluation and the chain re-freeze (§14);
(b) **title generation on** (`provider_chapter_titles_enabled`), serving still off, so the lane
titles existing episodes; (c) the one chapter renderer (ID3 in the C4/§13.4 layout, titled-only
JSON, agenda-only description timestamps) behind `embedded_chapter_overlays_enabled`, with the
encode gate above; (d) the slide-art pipeline; (e) MP3 backfill of gated episodes, newest first,
with orphan GC and the sync audit; (f) enable serving.

**Step (e) started 2026-12-06.** `embedded_chapter_overlays_enabled: true` with
`embedded_chapters_per_run: 25`; serving stayed off until step (f) on 2026-12-17 below, so feeds
kept the M4A. Before raising the cap or starting step (f): check the first MP3s in a
throwaway feed in Overcast, Apple Podcasts and Pocket Casts (C4 chapters, `sq3` art), confirm the
sync audit is clean, and watch `/admin/status` (`on_mp3`, `chapter_titles` shares).
First run (2026-12-06, audio run 47671972526): 1 MP3, because `run_stages` re-checked audio
dirtiness without `embedded_chapters_enabled` and skipped every episode whose M4A was already
current; fixed in the following PR. Finished episodes in sources whose audio never downloaded
(e.g. Arlington Tomorrow Foundation, `truncated-backoff`) defer as `embedded-no-hosted-m4a`.
The cap is per audio shard, so each four-shard run makes 100 MP3s (six runs 2026-12-07..09: 100
each, no errors). The sync audit (GH#3057) reported slide-art `APIC` mismatches because slide art
is identified by recipe and source slide, not by a byte hash; it now requires a JPEG, and the same
bytes for the same art id, for those entries, and compares bytes only for content-hash ids. It
cannot detect a wrong but valid picture on a slide entry.

**Step (f) enabled 2026-12-17.** `reference_chapter_overlays_enabled: true`, so feeds and meeting
pages serve chaptered MP3s, their JSON sidecars and notes TOC, and agenda-grounded provider
chapter titles. The gates: the maintainer's throwaway-feed app check was clean; the daily feed
health audit run 50120320569 (2026-12-17) had no `embedded-chapter-sync` findings; and the
`/admin/status` snapshot at 17:45 UTC showed 17,957 gate-finished episodes, 1,993 `no_agenda`, 0
`mp3_awaiting_titles`, 1,484 `on_mp3`, and 205,677 chapter titles split 97.3% LLM, 0.87%
provider fallback and 1.89% position-only. The MP3 backfill continues at 25 uploads per audio
shard per run; episodes without an MP3 keep the M4A until their MP3 is made. The transcript-window
tier was enabled by maintainer decision on 2026-12-22
(`provider_chapter_titles_transcript_fallback_enabled: true`, GH#3270).

**Slide fill (amends §13.3 item 6).** The square canvas is filled from the slide's own edges, not a
fixed background: sample the top and bottom rows separately, and when each is close to one colour,
fill the space above with the top colour and below with the bottom colour, so the slide appears to
continue. When an edge is not uniform (photos, gradients, a camera view of the room), fall back to a
blurred, stretched copy of the slide behind it, and to a neutral dark fill if that also fails. The
result is still opaque JPEG at about 1400 px. Tests cover a solid slide, a two-tone slide and a
photographic one.

### 13.6 Implementation: the renderer and the encode gate, step (c) (2026-12-01)

Built default off (`embedded_chapter_overlays_enabled: false`), in `citypods/embedded_chapters.py`
and `citypods/id3_chapters.py`. Decisions made in the code, for review:

- **Gate states.** `finished` (encodes); `pending` (not started, in flight, or reset); `untitled`
  (completed, but a chapter has neither a valid short title nor a provider title to fall back
  on); `no_agenda` (provider chapters, no agenda artifact, so the lane cannot title it). *Amended
  by §14.19:* the former `fallback` state is gone; a `provider_fallbacks` chapter, an abstention or
  a short title over 45 characters takes the fallback title, and the `finished` reason names which
  kinds did (`finished:provider-fallbacks`). The 45-character check is the gate's own (the lane's
  `short_overlong` flag is soft). Counts by state and reason are on `/admin/status`.
- **One stored plan.** The MP3's chapter plan is stored on the record (`audio.embedded.chapters`)
  when the MP3 is uploaded, and the JSON and notes TOC render from it, so all three describe the
  file being served, even while newer titles are pending.
- **Times.** Agenda chapters start on whole seconds (the JSON's resolution) and the first starts
  at 0 (the description TOC must, and the Dallas `a17c9f05fee50b62` sidecar started at 43 s while
  the embedded chapters started at 0). Two provider chapters on the same second keep the first.
- **Art.** The slide on screen at an agenda chapter's start is that chapter's `APIC` and `img`;
  later slides become nested `- s<n>` entries from 2. Step (d) supplies art through the `art_for`
  hook; until then no slide entries are written.
- **TOC.** `H:MM:SS Title` lines in `<description>` and `content:encoded`, audio feed only (the
  times are on the served audio clock), and only with at least three chapters.
- **Serving.** Production of MP3s needs `embedded_chapter_overlays_enabled`; serving them (the
  `audio/mpeg` enclosure, sidecar, TOC) also needs `reference_chapter_overlays_enabled`, which is
  step (f). Hosted enclosures now advertise `audio_bytes` instead of `length="0"`.
- **Re-encode vs rewrite.** A reset over the same M4A keeps the MP3 serving, then gets one ID3
  rewrite of it. An MP3 serves only while its source M4A is the episode's current one: a new M4A
  (new audio, or new provider chapters, which are part of the M4A's audio spec) falls back to
  that M4A until its titles finish and a new MP3 is transcoded. An M4A left from an older recipe
  (a deferred re-encode) is never transcoded, since the current chapters may not fit its clock.
- **ID3v2.3**, UTF-16 text, `CTOC` flags top-level and ordered. Transcode is `libmp3lame` at the
  site's `audio_max_kbps`, mono; the deployed ffmpeg's `libmp3lame` support is unchecked.
- **Metering.** Newest first; `embedded_chapters_per_run` caps uploads per run, shared across
  the global queue's per-episode `AudioStage` calls; a failed target
  is retried after 24 hours. The backfill (e) and orphan GC of superseded MP3s use these hooks;
  the M4A stays referenced so turning the flag off falls back to it.

### 13.7 Implementation: square slide art, step (d) (2026-12-02)

`citypods/slide_art.py`. Each stored slide (a 1280 x 720 JPEG from the `slides` lane) becomes
square, opaque art of 1400 x 1400 px, progressive JPEG at quality 85 (lowered only to stay under
350 KB). Decisions made in the code, for review:

- **Source and key.** Art is drawn from the stored slide, never from video, and stored once under
  `slides/<uid>/sq2-<slide hash>.jpg`. Its identity (`sq2` recipe plus the slide's content hash) is
  known without fetching, so the dirty check and the plan need no I/O. `referenced_audio_keys`
  keeps the art live; bumping `ART_TAG` makes new art and leaves the old to orphan GC.
- **Which slides.** Slides on screen under 10 s are skipped and a slide that follows itself is
  dropped. A slide that cannot be read costs its own image only; the chapters are rebuilt without
  it. A new slide set, like a title reset, makes the episode dirty and gets one ID3 rewrite.
- **Capture junk.** Stored slides can carry a green line, near-black rows and a fade along an
  edge, or a black column. `trim_borders` crops those (at most 20 px, only when the edge starts
  with a junk-coloured row, so a dark slide is untouched) and `trim_bars` crops symmetric black
  letterbox or pillarbox bars when what is left is a common screen shape.
- **Fill rule.** Each edge is sampled at full resolution (three rows, just inside the border). An
  edge colour is used only when the edge is one colour (90% of its pixels within a small
  distance), and that colour fills at least 20% of the slide **beyond the outer 12% of rows**. A
  thin header bar or footer rule of another colour is therefore a strip, not a background. When
  an edge is a strip and the slide has a main background (one colour covering at least 40% of
  it), the main background fills that side instead, so a slide with a dark header over white gets
  white bands. Two-tone slides keep each side its own colour.
- **Decorated edges.** A logo, swoosh or caption that touches an edge (the edge is at least 80%
  main background) does not stop the main background continuing; the decoration ends at the
  slide's edge. Bars down both sides of the slide (an Austin video frame) do stop it.
- **Edge wash.** Photographs, gradients, split designs, video frames and anything with no clean
  background get bands made from the rows beside them: each edge strip (5% of the slide) is
  stretched over the band and blurred, then fades toward the slide's overall colour away from the
  slide. A branded header's colour continues upward, and a loud footer is not stretched into
  stripes. The first design (a blurred copy of the whole slide) pulled colours from the far side of
  the slide and was rejected after review. A slide that does not span the width (portrait) uses
  that blurred copy.
- **Result on 144 real slides** (Addison, Arlington, Austin, Dallas; after the junk trim): about
  two thirds continue in a solid colour and the rest use the edge wash. The maintainer reviews a contact sheet
  before enabling.

### 13.8 Our own chapters go through the same title lane (2026-12-03)

Maintainer decision, 2026-12-03, amending §13.5's scope. The goal of the chaptering work is an
LLM short title on every chaptered episode, whoever made the chapters, and an MP3 once the lane has
finished it. §13.5 and §13.6 scoped the lane and the gate to `source_chapters`, which left out
episodes whose chapters are not provider chapters. A read of production state on 2026-12-03
(32,312 retained episodes) found 14,039 with provider chapters (none finished yet), 5,475 with
served-only `chapters` and no `source_chapters`, 3,629 with `generated_chapters`, and about 10,800
with no chapters. What the 5,475 are matters:
- about 4,900 are multi-source (concatenated) meetings whose chapters are the provider's, mapped
  to served time ("Call to Order", "Consent Agenda");
- about 400 are concat part markers ("Dallas Park Board (Part 1 of 2)"), which name no agenda item;
- about 150 are single-source episodes the `chapters` stage has not yet stamped.
Chapters we generated exist on 3,629 episodes: 2,008 have only those, 1,614 also have a published
set (published chapters win, as in the feeds), and 7 are other mixes.

**Decision.** Of the two options (roll the title rules into chapter generation, or send the
generated chapters through the title lane), the lane is used: it already has item-window
location, grounding, the 45-character check, the chain, the fallback, reset on any chapter change
and the status counts, and generation stays a separate stage with its own versions.

**Built.**
- `_chapter_title_rows` keys a title state to the episode's published chapters: provider chapters,
  else the stored served chapters, else `generated_chapters`. A set made only of concat part
  markers is skipped (generated chapters stand in if present, else the episode is not
  applicable). Provider episodes are unchanged.
- `has_titleable_chapters` replaces the `source_chapters` guard in `episode_needs_chapter_titles`,
  the lane's `work_items` and `title_gate`. `not_applicable` now means no chapters to title.
- **Location by evidence.** A generated chapter keeps `evidence_text`, the agenda text its locator
  quoted. `locate_chapter` finds the window from it and falls back to the title (provider chapters
  have no evidence, so they are located as before). On 270 chapters of 40 random generated
  episodes, locating by title found the right agenda line for 33% (62% absent, 3% ambiguous, 2%
  wrong); locating by evidence found it for 87% (10% absent, 4% ambiguous, none wrong).
- The generated title is the lane's hint when no line is found, and the §14.19 fallback (title-cased,
  clipped to 45 characters) when every model fails the chapter.
- `/admin/status` gate counts include these episodes.

**Time basis, checked.** Generated anchors declare `served` time and carry a transcript hash. For
314 episodes with both a published and a generated set, the start of each chapter present in both
differs by a median of 2.2 s (90th percentile 30 s, 93% within 60 s), with no systematic offset,
so the generated starts are on the served clock. The 2,008 generated-only episodes use the same
code path but cannot be compared this way.

**`generated_chapters_enabled`.** It has been false since it was added (2026-08-09, "reversible
served-time chapter overlay"): its comment keeps generated chapters shadow-only "until the frozen
provider-chapter validation gate passes", and the eval inventory still lists the locator's
admission bar as not frozen and its test split as spent. The MP3 and sidecar render from
`episode_public_chapters(include_generated=True)` whatever that flag says, so they publish
generated chapters once the §13.5 serving flags are on. Turning the flag on additionally publishes
them in feeds and on pages for the 2,008 generated-only episodes.

**Decision: published (2026-12-03).** The maintainer turned the flag on, waiving the unmet gate,
in its own config-only change (#2964). It applies only where there are no provider or served
chapters, so no published chapter set changes, and the clock check above is the evidence for the
served-time starts. It is reversible by setting the flag false; the eval inventory's open item (a
frozen admission bar for `chapter-locator`) is unchanged. The flag is in the page context hash,
so the next build re-renders every episode page and feed.

### 13.9 Cost and quality plan (2026-12-05)

Resolves §13 requirement 4 and the #2859 MP3 cost-and-quality plan before step (e) backfill.

**Live production M4A check (§13.1 item 6, 2026-12-05).** Tested *City Council Meetings – Nov 05, 2026* (9 `ffmpeg`-embedded chapters) in the live `austin-tx-city-council` feed: **Overcast** displays all chapters; **Apple Podcasts** displays none. Combined with §13.1 (ChapterForge M4As omit the chapter list in Apple Podcasts and break mid-chapter slide art in Overcast), MP3 + ID3 (`C4`) remains necessary.

**Codec and quality choice.** Maintainer confirmed **96 kbps mono CBR `libmp3lame`** (`-ac 1 -b:a 96k`), already wired in `citypods/embedded_chapters.py:transcode_args`:
- 96 kbps mono gives spoken-word content the per-channel bit budget of 192 kbps stereo in LAME 3.100 without joint-stereo phase artifacts.
- CBR avoids VBR Xing-table drift on HTTP byte-range seeks for chapter jumps in iOS players.
- Once `embedded_chapter_overlays_enabled` is on, new episodes encode directly from source audio (no M4A → MP3 generation loss); only existing archived M4As are transcoded.

**Measured archive storage & egress (production state snapshot, 2026-12-05).**
- **Full archive:** 32,325 retained episodes; 28,794 with hosted M4A audio (**2.038 TB**).
- **Chaptered subset:** 17,733 chaptered episodes; 17,527 with hosted M4A audio (**1.223 TB** M4A). Across the 16,533 with recorded duration (`30,739.4` hours; 994 missing duration), 96 kbps mono CBR (`43.2 MB/hr`) adds **1.328 TB** (`1.208 TiB`) of MP3 audio — **~1.41 TB** scaled across all 17,527 chaptered episodes.
- **Slide art overhead:** 449 episodes currently have eligible `slide_refs` (`citypods/slide_art.py`); 12 sampled 1400×1400 square JPEGs average ~149 KB (90–221 KB), adding < 1 GB across the archive (both as cached square-art objects and ID3 `APIC` frames).
- **Backfill egress:** Transcoding reads each existing M4A once from B2 (~1.22 TB total download across the metered backfill) and uploads ~1.41 TB of MP3s. Serving egress replaces M4A downloads with MP3 downloads (~15% larger per hour than the 1.223 TB M4A baseline).

**Rollback and retention.**
- `ep.audio` keeps the M4A key and bytes untouched; the MP3 lives under `<m4a-stem>-ch<hash>.mp3` (`ep.embedded_audio`). Turning `reference_chapter_overlays_enabled` or `embedded_chapter_overlays_enabled` off immediately reverts feeds to the M4A with zero re-encoding.
- Because the M4A remains referenced on every episode record, both M4As (~1.22 TB) and MP3s (~1.41 TB) coexist in B2 until an explicit future decision drops M4A retention. `audio-gc.yml` already tracks `embedded_audio` keys and enforces the 7-day orphan quarantine.

## 14. Title quality: length per surface, absolute rubric and `titles-v2` (2026-12-01)

Design and eval only. No production enablement, flag, config or route change. Dev split only (148
chapters, 24 meetings); **the sealed test split was not run**. Model calls: about 114 on free
routes (Nemotron 66, GLM via OrcaRouter 44, two route probes, plus two stopped GLM-NVIDIA calls
and two refused Particle calls), against a stated budget of about 115. Every number below
re-scores without calls from `evals/chapter-titles/results/`; the consolidated output is
[`titles-v2-summary.json`](../evals/chapter-titles/results/titles-v2-summary.json).

### 14.1 Length target per surface

**Maintainer decision (2026-12-01, §13.3 item 5):** every
chapter surface uses the **short title, at most 45 characters**; the website and meeting page use
the **standard title, about 65 characters**. Apple's five-word guideline is advice only, since
agenda items rarely fit it, so it is a soft preference, not a rule. Short-title quality matters
most, because podcast apps show it.

| Surface | Title | Limit | Evidence |
|---|---|---|---|
| ID3 CHAP | short | 45 characters (hard); five words preferred | Apple's chapter guidance asks for under 45 characters; podcast apps show chapter lists in one narrow line. |
| JSON sidecar | short | same as ID3 | §13.1: the sidecar carries titles identical to the ID3 frames, and the sync audit compares them. |
| Episode description timestamps | short | same as ID3 | Maintainer decision (§13.3). Today `citypods/feeds.py` writes only `<podcast:chapters>`; no chapter title text is rendered in item descriptions yet. |
| Website / meeting page | standard | ≤65 asked, ≤75 checked | The ranker preferred richer titles: in r1+r2 the longer LLM title won 73 of 130 decided pairs (57 for the shorter), the median first-ranked title was 52 characters, and 39 of 59 first-ranked titles were over 45. |

So there are two lengths: the short title for every surface an app shows, and the standard title
for the web. The rounds so far ranked the standard title only; no person has yet judged the short
titles (§14.7).

### 14.2 Absolute rubric

The r1/r2 rankings are relative: they order candidates for one chapter, so they cannot say whether
a title is good enough, or compare runs that were never ranked together. The rubric scores one
title on one surface, 0–5. **`app` (the short title) is the primary surface**; `page` (the
standard title) is secondary.

**Mechanical part** ([`citypods/chapter_title_rubric.py`](../citypods/chapter_title_rubric.py),
tests in `tests/test_chapter_title_rubric.py`). One point each:

1. **grounded**: the right agenda item, with nothing invented. The caller supplies this. The eval
   uses the gold anchor plus the hard validators (§6); production would use the locator
   cross-check plus `runtime_failures`. A title that is not grounded scores **0**, whatever else
   it does.
2. **specific**: the title carries at least one distinctive word of the item's own agenda text,
   leaving out agenda boilerplate and function words, and it is not a bare position ("Item 3A").
   Procedural chapters, and items whose text has no distinctive word, pass with a plain name.
3. **readable**: no outline marker, bare position, leading boilerplate verb, legal residue,
   all-caps text or unexplained acronym.
4. **detailed**: at least 2 distinctive words on `app` or 3 on `page`, or all the words the item
   has.
5. **fits**: at most 45 characters on `app`, 75 on `page`. More than five words on `app` is
   reported as the soft flag `over_five_words` and costs no point.

`rubric` scores the title that would be **served**. A run-time failure or an abstention serves the
provider title, which is scored too; a wrong item scores 0. `rubric-chain` does the same for a
composed chain with production's run-time checks, including the locator cross-check
(`locator_disagrees`).

**Judgement part**: shown on the ranking page under "Rubric". Its four parts map to the eval
flags `wrong_item`, `unsupported`, `generic` and `awkward`.

- **Right item**: names this chapter's agenda item, not a neighbour, its section or a sibling.
- **Nothing invented**: no outcome, name, amount, place or purpose that the agenda does not give.
- **Specific**: a resident could tell this item from the others in the meeting.
- **Readable**: plain words a resident understands at a glance.

**Check against the rankings** (`rubric-round r1 r2`). A pair of candidates the maintainer ordered
counts as agree when the higher-ranked one scores higher, disagree when it scores lower, and tie
when the scores are equal. The maintainer's wrong-item and unsupported flags override the gold for
grounded.

| Round, surface | All pairs: agree / disagree / tie | Model vs model only |
|---|---|---|
| r1, page | 72 / 11 / 47 | 9 / 8 / 43 |
| r2, page | 94 / 12 / 65 | 16 / 11 / 61 |
| r1, app | 74 / 11 / 45 | 12 / 8 / 40 |
| r2, app | 87 / 7 / 77 | 7 / 6 / 75 |

The rubric reliably separates LLM titles from provider titles: the provider cell scores about
2.8–3.0, against 3.7–5.0 for model cells in both rounds. On the page surface its cell order matches
r2 (Particle e/d, then GLM, Gemma, Nemotron); on the app surface it puts Nemotron second. **It does not reliably separate two good model
titles**: most model-vs-model pairs tie, and on the app surface the decided pairs are near chance.
That is expected, since r1/r2 ranked the standard title, not the short one, but it means the
primary surface is the least validated. Two settings (page limit 75, detail threshold 3) were
chosen on r1+r2 from 16 configurations, so even the page agreement is in-sample. Use the rubric as
a floor and as a regression check between runs, not as a substitute for a ranking round.

### 14.3 What changed in the prompt (`titles-v2`) and why

The new prompt is `SYSTEM_PROMPT_V2` in `citypods/provider_chapter_titles.py`. v1 is unchanged, and
`PROMPT_VERSION` is still `titles-v1`. Two drafts were run. `titles-v2a` is kept verbatim in the
harness (`DRAFT_PROMPTS`) so its run file stays reproducible; `titles-v2` is the second draft.

| Change | Why (a failure seen in v1 runs and in the r1/r2 flags) |
|---|---|
| Short title: 2–5 words and ≤40 characters (v1: ≤35 characters, no word limit) | Aim under the 45-character limit. It was written before the five-word rule became advice only (§14.1), so a later draft should keep "≤40 characters" and drop the hard word count. |
| "Name what sets this item apart", with an invented example | r2 `generic` titles ("Historic Case Review") and failures on the specific point. |
| Standard title: the same subject plus one or two concrete facts; ≤9 words (v2) | The ranker preferred richer page titles (§14.1). |
| "Count the words; drop the body's own name, the year, category words, then lesser facts" (v2) | Nemotron overshot both limits in v2a. |
| A list of banned leading verbs (adds Briefing, Review, Hold, Conduct) | Boilerplate leads were the top readability issue in v1. |
| No acronyms: spell them out in the standard title, drop them in the short (v2) | Unexplained acronyms were 5–11% of v1 titles. |
| Leave out outline, case and contract numbers, bracketed sponsors, and "and any appropriate action" | Legal residue and outline markers in v1. |
| "For a bare position, use the previous and next chapters to place it" (matching) | Provider titles like "Item 3A" carry no subject. **This line is the likely cause of a new wrong-item failure in GLM v2 (§14.4).** |

### 14.4 Results (dev, 148 chapters)

Single model, as served (`score`, `rubric`). App score is the primary column:

| Run | Clean | Invalid | Short >45 | Over five words | **App score / full** | Page score / full | Standard >75 |
|---|---|---|---|---|---|---|---|
| Particle 1, v1 (2026-11) | 0.980 | 0 | 0.000 | 0.081 | **4.676 / 0.80** | 4.709 / 0.82 | 0.000 |
| GLM, NVIDIA, v1 (2026-11) | 0.973 | 0 | 0.000 | 0.068 | **4.669 / 0.80** | 4.635 / 0.76 | 0.027 |
| GLM, OrcaRouter `low`, v1 | 0.980 | 0 | 0.000 | 0.020 | **4.669 / 0.80** | 4.635 / 0.76 | 0.047 |
| GLM, OrcaRouter `low`, v2 | 0.939 | 0 | 0.000 | 0.047 | **4.520 / 0.81** | 4.324 / 0.63 | 0.142 |
| Nemotron, v1 | 0.885 | 0 | 0.054 | 0.169 | **4.351 / 0.72** | 4.223 / 0.61 | 0.223 |
| Nemotron, v1 repeat | 0.878 | 3 | 0.083 | 0.243 | **4.291 / 0.68** | 4.122 / 0.52 | 0.241 |
| Nemotron, v2a | 0.872 | 0 | 0.115 | 0.189 | **4.257 / 0.68** | 4.155 / 0.58 | 0.236 |
| Nemotron, v2 | 0.811 | 8 | 0.057 | 0.189 | **4.196 / 0.66** | 4.169 / 0.64 | 0.071 |

"Short >45" is measured on the raw candidate; the app columns score the served title. Evidence
unverified: GLM OrcaRouter 0.000 for both prompts; Nemotron 0.034 (v1), 0.014 (repeat), 0.041
(v2a), 0.021 (v2).

**Noise floor.** The Nemotron v1 repeat (same prompt, same chapters) moved the app score by 0.06,
the page score by 0.10, and full marks by 0.04–0.10. Only 41 of 148 standard titles were identical
between the two runs. On the page surface every Nemotron v1→v2 difference is inside that band; on
the app surface both v2 drafts score *below* both v1 runs (4.20–4.26 against 4.29–4.35). GLM was
run once per prompt, so its noise is unmeasured.

**Nemotron v2: no gain.** v2 fixed the page overshoot (standard >75: 0.22 → 0.07), but one meeting
came back with 8 corrupted chapter ids (invalid), which fall back in production.

**GLM v2: mixed, so not adopted.** On the short title, v2 earns more full marks (0.80 → 0.81), but
it adds wrong items (item match 0.980 → 0.939), so the mean falls. In meeting `6a7d36c378b3a842`,
two chapters shifted by one agenda item, which is consistent with the new "previous and next
chapters" line. v2 also made GLM's standard titles longer (median 45 → 57 characters; 14% over
75). The production locator catches the shifted items, so served wrong items stay 0, but each one
costs a provider-title fallback.

Composed chains with production's run-time checks (`rubric-chain`):

| Chain | Prompt | Served wrong item | Provider fallbacks | **App score / full** | Over five words | Page score / full |
|---|---|---|---|---|---|---|
| Particle → Nemotron → GLM (frozen, §12) | v1 | 0 | 2 | **4.777 / 0.82** | 0.081 | 4.797 / 0.83 |
| Nemotron → GLM (OrcaRouter) | v1 | 1 | 2 | **4.689 / 0.76** | 0.142 | 4.547 / 0.66 |
| Nemotron (repeat) → GLM (OrcaRouter) | v1 | 1 | 2 | **4.669 / 0.74** | 0.203 | 4.500 / 0.59 |
| Nemotron → GLM (OrcaRouter) | v2 | 1 | 8 | **4.622 / 0.77** | 0.135 | 4.574 / 0.72 |
| **GLM (OrcaRouter) → Nemotron** | **v1** | **0** | **2** | **4.770 / 0.82** | **0.014** | **4.730 / 0.78** |
| GLM (OrcaRouter) → Nemotron (repeat) | v1 | 0 | 2 | 4.770 / 0.82 | 0.014 | 4.730 / 0.78 |
| GLM (OrcaRouter) → Nemotron | v2 | 0 | 8 | 4.689 / 0.82 | 0.081 | 4.493 / 0.64 |

With GLM first, GLM serves 138 chapters and Nemotron 2; 6 abstain, and 2 fall back to the provider
title (an "Open Microphone Speakers" chapter and an "Executive Session" chapter where the locator
disagrees). Swapping Nemotron runs changes nothing, so this chain is insensitive to Nemotron's
noise. Its short titles all fit in 45 characters, and almost all are within five words. On the
primary surface it is within 0.01 of the old frozen chain, without Particle.

### 14.5 Fix: typographic dashes in the evidence check

Austin Zero Waste agendas number items with U+2010 (hyphen), while models quote ASCII `-`. For that
reason alone, Nemotron and GLM both failed `evidence_unverified` on the same 8 chapters, and the
chain sent those chapters to the provider title. `candidate_flags` now maps U+2010–U+2014 and
U+2212 to `-` in both the cited lines and the quote before `_evidence_span`. The fix is lane-local:
the shared `chapter_titles` check is untouched. `PIPELINE_VERSION` "2" records the change; that
version has never run in production. Test: `test_evidence_check_treats_typographic_dashes_as_hyphens`.

### 14.6 Routes

- **Particle 1 is no longer free** (2026-12-01). OpenRouter returns "This model is unavailable for
  free", and Kilo returns 404 "model does not exist". The frozen chain's first model is gone, and
  the lane config still names it.
- **Kilo Nemotron `reasoning_effort: none`: verified.** One meeting of 10 chapters answered in
  12.5 s with 1,111 completion tokens, clean 0.8. This closes the §12.2 caveat.
- **GLM on non-NVIDIA routes.** OrcaRouter already declares `reasoning_controls.low` (verified
  2026-11-15, review/58 §12.5), contrary to the §12 "2026-11-30 correction". At `low` it answered
  one meeting in 5.3 s (794 tokens, clean 0.9) and the full dev split with 0 route failures. The
  BeatAPI legs are stood down (rpd 0). The only remaining caveat is a BeatAPI leg coming back
  without `low`. Probe file: `results/route-probes-2026-12-01.json`.

### 14.7 Remaining failure modes

- **Sampling noise**: about 0.06–0.10 rubric points between identical Nemotron runs. A repeat or a
  larger set is needed to resolve prompt differences smaller than that.
- **Nemotron chapter-id corruption**: 3 and 8 invalid chapters in two runs, caught at run time.
- **Length overshoot**: Nemotron short titles were over 45 characters on 5–12% of chapters, and
  standard titles over 75 on 22–24% (v1). GLM v2 standard titles were over 75 on 14%.
- **Position-only shifts**: a bare-position provider title ("Item 3A") invites a one-item shift.
  The locator catches it, at the cost of a provider fallback.
- **Locator disagreements** on "Open Microphone Speakers" and "Executive Session" chapters keep the
  provider title even where the model's item was arguably fine.
- **Unexplained acronyms** remain the top readability issue for every model (4–11%).
- **The short title is unranked.** No person has judged the short titles, and on that surface the
  rubric cannot separate two good ones (§14.2), even though it is the surface that matters most.

### 14.8 Recommendation

1. **Do not adopt `titles-v2` as written.** For Nemotron it is no better than v1 and on the short title slightly worse. For GLM it
   is mixed: more full marks on the short title, but wrong items and longer page titles. Keep
   `titles-v1` as `PROMPT_VERSION`. If v2 is revisited, drop the "previous and next chapters"
   line, make the five-word count advice rather than a rule (§14.1), and re-run GLM twice, so that
   its noise is measured.
2. **Re-freeze the chain without Particle: GLM 5.3 flash at `low` first, then Nemotron 3.5 Super VL
   with thinking off.** On dev it is within 0.01 of the old frozen chain on the primary surface
   (app 4.770 vs 4.777) and within 0.07 on the page (4.730 vs 4.797). It serves no wrong item, keeps every short
   title within 45 characters, and is fast. This is a config follow-up (lane model order and route
   settings), not part of this PR.
3. **Do not spend the sealed test run yet.** Spend it once, after the chain is re-frozen, on the
   chain that will ship (`chain --split test`), not on a prompt comparison that the dev split
   could not resolve.
4. **Run a short-title ranking round (r3)** before enabling chapter titles in apps. The ranking
   page now supports `judge: "short"`. The short title is the surface that matters most and the
   one the rubric has validated least.

### 14.9 Chain re-frozen without Particle (2026-12-01)

Maintainer go-ahead for §14.8 items 2–4. `FROZEN_CHAIN` (harness), the `chapter-titles` lane's
`models` (`config/site_config.yml`, recompiled into `ingress_reservations.json`) and
`DESIGN_FROZEN` now name **GLM 5.3 flash (`low`) → Nemotron 3.5 Super VL (thinking off)**. Every
flag stays default off; nothing is deployed or enabled. `chain` now moves a chapter on with
production's run-time checks, the locator cross-check included (`lane_failures`), so a real run
behaves as the lane will, and `--tag` keeps the first chain's `chain-d-test.json` intact.

**The prompt for the frozen chain is not settled** (§14.10), so the sealed test run has not been
spent. Planned budget for it: 13 GLM meeting calls plus at most 13 Nemotron calls for meetings
with failed chapters (≤26 plus transport retries).

### 14.10 r3: short-title ranking round (2026-12-01)

30 fresh dev chapters (no r1/r2 chapter), ranked by the maintainer on a phone on the short title
alone, as an app shows it. Candidates: GLM v1 (the frozen chain's first model), GLM `titles-v2`,
Nemotron v1 (the fallback) and the provider title, merged where short titles were identical, so
1–4 per chapter. `export-round --judge short`; answers in `rounds/r3/`.

| Cell | Shown | Mean normalised rank (0 best) | First place | Median short title |
|---|---|---|---|---|
| GLM, `titles-v2` | 29 | **0.178** | **17** | 29 chars |
| Nemotron, v1 | 28 | 0.262 | 13 | 31.5 chars |
| GLM, v1 | 30 | 0.383 | 9 | 23 chars |
| Provider title | 30 | 0.933 | 2 | 100 chars |

Head to head: GLM v2 beat GLM v1 **19–7** and Nemotron v1 14–9; Nemotron v1 beat GLM v1 14–6;
every model beat the provider title (26–0 to 28–0). No chapter was marked "none acceptable" and no
candidate was flagged. The first-ranked short title had a median of 31.5 characters; only one was
over 45.

**What it changes.**

1. **The rubric is wrong between models on the short title.** On r3 it agreed with the maintainer
   on 4 model-vs-model pairs and disagreed on 10 (72 / 11 / 51 over all pairs, driven by the
   provider title). It rewards GLM v1's terse titles (median 23 characters, two distinctive words
   suffice for "detailed"); the maintainer prefers fuller ones of about 30 characters. §14.2's
   caution stands, more strongly: the rubric is a floor against provider titles and invented or
   wrong items, not a judge of which model title is better.
2. **`titles-v2`'s short-title instructions work.** They are the likely reason GLM v2 wins
   ("name what sets this item apart", category words dropped, no acronyms). §14.4's "not adopted"
   rested on the rubric and on GLM v2's wrong items, and the rubric part no longer holds. The
   wrong items most likely come from one matching line ("use the previous and next chapters"),
   which can be dropped without touching the title instructions.
3. **GLM v1 should not ship as the first model's prompt** when its short titles rank last of the
   three. Shipping v1 would put the least preferred short titles in front of every chapter.

**Recommendation (replaces §14.8 item 1).** Make `titles-v2c`: `titles-v2` without the
"previous and next chapters" matching line, with "at most 40 characters" kept and the five-word
count turned into advice (§14.1). Run GLM once on the dev split (about 24 meeting calls) and check
that wrong items return to v1's level (item match ≥0.97) and that the short-title gains hold. If
they do, freeze the chain with `titles-v2c` (`PROMPT_VERSION`), then spend the sealed test run
once on it. If they do not, freeze with `titles-v2` as is: the locator catches its shifts, at the
cost of provider fallbacks (8 against 2 on dev). Under §13.5 a provider fallback blocks the whole
episode from the MP3 step, so fallbacks now cost more than a weaker title, which is why `titles-v2c`
is tried first.

### 14.11 `titles-v2c` on dev (2026-12-02)

Maintainer go-ahead for §14.10's next step. `titles-v2c` is `titles-v2` with three edits, written
as a draft in the harness (`DRAFT_PROMPTS`), not in production:

- the line "For a bare position, use the previous and next chapters to place it in the agenda" is
  removed;
- "2 to 5 words, at most 40 characters" becomes "at most 40 characters; five words or fewer reads
  best";
- "Count the words of each title" becomes "Check the length of each title".

GLM 5.3 flash, OrcaRouter `low`, dev split (148 chapters, 22 meetings): 22 meeting calls plus 4
retries after free-tier rate limits.

| GLM run | Item match | Wrong items | App score (single) | Median short title | Over five words |
|---|---|---|---|---|---|
| v1 | 0.980 | 3 | 4.669 | 23 chars | 2 |
| v2 | 0.939 | 9 | 4.520 | 27 chars | 7 |
| **v2c** | **0.953** | **7** | **4.622** | **26 chars** | **10** |

GLM first, then Nemotron, with production's run-time checks (`rubric-chain`). All three chains were
re-scored on 2026-12-02 with the same code; the v2 chain's app score is 0.014 above §14.4's figure
(scorer changes since then), and the order is unchanged:

| Chain | Served wrong item | Provider fallbacks | Nemotron serves | **App score / full** | Page score |
|---|---|---|---|---|---|
| GLM v1 → Nemotron | 0 | 2 | 2 | **4.770 / 0.82** | 4.730 |
| GLM v2 → Nemotron | 0 | 8 | 2 | **4.703 / 0.83** | 4.500 |
| **GLM v2c → Nemotron** | **0** | **3** | **5** | **4.777 / 0.82** | **4.608** |

**The neighbour line caused v2's shifts.** All six of v2's wrong items in meeting
`6a7d36c378b3a842` (a run of chapters each placed one item late) are gone in v2c. Two wrong items
are shared by all three prompts (a "Citizen Communication" chapter and a closed-session chapter
whose gold is the next line).

**v2c misses the ≥0.97 bar set in §14.10**, but its four new wrong items are not one-item shifts.
They are quote or span slips that production's run-time checks reject:

- an evidence quote reading "County Treasury" where the agenda says "Treasurer", so the quote does
  not verify;
- an item span that runs into its sibling item;
- an evidence quote of just "c.";
- one "Items 74 - 76 & Items 32 & 33" chapter answered with items 32–33 alone, where the gold
  anchor is item 74.

None is served: the chain moves each chapter on to Nemotron, which is why Nemotron serves 5
chapters instead of 2. Provider fallbacks, the cost that matters under §13.5's encode gate, are 3
against v1's 2 and v2's 8. GLM was run once per prompt, so differences of a few chapters are within
its unmeasured noise.

**Recommendation.** Freeze the chain with `titles-v2c` for GLM: it keeps v2's short titles,
which the maintainer preferred in r3, at about v1's fallback cost, and it scores highest of the
three chains on the app surface.

**One open point: Nemotron's prompt.** Production sends one prompt (`PROMPT_VERSION`) to every model
in the lane, and Nemotron has never been run on v2c. Under v2 it returned one meeting with 8
corrupted chapter ids (§14.4). Nemotron serves only 2–5 of 148 chapters here, but those are the
chapters GLM failed, so they are the ones it must get right. There are two ways forward:

- **(a) Measure Nemotron on v2c** (about 22 free dev calls), and freeze v2c for the whole lane if
  it is no worse than v1. This needs no code change beyond adopting the prompt.
- **(b) A prompt version per chain stage**, with GLM on v2c and Nemotron on v1. This is a
  production change: the reset key and the `prompt_version` field need to carry one version per
  stage.

Either way, adoption means adding `titles-v2c` to production's `SYSTEM_PROMPTS`, setting
`PROMPT_VERSION` (or the per-stage versions), and giving `FROZEN_CHAIN` the same prompts. Flags
stay off. Then spend the sealed test run once (≤26 calls).

### 14.12 Nemotron on `titles-v2c` (2026-12-02)

This answers §14.11's open point. Nemotron 3.5 Super VL, NVIDIA route, thinking off, dev split:
22 meeting calls, none failed.

| Nemotron run | Item match | Evidence unverified | Invalid | App score (single) | Alone: provider fallbacks |
|---|---|---|---|---|---|
| v1 | 0.885 | 0.034 | 0 | 4.351 | 17 |
| v2c | 0.822 | 0.110 | 2 | 4.223 | 30 |

**On its own, Nemotron is worse on v2c.** It copies evidence less faithfully, and the run-time
checks reject more of its answers. "Alone" is the chain with Nemotron only, which is what serves
if GLM's route is down.

**In the frozen chain, Nemotron's prompt makes no difference.** With GLM v2c first, Nemotron sees
the same 8 chapters under either prompt. It serves the same 5 (with near-identical short titles,
e.g. "County payment of claims" against "Payment of claims"), and the same 3 fall back to the
provider title. The chain scores are identical to three decimals: app 4.777, page 4.608, 0 served
wrong items, 3 provider fallbacks.

**Recommendation.** Adopt `titles-v2c` for the whole lane with the single `PROMPT_VERSION` (no
per-stage prompts). The normal path is unchanged by Nemotron's prompt, and one version keeps the
reset key and `prompt_version` field as they are. The cost appears only during a GLM outage, when
Nemotron alone would fall back on 30 of 148 chapters instead of 17. Under §13.5 those episodes wait
on their M4A until a retry, and none is served a wrong title. If that outage cost is not acceptable,
per-stage prompts (§14.11 b) remove it.

To adopt:

1. Move `titles-v2c` into production's `SYSTEM_PROMPTS` and set `PROMPT_VERSION = "titles-v2c"`.
2. The harness `FROZEN_CHAIN` then uses it by default.
3. Note it in `DESIGN_FROZEN`.
4. Spend the sealed test run once (≤26 calls).

### 14.13 Requirement: no fallback over 45 characters; item-window LLM tier (2026-12-02)

**Maintainer requirement.** No chapter may fall back to a title longer than 45 characters. The
lane needs an LLM fallback that always produces a title, even if that means cutting the agenda
down to the text between the previous and next agenda items to make the task simpler. This
tightens §13.5: a provider fallback is no longer an accepted end state that only blocks the
episode. Every chapter must end with an LLM short title of at most 45 characters.

**Why the meeting-level chain cannot meet it.** With GLM v2c then Nemotron (§14.12), 8 of 148 dev
chapters end on the provider title, in two groups:

- **3 chapters whose agenda item exists, but every answer was rejected by the item checks:**
  "Open Microphone Speakers" (both models wrote exactly that title), "Executive Session" and
  "Items 74 - 76 & Items 32 & 33". The models fail at finding and quoting lines, not at titling.
- **5 abstentions, where the item is not in the agenda text:** three "Addendum Item N" chapters
  (the addendum is missing from the agenda artifact), a deferral list and a consent agenda the
  agenda never lists. An abstention serves the provider title too.

**Design: a third tier, the item window** (`citypods/chapter_title_window.py`, not wired into the
lane):

1. **Deterministic window.** The locator (`locate_expected`) picks each chapter's anchor from its
   provider title. An ambiguous anchor is resolved by the neighbouring chapters: the one
   candidate between the previous chapter's anchor and the next one's. The window is the item's
   own text: the anchor line and its continuation lines, ending at the first blank line or next
   outline marker, never reaching the next chapter's anchor, at most 12 lines and 1,500
   characters. A heading anchor ("Executive Session") takes the marked sub-items directly under
   it and stops at the next unmarked heading. With no anchor, the chapter has no window.
2. **Title only.** One call per meeting carries, for each chapter, the provider title, the
   previous and next chapter titles, and the window text, or "missing" when there is none. It
   never carries the whole agenda. The model returns `short_title` and `standard_title` only:
   no match kind, no line numbers, no evidence quote. The item is whatever the window says, so a
   window answer cannot name a wrong item. The prompt (`window-v1`) carries v2c's title guidance.
   With no window, it titles from the provider title alone and adds no subject.
3. **Checks** (`window_failures`):
   - the short title is at most 45 characters (hard);
   - no title is cut off;
   - no outcome that the text does not state;
   - grounding. With a window, numbers and names (capitalised words after the first) must appear
     in the window, its section heading or the provider title; descriptive words are the model's
     own. With no window, every distinctive word must come from the provider title.

   A standard title that is empty or over 75 characters is served as the short title.
4. **Chain.** GLM v2c → Nemotron v2c (meeting level) → GLM window → Nemotron window. A
   meeting-level abstention goes straight to the window tier: a second meeting-level model would
   only be asked to find what is not there, and on dev it then matched a same-numbered main item
   for an addendum chapter.

**Results** (dev, 148 chapters; 22 + 22 meeting calls, plus 6 re-run after a window-rule fix):

| Chain | Served wrong item | Provider titles | **App score / full** | Short ≤45 | Page score |
|---|---|---|---|---|---|
| GLM v2c → Nemotron v2c (§14.12) | 0 | 3 + 5 abstained | **4.777 / 0.82** | yes | 4.608 |
| **GLM v2c → Nemotron v2c → GLM window → Nemotron window** | **0** | **0** | **4.784 / 0.83** | **148 / 148** | **4.615** |
| GLM window → Nemotron window | 0 | 0 | 4.770 / 0.82 | 148 / 148 | 4.662 |
| GLM window alone | 0 | 1 | 4.750 / 0.81 | 147 / 147 | 4.642 |
| Nemotron window alone | 0 | 14 | 4.615 / 0.74 | 134 / 134 | 4.615 |

The window put the gold anchor inside the chosen window for 139 of 141 located chapters. The other
2 found no anchor and were titled from the provider title, which is less detail but never another
item. No window lands on a wrong item. GLM's window answers passed the checks for 147 of 148
chapters. Nemotron's failed mostly on short titles over 45 characters (10). The window prompt is a
third of the meeting-level prompt's size (36.5k against 104.9k input tokens for the dev split).

In the four-tier chain the window tier titled the 8 chapters:

- "Executive Session" became "Executive Session: interim City Manager";
- "Items 74 - 76 & Items 32 & 33" became "Zenia Drive easement acquisition" (item 74 only: the
  window holds one item);
- "Open Microphone Speakers", the three addendum chapters, "Items for Deferral" and "Approval of
  the Consent Agenda" kept plain names from their provider titles.

**What still fails, and how the lane handles it.** Only route failures are left: every model in
all four tiers unreachable, or every answer rejected. The episode then stays pending under
§13.5's gate and retries; it is never served a provider title. One cheap hardening is a single
repair call when the only failure is a short title over 45 characters, telling the model the
length. This is not built.

**Not yet decided.**

1. **Adopt the four-tier chain.** This needs the window tier wired into `finalize_titles` and the
   job builder, the window prompt version added to the reset key, and abstentions routed to the
   window tier.
2. **Make the window tier primary?** On dev the window chain alone matches the meeting-level
   chain on the rubric (4.770 against 4.777) with no wrong items possible, at a third of the
   tokens. The rubric cannot judge between model titles (§14.10), so this needs a short-title
   ranking round (window titles against v2c titles) before it is considered.
3. **Missing addenda.** Four of the five absent chapters are a data gap, an addendum missing from
   the agenda artifact, not a model one. Fetching addenda would give those chapters real
   subjects.

### 14.14 r4: window titles against `titles-v2c` (2026-12-02)

A short-title round (`rounds/r4`, 27 dev chapters not used in r1–r3; every fresh dev chapter that
was left) ranked GLM v2c (meeting level, d), GLM window-v1 and Nemotron window-v1 against the
provider title. No model calls: all three come from the §14.11 and §14.13 dev runs. Titles that
two sources wrote identically were one candidate.

| Source | Shown | Mean rank (0 best, 1 worst) | First | Flags |
|---|---|---|---|---|
| **GLM window** | 27 | **0.185** | **16** | 1 awkward |
| GLM v2c | 24 | 0.271 | 10 | 1 generic |
| Nemotron window | 26 | 0.346 | 10 | 1 misleading |
| Provider title | 27 | 1.000 | 0 | — |

Every LLM title beat the provider title (77–0), and no chapter was marked "none acceptable".

**Many orders were between near-identical titles.** The maintainer pointed out that several
chapters had almost identical candidates at ranks 1–2 or 1–3, while others differed more. So the
head-to-head counts are now split by how far apart the two titles are (`title_difference` in the
harness; `score-round` reports `head_to_head_by_difference`):

- **cosmetic:** the same words after case, punctuation and `&`/"and" ("Executive Session" vs
  "Executive session");
- **minor:** word sets overlap at least 60% ("Gas Lease Financial Report" vs "… briefing");
- **substantive:** anything else ("Agenda changes" vs "Changes to Council agenda").

Across the 27 chapters the three LLM sources wrote the same title in 3 chapters and differed only
cosmetically in 3 more; 9 had at most minor differences and 12 had a substantive one.

| Pair | All | Cosmetic | Minor | Substantive |
|---|---|---|---|---|
| GLM window vs GLM v2c | 11–7 | 2–1 | 6–3 | **3–3** |
| GLM window vs Nemotron window | 13–5 | 0–2 | 8–1 | 5–2 |
| GLM v2c vs Nemotron window | 12–8 | 1–1 | 7–1 | 4–6 |

**Reading.** GLM window's lead over GLM v2c comes from small wording choices, mostly keeping a
place or qualifier the v2c title dropped ("Outdoor burning in Travis County" over "Outdoor
burning"). Where the two said different things, they split 3–3:

- window ahead: "Outdoor burning in Travis County", "Changes to Council agenda", "FY 2013
  Community Based Program";
- v2c ahead: "Appointing a new City Manager", "Lien holder consents" (the window's "Urban
  Empowerment Zone I lien consents" was flagged awkward), "Farewell presentation to Kathleen
  Hicks".

So the window tier is **at least as good as** the meeting-level stage on the title a podcast app
shows, not clearly better. The substantive sample is 6 chapters. Nemotron's window titles are the
weakest of the three, again mainly on minor wording; it stays useful as the second window model
for coverage (§14.13).

Re-splitting r3 the same way leaves its conclusion intact: GLM `titles-v2` beat v1 8–2 on
substantive differences (19–7 overall).

**What this means for the chain.** The quality case for the window tier is parity; its other
advantages are structural:

- it cannot title the wrong item;
- it needs no locator cross-check;
- it uses a third of the input tokens;
- it never falls back to a provider title over 45 characters.

On dev the window-only chain (GLM window → Nemotron window) scored 4.770 against the four-tier
chain's 4.784, with 0 wrong items and 0 provider titles either way (§14.13).

**Not yet decided.** Which order to wire into the lane:

1. **Window first:** GLM window → Nemotron window, with no meeting-level stage. This is simpler and
   cheaper.
2. **Four tiers:** the meeting-level stages first, then the window tier as backup (§14.13). This
   keeps v2c's titles where they lead.

The sealed test run is still unspent and would follow the choice.

### 14.15 Window-first lane (2026-12-02)

**Decided (maintainer, 2026-12-02): the lane is window-first.** Every chapter goes to GLM window,
and the chapters it fails go to Nemotron window. There is no meeting-level stage.

**Why.** It needs fewer calls once a meeting's chapters share one call. Each stage makes one call
per meeting (up to `CHAPTERS_PER_JOB` = 10 chapters), and a later stage is called only for that
meeting's failed chapters. On dev (22 meetings, 148 chapters):

| Chain | Calls by stage | Total | Per meeting |
|---|---|---|---|
| **GLM window → Nemotron window** | 22 + 1 | **23** | 1.05 |
| GLM v2c → Nemotron v2c → GLM window → Nemotron window | 22 + 6 + 3 + 0 | 31 | 1.41 |

The first stage also costs about a third of the tokens: about 43k for GLM window against 118k
for GLM v2c on dev, prompt and completion together. Quality is a tie on the title an app shows
(r4, §14.14), and the window tier cannot title a wrong item.

**What changed in the lane.**

- `build_title_job` sends the window prompt (`chapter_title_window.build_messages`, contract
  `chapter-title-window`). It sends each chapter's item window and its neighbours' provider titles,
  never the whole agenda.
- `finalize_titles` checks each answer with `window_failures` against the window, its section
  heading and the provider title. There is no locator cross-check and no abstention.
  - A located chapter is stored with `match: item` and the window's lines.
  - A chapter the agenda lacks is stored with `match: absent`, titled from its provider title.
- The state identity and every recipe carry `LANE_PROMPT_VERSION = "window-v1"`.
  `PIPELINE_VERSION` is now 3. Neither version ran in production, and the flags stay off.
- `PROMPT_VERSION` (`titles-v1`) and the meeting-level prompts, checks and `runtime_failures` stay
  in `provider_chapter_titles.py` for the eval harness. The lane no longer uses them.
- The lane's `models` are unchanged: GLM 5.3 flash (`low`), then Nemotron 3.5 Super VL.

`CHAPTERS_PER_JOB` stays at 10 because the window runs never sent more (§14.13). Raising it would
cut calls further for long meetings, but that is not measured.

**Still open.**

- The sealed test run, now of the window-first chain.
- Which other free models to measure on the window prompt (below).

### 14.16 Four more models on the window prompt (2026-12-02)

With the window prompt stable, four more free models ran it on dev (22 calls each, 88 in all, no
retries). Each ran alone with the same settings as GLM and Nemotron, `--workers 1`.

| Model (route) | Calls failed | Median s/call | App mean | Full marks | Fits | Over 5 words | Provider served |
|---|---|---|---|---|---|---|---|
| GLM 5.3 flash `low` (orcarouter), §14.13 | 0/22 | 3 | **4.750** | **0.811** | 1.000 | 0.101 | 0.007 |
| MiniMax M3.1 flash (NVIDIA) | 0/22 | 50 | 4.655 | 0.757 | 0.932 | 0.236 | 0.074 |
| Nemotron 3.5 Super VL (OpenRouter free), §14.13 | 0/22 | 4 | 4.615 | 0.743 | 0.919 | 0.196 | 0.095 |
| gpt-oss-120b `low` (Groq) | 0/22 | 16 | 4.493 | 0.642 | 0.932 | 0.122 | 0.108 |
| Kimi K3.1 Pro (NVIDIA) | 7/22 | 205 | 4.297 | 0.635 | 0.770 | 0.257 | 0.277 |
| Step 5 preview `low` (NVIDIA) | 14/22 | 147 | 3.791 | 0.365 | 0.588 | 0.466 | 0.642 |

"Provider served" is the share of chapters left with their provider title because the call failed
or the answer failed `window_failures`. No model served a wrong item.

- **Kimi and Step:** dropped. Whole calls fail with `unparseable` (32% and 64%). Both routes allow
  1 request per minute and take minutes per call.
- **gpt-oss-120b:** dropped. It is fast and never failed a call, but it scores below Nemotron. It
  leaves more acronyms unexplained (23 against 13–14), and 12% of its standard titles run long.
- **MiniMax M3.1 flash:** the best second model, just ahead of Nemotron on its own (4.655 against
  4.615). It never failed a call and was always valid.

**Does the second tier matter?** On dev, GLM window fails 1 of 148 chapters. Nemotron and MiniMax
both title that one, so GLM → Nemotron and GLM → MiniMax score the same (app 4.770, full marks
0.818). The second tier matters only when GLM's route is down for a whole meeting:

| Chain, GLM down | Sources | App mean | Full marks | Page mean |
|---|---|---|---|---|
| Nemotron alone | 134 + 14 provider | 4.615 | 0.743 | 4.615 |
| MiniMax alone | 137 + 11 provider | 4.655 | 0.757 | 4.601 |
| Nemotron → MiniMax | 134 + 10 + 4 provider | 4.743 | 0.804 | 4.730 |
| MiniMax → Nemotron | 137 + 7 + 4 provider | 4.743 | 0.804 | 4.662 |

**Recommendation (not adopted):** keep GLM → Nemotron, and keep MiniMax as the measured standby.
The two are close on their own. Nemotron took about 4 s per call on dev against MiniMax's 50 s,
and MiniMax's NVIDIA route allows 1 request per minute. A third tier (GLM → Nemotron → MiniMax) costs a call only when the first
two both fail a chapter. It would have made no calls on dev, so it is cheap if outages prove common.
The lane's `models` are unchanged.

Run files: `results/w-{minimaxai-minimax-m3-1-flash,openai-gpt-oss-120b,moonshotai-kimi-k3-1-pro,stepfun-ai-step-5-preview}-window-v1.json`.

### 14.17 Sealed test run of the window-first chain (2026-12-02)

**Approved by the maintainer, 2026-12-02.** GLM window and Nemotron window each ran once on the
sealed test split (75 chapters, 13 calls each, 26 free calls). No setting changed between dev and
test, and nothing was re-run.

| Chain (test) | Sources | Wrong item | App mean | Full marks | Page mean | Page full marks |
|---|---|---|---|---|---|---|
| **GLM window → Nemotron window** | 71 GLM + 4 provider | **0** | **4.653** | 0.720 | 4.520 | 0.587 |
| GLM window alone | 71 GLM + 4 provider | 0 | 4.653 | 0.720 | 4.520 | 0.587 |
| Nemotron window alone | 11 Nemotron + 64 provider | 0 | 3.253 | 0.173 | 3.333 | 0.173 |

Dev for comparison: GLM → Nemotron 4.770 app, full marks 0.818 (§14.16). Test scores a little
lower, and no title named the wrong item.

- **GLM:** all 13 calls answered and parsed. The window check rejected 4 of 75 chapters as
  `ungrounded`, so they kept their provider titles. The rejected titles look right but expand or
  rewrite words: "Road" for "Rd.", "Public Improvement Districts" for "PID", and a Director's
  Report title listing its topics. The check is strict, and in these cases it costs detail, not
  correctness.
- **Nemotron:** 9 of 13 calls came back `unparseable` (empty or invalid structured output after
  two attempts), at 20–80 s per call. On dev it never failed and took about 4 s per call, so this
  looks like trouble with the free route on the day rather than the prompt. Nemotron rescued none
  of GLM's 4 rejections.

**What this means.**

- The window-first chain holds on test: no wrong items, and GLM alone titles 95% of chapters.
- The backup is the weak part. Nemotron's free route failed most calls on test, and MiniMax
  (§14.16) is the measured standby. Both are offered for the decision below; neither is adopted.
- The grounding check's handling of common abbreviations (Rd./Road, St./Street, E./East, acronym
  expansions) could be loosened. It would be tuned on dev, since test is now spent.

Run files: `results/orcarouter-w-zai-glm-5-3-flash-window-v1-test.json`,
`results/w-openrouter-nvidia-nemotron-3-5-super-vl-free-window-v1-test.json`.

### 14.18 MiniMax third; how often the standard title survives (2026-12-02)

**Decided (maintainer, 2026-12-02): the lane's models are GLM 5.3 flash (`low`) → Nemotron 3.5
Super VL → MiniMax M3.1 flash.** MiniMax runs at its route default, as in §14.16, on its NVIDIA
route (1 request per minute). It is asked only for chapters both earlier models failed, so it
would have made no calls on dev. `chain_models()` and the compiled Worker map
(`ingress_reservations.json`) list all three. The reservation ratio is unchanged, and the flags
stay off.

**The standard title is kept, but often falls back to the short one.** The window prompt asks for
a standard title of at most 65 characters, and `served_titles` serves the short title in its place
when the standard is empty or over `STANDARD_FLAG` (75). Measured on accepted answers:

| Run | Accepted | Standard median chars | Over 65 | Over 75 (falls back) | Served standard = short |
|---|---|---|---|---|---|
| GLM window, dev | 147 | 49 | 41 | 26 (18%) | 58 |
| GLM window, test | 71 | 65 | 32 | 18 (25%) | 30 |
| MiniMax window, dev | 137 | 46 | 27 | 16 (12%) | 63 |

"Served standard = short" also counts chapters whose two titles are rightly the same, such as
"Call to Order". So the longer title reaches the page for a little over half of chapters, and
GLM overshoots 65 characters on about 28–45% of them.

**Decided (maintainer, 2026-12-02): `STANDARD_FLAG` stays 75.** The length distribution has no
natural break above it, only a thin tail out to 164 characters, mostly zoning and plat items with
an address, acreage and council district. Titles over 75 that would fall back:

| Cutoff | GLM dev (147) | GLM test (71) | Nemotron dev (134) | MiniMax dev (137) |
|---|---|---|---|---|
| 65 | 41 (28%) | 32 (45%) | 24 (18%) | 27 (20%) |
| **75** | **26 (18%)** | **18 (25%)** | **18 (13%)** | **16 (12%)** |
| 80 | 23 (16%) | 15 (21%) | 15 (11%) | 7 (5%) |
| 85 | 13 (9%) | 15 (21%) | 10 (7%) | 5 (4%) |
| 90 | 11 (7%) | 12 (17%) | 8 (6%) | 2 (1%) |
| 100 | 5 (3%) | 7 (10%) | 6 (4%) | 1 (1%) |

A title over 75 is served as the short title (at most 45 characters), so nothing is lost but
detail. Asking again, trimming at a word boundary, or tightening the prompt stays open, and would be
measured on dev, since test is spent.

### 14.19 No episode blocked: abbreviation-aware grounding and a title-cased fallback (2026-12-02)

**Problem.** Under §13.5 one chapter that every model failed held its whole episode on M4A. Most
of the remaining failures were `ungrounded` rejections of correct titles that wrote the agenda's
words differently: "Oak Street" for "Oak St.", "PID" for "Public Improvement District", "36" for
"thirty-six", "Fiscal Year 2027" for "FY2027".

**Grounding softened (`ungrounded_terms`).** A name or number in a title now also counts as
grounded when the source has it as a common abbreviation or expansion (street, road, avenue,
months and the like), as a spelled-out number or ordinal, as an acronym the source spells out
(PID, HHW), or as words the source abbreviates to an acronym (Fiscal Year for FY). Invented names
and numbers still fail ("Elm Street" against an Oak Street item, FY2026 against FY2027).

Re-scored on the saved replies (no new calls), GLM's `ungrounded` rejections went from 4 to 0 on
test and stay at 1 on dev, a standard title that adds the next item ("Future Agenda Items"),
outside the window; Nemotron titles that chapter. The chain serves an LLM title for every chapter: dev 147 GLM and 1
Nemotron, test 75 GLM, with no wrong item served. App-surface rubric: dev 4.777, test 4.747 (was
4.653); page surface: dev 4.669, test 4.587. The test rejections were looked at while writing the
change, so the test figures are no longer an unseen check of it.

**Decided (maintainer, 2026-12-02): an absolute fallback, and the renderer encodes with it.** When
every model fails a chapter, abstains, or returns a short title over 45 characters, the gate uses
`fallback_short_title(provider title)`: the provider's title in headline case, keeping acronyms,
codes such as "ZC-11-061" and mixed case such as "McCoy" (a title typed in capitals is read as
shouting, and only the common acronyms stay upper case), and cut to 44 characters plus "…" when
it is longer than 45. The episode then encodes as `finished`. This supersedes the provider-fallback
rule of §13.5 and the `fallback` gate state of §13.6; `untitled` remains only for a chapter with no
provider title at all.

**Review fixes in the same change (CodeRabbit, PR #2936).**
- The first word of a title is now held to the source when it opens a name, that is, when a place
  word or another capitalised word follows it directly ("Maple Street resurfacing"). A lone
  capitalised first word, or one before a colon or a month, still reads as sentence case.
- With no agenda text, every word of an answer except function words must come from the provider
  title, generic ones included ("Public hearing" for "Addendum Item 16" is rejected).
- A short numbered item no longer absorbs its next sibling as if it were a heading ("1. Oak Street
  rezoning" stops at "2."). No eval window changed.
- A second review of this change found three more, all fixed: a code in a title typed in capitals
  is kept whole ("ZC-11-061", not "Zc-11-061"); "thirty-six" grounds 36 but no longer 30 or 6; and
  a title may expand an acronym the source only abbreviates only to a standard local-government
  meaning (`_KNOWN_EXPANSIONS`: FY, PID, ISD, TIRZ and so on), since matching initials alone would
  accept an invented "Police Investigation Department" for PID. The chain results above are
  unchanged.
- The eval's `run --variant w` records `window-v1` by default and rejects a mismatched `--prompt`,
  and the single-run page rubric scores the standard title as served (`served_titles`).

### 14.20 Generation on, with a shadow Title Case grounding rule and its monitor (2026-12-02)

> **Outcome (2026-12-05, §14.27):** not adopted; the shadow rule and the monitor are removed.

**Generation on (§13.5 step (b)).** `provider_chapter_titles_enabled` is true, and the
`chapter-titles` workflow runs every two hours on odd UTC hours: the dispatch Worker fires it at
:41 (`config/producer_triggers.yml`) and a GitHub schedule at :45 is the fallback, skipped by the
schedule guard when the Worker's run already started. Titles are stored only; nothing serves them
until `reference_chapter_overlays_enabled` and `embedded_chapter_overlays_enabled` are on.

**The Title Case question (maintainer, 2026-12-02).** The grounding check holds capitalised words
to the agenda as names. Models that write in Title Case are rejected for descriptive words: on the
saved dev runs, about ten of the eleven non-GLM `ungrounded` rejections were words like "Policy",
"Rezoning", "Acquisitions" and "Amendment"; the one real catch was an invented FY2026. A word
majority rule would let invented numbers and names through, so it was not considered. The
candidate rule: **in a Title Case title, a lone capitalised word is read as descriptive; numbers,
acronyms and words in a street or place name ("Maple Street", "Crown Valley Boulevard") are still
checked.** Its cost is that an invented single-word name in a Title Case title would pass.

**Decided: measure it on real meetings before enabling it.** The rule runs in shadow only
(`ungrounded_terms(..., title_case_lenient=True)`, `grounding_shadow`). For each answer rejected
only as `ungrounded` against an agenda window, the lane records with the rejection
(`failures[cid][i].grounding`) the rejected titles and words, whether the rule would accept them,
what it would still reject, the provider title, and a 300-character excerpt of the agenda text.
Served titles never use it. On the saved dev runs it would accept the descriptive-word rejections
and still reject FY2026 and an invented "9 Zones"; it would also accept "Future Agenda Items" for a
staff-briefing chapter, a borderline case the examples are meant to surface.

**The monitor.** After each run, `scripts/chapter_title_grounding_monitor.py` reads the archive the
run updated (`citypods/chapter_title_grounding.py`) and a separate `grounding-issue` job, the only
one with `issues: write`, keeps one rolling issue, "Chapter-title grounding monitor (Title Case
rule)", never closed automatically. It shows the rejection count, how many the rule would accept,
what those chapters got instead (a later model's title or the fallback provider title), counts by
model and rejected word, up to ten accepted and five still-rejected examples, and a verdict:

- **Keep measuring** below 20 grounding rejections.
- **Recommend** when the rule would have kept an LLM title for at least 5 chapters now on the
  fallback provider title, and for at least 1% of LLM-titled chapters. Read the examples for
  invented names before enabling it.
- **Not recommended yet** otherwise: the rule would mostly save a call to the next model.

Model and agenda text is rendered only inside code spans, so it cannot format the issue or mention
anyone. Enabling the rule is a later change: pass `title_case_lenient=True` in `window_failures`.


### 14.21 Several meetings in one call (2026-12-03)

**Problem.** The lane sends one job per meeting (up to 10 chapters). Most meetings are short, so a
backlog of 1,500 meetings is 1,500 Worker jobs, queue slots and requests, each with its own
Durable Object work. The window prompt already makes every chapter block self-contained (provider
title, neighbours, its own item text), so a request can carry more than one meeting.

**Design.** `build_bundle_messages` (`citypods/chapter_title_window.py`) puts one section per
meeting in a single user message under the unchanged window system prompt, with a note that states
the meeting and chapter counts and asks for exactly that many answers, one per id. Chapter ids are
namespaced `uid|chapter_id`; `unbundle_answers` returns each meeting its own. Every answer is still
checked by `window_failures` against **its own chapter's window**, so a title that borrowed words
from another meeting fails as `ungrounded` like any other. `pack_bundles` packs whole meetings, in
order, up to 30 chapters and 40,000 prompt characters; a meeting never splits and a bundle of one is
the job it was.

In the stage (`provider_chapter_titles_bundle_meetings`, default off) only *new* jobs of one model
are packed, at most one group per meeting per bundle, within one city. Each member's pending entry
holds the bundle's recipe and `bundle: true`. A later run follows the queued handle by that recipe;
when the answer is stored, each meeting applies its own part with no rebuild (a meeting cannot
rebuild a job that names other meetings). A record the registry lost is dropped and its chapters
are asked again. A failed or unparseable bundle fails each member's chapters for that model, and
a chapter the model left out is `missing` and goes to the next model, as before.

**Evaluation** (GLM 5.3 flash, low reasoning, window-v1, the same route as the single-meeting
runs; one run each, so differences under about 0.05 are noise):

| Split | Mode | Calls | Chapters | Valid | Clean | App rubric |
|---|---|---|---|---|---|---|
| test | one call per meeting | 13 | 75 | 1.000 | 1.000 | 4.747 |
| test | bundled, up to 30, count note | 3 | 75 | 1.000 | 0.987 | 4.787 |
| dev | one call per meeting | 22 | 148 | 1.000 | 0.993 | 4.777 |
| dev | bundled, up to 30, **no** count note | 5 | 148 | 1.000 | 0.986 | 4.723 |

Calls fell 4.3x on test and 4.4x on dev. The test split (sealed until this round) did not get worse
(4.747 to 4.787; one more short title over 45 characters, which falls back to the provider title,
and no ungrounded or missing answers). The dev run without the count note is 0.054 lower on the
rubric, within the run-to-run range seen between prompt-identical reruns.

**The failure mode found.** In the first test run, before the note, a 20-chapter bundle came back
with 10 answers: the model stopped early. The note (counts, "exactly N entries") removed it on the
test split (75 of 75 answered). A re-run of dev with the note stalled on the free OrcaRouter route
(800-second timeouts) and was stopped, so **dev with the note is not measured**; the flag stays off
until a production day with the note is read (omissions show as `rejected:missing` in the stage's
quality counts, bundles as `bundled-jobs` and `bundled-meetings`).

**Not changed.** One run per model per bundle, so Nemotron and MiniMax see the same bundles when
asked about the chapters GLM failed. The 30-chapter bound was chosen from three measured sizes of
call (20, 26 and 29 chapters answered fully with the note on test); it is a constant.

### 14.22 The lane saves its work mid-run (2026-12-03)

**Problem.** Generation went on 2026-12-02 (§14.20), yet by 2026-12-03 no episode record held a
title state. The two-hourly `chapter-titles` runs ended cancelled, failed or timed out: the
`Title provider chapters` step was killed at its 225-minute limit (about 20 minutes past its own
204-minute budget) while one thread applied stored answers source by source. The lane was not in
`run.py`'s mid-run checkpoint set (`tag`, `diarize`, `speaker-identity`, `judge`), so a killed run
pushed nothing. The Worker side was fine: each job is a record under `state/llm_deferred/` keyed by
its recipe, the sweep completes it (its audit lists `chapter-title` tasks), and a later run asks
for the same recipe and gets the stored answer back, so no job was lost; the applied titles were.

**Change.** `chapter-titles` joins the checkpoint set (`provider_chapter_titles` is already its
owned block for the merged push). The stage now works through a source in chunks of 200 meetings,
newest first, and calls `ctx.progress` between them, which runs the same checkpoint. Once the stop
signal is up, remaining chunks wait for the next run (deferred, not failed); stored answers are
still applied for the chunks that run. Chunks mean bundling (§14.21) packs meetings within a chunk
rather than a whole source.

**Not changed, not measured.** Why applying a source takes hours: agenda artifacts are read from
storage one meeting at a time on a single thread, and the thread dumps also showed time in the
evidence-comparison regexes; timing the window locator alone on 25 real agendas gave at most
0.5 s per meeting, so it is not that. A profile of one real pass is still to do. The other chapter
lanes (`chapter-agenda`, `chapter-locator`) were not checked for the same gap.

### 14.23 Why applying a source takes hours, and the fix (2026-12-03)

**Measured** (60 real provider-chaptered meetings, laptop, serial): agenda read 0.41 s, job build
(`chapter_windows` plus prompt) 0.21 s, deferred-record lookup 0.08 s, applying a stored answer
0.24 s. About 0.7 s of preparation per meeting; CI thread samples agreed (about 64% waiting on
storage downloads, about 24% in the evidence-comparison regexes). Pass 1 prepared every meeting
and only then checked the dispatch cap, so with about 12,000 pending meetings and a cap of 701,
about 94% of the preparation ended in a refusal. Not fully explained: the 2026-12-02 manual run
planned 10,753 candidates in 37 minutes, so CI storage reads are probably much faster than the
laptop's.

**Change.** (1) Once the cap is spent (`chapter_titles_dispatch_exhausted`), a meeting with no
pending job is skipped before its agenda read, deferred as `producer-cap`. A meeting with a
pending job still takes the full path so its stored answer is applied; the stop signal does not
skip, so wrap-up still applies stored answers. (2) `_ChapterTitlesPrefetch` keeps a window of 24
meetings' agendas and pending-record lookups in flight on 8 threads; a failed prefetch is simply
repeated by the loop.

**Residual.** A completed job whose state was never saved (the roughly 450 from the killed runs)
is only found when its meeting is prepared, so the first run still prepares the newest meetings
before the cap is spent. Normalising once per agenda (the regex share) is not done.

### 14.24 Step (e) readiness: MP3 orphan GC, ID3/JSON/TOC sync audit, and `libmp3lame` checks (2026-12-03)

- **Orphan GC (`scripts/gc_audio.py`).** `is_managed_artifact` now includes chaptered `.mp3`
  keys (`...-ch<chapter_set>.mp3`) alongside `.m4a` while keeping `clips/` protected;
  `referenced_audio_keys` (`citypods/records.py`) already keeps live `audio.embedded.key` objects
  and their slide art.
- **ID3-vs-JSON-vs-TOC sync audit (`citypods/embedded_chapters.py`, `citypods/audit.py`,
  `scripts/audit_feeds.py`).** `audit_episode_sync` verifies the stored plan's structure (agenda
  chapter boundaries, `EMBED_TITLE_LIMIT`, `<parent> - s<n>` slide titles), the rendered
  `<podcast:chapters>` JSON (titled chapters only, no `toc: false`), the notes TOC (`>= 3`
  entries), and the hosted MP3's ID3v2 tag (`read_id3_tag` via byte-range read: `CTOC` flags/order,
  `CHAP` spans/titles, and `APIC` SHA-256 digest per `CHAP`). `check_embedded_chapters_sync` files
  `embedded-chapter-sync` findings in `audit_city`/`audit_all`. Fixture tests cover distinct
  `APIC` images per `CHAP` (§13.1 item 7) and drift detection.
- **`libmp3lame` runtime checks.** `.github/workflows/audio.yml` (container and host fallback),
  `.github/workflows/audio-runner-image.yml`, and `.github/workflows/ci.yml` now check
  `ffmpeg -hide_banner -encoders | grep -q libmp3lame`. (The production audio runner image itself
  still runs this check on its next build/run.)

### 14.25 Metering `max_dispatches_per_run` on Worker requests after bundling (2026-12-03)

Pass 1 previously called `reserve_chapter_titles_dispatch()` once per pre-bundle meeting group
before `_bundle_chapter_title_units` packed multiple meetings into one Worker request, charging a
4-meeting bundle 4 slots of `max_dispatches_per_run = 701` instead of 1. `ProviderChapterTitlesStage`
now gates pre-bundle preparation on `chapter_titles_dispatch_capped()`, packs `units`, reserves and
settles **one** dispatch slot per new Worker request (`unit`), and defers committing bundled
`state["pending"]` replacements and `bundled-*` metrics until the unit clears the cap.

### 14.26 Un-pausing BeatAPI GLM routes with `reasoning_controls.low` (2026-12-03)

Probed `beatapi_glm_5_3_flash_free` and `beatapi_secondary_glm_5_3_flash_free` directly against
`https://api.beatapi.io/v1/chat/completions` on `chapter-title-window` dev prompts: default
reasoning took 75.31 s (`3,634` reasoning tokens, 10/10 valid) on a single 10-chapter meeting and
timed out with HTTP `524` at 125.34 s on a 6-meeting / 30-chapter bundle, whereas
`reasoning_effort: "low"` completed in 16.77 s (`0` reasoning tokens, 10/10 valid) and 26.31 s (`8`
reasoning tokens, 30/30 valid, `0` failures). Both routes had no `reasoning_controls` declared,
so `rpd: 0` was removed and `reasoning_controls: {low: {reasoning_effort: low}}` was added
(`config/provider_limits.yml`) to match OrcaRouter/NVIDIA and the `chapter-titles` /
`judge:adjudicator` lane settings.

### 14.27 Title Case rule not adopted; rejected answers kept for every reason (2026-12-05)

**Decision (maintainer, 2026-12-05): the §14.20 Title Case rule is not adopted.** The monitor
(GH#2966) last read 2,985 grounding-only rejections; the rule would have accepted 1,241, but a
later model titled 754 of those chapters anyway, and it would have rescued 198 chapters from the
fallback, 0.16% of 122,237 LLM-titled chapters against the 1% bar. `title_case_lenient`,
`is_title_case`, `grounding_shadow`, `citypods/chapter_title_grounding.py`, its script and the
`grounding-issue` job are removed; GH#2966 is closed.

**What replaces the shadow record.** The shadow record was the only stored copy of a rejected
answer, and only for grounding-only rejections, so a fallback rejected as `clipped` or
`short_overlong` could not be studied. `rejected_answer` now keeps, with every rejection that
had an answer (`failures[cid][i].answer`): the short and standard titles, the words the
grounding check held against them (`absent_ungrounded` when the chapter had no agenda text),
`window` (`agenda` or `absent`) and a 300-character excerpt. It is never served. Records
written before this change keep their `grounding` key; nothing reads it.

**Why it matters.** On the production archive (2026-12-05, 12,709 completed episodes, 120,892
LLM-titled chapters), 1,968 chapters (1.6%) are on the provider-title fallback, above the
maintainer's target of under 1%. The next pass studies them with these records (§14.28).

### 14.28 Provider-title fallbacks: what failed, and the first fixes (2026-12-05)

Maintainer target: the provider-title fallback stays a fallback, under 1% of chapters. Read of
the production archive on 2026-12-05: 1,968 of 122,860 chapters on finished episodes (1.6%).
Each fallback's failure reasons per model (rejected answer text was kept only for grounding-only
rejections before §14.27):

| Group | Chapters | Share | What failed |
|---|---|---|---|
| Lettered item labels ("Item A", "Item IV-A") | 604 | 31% | all models `clipped` |
| Provider titles of 200+ characters (mostly Austin) | 451 | 23% | `ungrounded`, `short_overlong` |
| Other | 913 | 46% | mostly `ungrounded`; 121 `short_overlong` with every model |

A fourth problem is larger than every fallback together: about 10,785 accepted titles (8.9%) are
still position-only ("Item 65", "Item B2"), concentrated in four feeds. Their chapter has no
agenda window, so `absent_ungrounded` lets the model use only the provider title's words.

**Fixed here.**
- `clipped` read a capital "A" ending a title as the article "a", so "Item IV-A" was rejected
  while "Item IV-B" in the same meeting passed. "A" now counts only in lower case.
- `title_case` lower-cased the label letter, so the fallback served "Item a" and "Item IV-a"
  (600 chapters). Item labels after a label word ("Item", "Phase", "Exhibit"), a lone capital
  letter ending the title and hyphenated letter labels ("IV-A") keep their case; the article
  inside a title is still lower case.
- A fallback over 45 characters drops up to three leading agenda markers ("2.", "6. B.") and is
  cut between words, never inside a word or after a joining word ("…of", "…and"). Of the 1,968
  production fallbacks, 1,417 change.

The fallback is computed at the gate, not stored, and no MP3 has been encoded, so nothing needs a
reset. Answers already rejected as `clipped` are not retried: for these chapters a model can
only repeat the label, the same text the fallback now serves.

**Next.** Study the fallbacks (groups 2–3) and the position-only titles (group 4) with the
answers §14.27 now keeps, and find what would give them an LLM title.

### 14.29 The agenda locator and item window: why "Item 65" stayed "Item 65" (2026-12-05)

Every chapter §14.28 counts as untitled was read against its agenda with the production locator:
10,793 position-only titles and 1,968 fallbacks, on 2,811 agendas (production archive,
2026-12-05). A chapter can only get more than its label when it has a **useful window**: an
agenda window of at least 50 characters. Before this change, 42 of the 10,793 had one.

**Causes found.**
- **Bare-marker lines.** Austin agendas print the item number alone ("27.", Addison "S2") with
  its text on the lines below. `item_window` read the short line as a heading over marked
  sub-items, found none, and stopped: the window was "27.", so the model could only repeat the
  label. 2,581 of the 2,623 located position-only chapters had such a window.
- **Labels the locator did not parse.** `_ITEM_REF` required a digit, so "Item A", "Item VI"
  and "Item B.1" fell through to title-text matching, which cannot match a bare label; Addison's
  "Item #R1-" and "#R10 - " lines did not count as markers.
- **A heading with no sub-items** ("A. CITIZEN COMMUNICATION", a blank line, its paragraph)
  stopped at the heading.
- **Descriptive titles with a file id.** Dallas titles ("27. 23-2577 An ordinance amending
  ...") do not match the agenda text, where the file id is on its own line after the item.

**Changed (`LOCATOR_VERSION` 2).**
- `item_window`: a bare marker line reads on through its continuation lines and stops at the
  next marker, bare ones included; a heading whose first following line is an unmarked
  paragraph takes that paragraph.
- `_ITEM_REF` accepts `#`, dotted ("B.1") and letter or Roman labels; a letter label matches
  only capital section headings (`exact_case`), never "a." sub-items. "Items 6-8" still reads
  as item 6; "Item IV-A" is not read as section IV.
- `_marker_lines` accepts "Item #R1-", "#R10 - " and a lettered label alone on its line ("R5").
  A bare number alone ("3") is not a marker: it is usually a page number.
- A descriptive title that matches no line falls back to its leading item number.

**Result on the same chapters.**

| | Chapters | Useful window before | After |
|---|---|---|---|
| Position-only titles | 10,793 | 42 | 4,574 |
| Provider-title fallbacks | 1,968 | 757 | 1,264 |

Six windows were lost; the four checked were wrong before ("Item B4" took a consent item "4."
elsewhere in the agenda). On the frozen eval set (223 chapters) every anchor and window is
unchanged, so §14.17's measured quality stands.

**Reopening, not re-titling.** `LOCATOR_VERSION` is stored on the title state, outside the
identity. A state below it is reopened once (`reopen_for_locator`): fallbacks and titles that
only repeat a position label (`POSITION_ONLY`) lose their title and failures and go back to the
chain; every other title stays. About 12,750 chapters are asked again, not 122,000. Until the
lane has visited a meeting, the encode gate holds it as `pending:reopen`, so no MP3 is encoded
and then retagged. The answers rejected on the way are now kept (§14.27): that rerun is the
study of the fallbacks that had a window and still failed (757 before this change).

**Not fixed here (still without a useful window).**

| Cause | Position-only | Fallback |
|---|---|---|
| No agenda line for the label (numbering differs, restarts per section, or text missing) | 2,687 | 323 |
| Agenda text cut at `AGENDA_TEXT_MAX_CHARS` (50,000; 462 episodes) | 2,318 | 177 |
| Window under 50 characters ("Item #R2- Consent Agenda.") | 889 | 178 |
| Agenda text under 2,000 characters | 325 | 26 |

60 of the 2,811 agenda artifacts hold raw PDF syntax ("5 0 obj ... stream"), not extracted
text: an `AgendaTextStage` defect, separate from this lane.

### 14.30 Transcript-window fallback design (2026-12-05, L2; built default off 2026-12-06)

Design for rescuing chapters that remain untitled (in `provider_fallbacks` or `POSITION_ONLY`)
after the agenda-grounded chain finishes.

**Measured scope (2026-12-05).** Of the 6,923 chapters still without a real title after §14.29
(2,495 `capped` — addressed separately by raising `AGENDA_TEXT_MAX_CHARS` to 3M — plus 3,010
`no line`, 1,067 `thin`, and 351 `agenda<2000`), **2,460 (35.5%)** have a transcript (`1,138`
no-line, `730` capped, `407` thin, `185` short-agenda) and **4,463 (64.5%)** have none yet. A
12-chapter sample (`transcripts.json`) confirmed that the 6 chapters with transcripts clearly
identify the item topic in speech (e.g., cat euthanasia report spikes, Regional Intelligence
Center briefing, minutes approval, PUC docket 49125).

**Design (maintainer-approved direction, L2 → L3 after eval).**
1. **Trigger:** Runs only for chapters that end the agenda-grounded chain as a provider fallback
   or `POSITION_ONLY` title, when the episode has a stored transcript with segments inside the
   chapter's `[start, end)` served-time span.
2. **Full-section transcript input:** Pass the **entire transcript section** from the chapter's
   `start` up to the next chapter's `start` (since the substantive overview often appears in a
   staff presentation mid-item rather than the opening seconds), bounded only by route context
   capacity.
3. **Grounding & validation:** Run the existing grounding check against the chapter's transcript
   excerpt (instead of the agenda), enforce the 45-character `short_title` limit, and reject
   position-only repeats (`POSITION_ONLY`).
4. **Gradual transcript backfill:** Meetings without a transcript are not held back — they take
   their cleaned provider fallback title now. When ASR backfill later populates `transcript_key`,
   the lane re-opens only that meeting's fallback / `POSITION_ONLY` chapters; if a transcript
   title succeeds, the MP3 gets a single ID3 `replace_tag` pass with no audio re-encode.
5. **Next step before implementation:** Build a small dev eval (~30–50 chapters with transcripts
   from the 2,460-chapter pool) to verify prompt grounding and title quality before moving to L3.
6. **Visibility and regression guard:** `/admin/status` (`embedded_chapters.status_counts`) should
   report chapter-level title-source counts over eligible episodes — LLM agenda-titled, LLM
   transcript-titled, position-only repeats, and provider-title fallbacks (plus fallback share) —
   so any quality regression is visible immediately rather than masked by episode-level gate
   completion. **Built 2026-12-06** (GH#2859): `TitleGate.sources` records one source per chapter
   and `status_counts()["chapter_titles"]` reports `chapters`, `by_source` (`llm`,
   `position_only`, `provider_fallback`, `abstained`, `invalid_short`), `fallback_share` (the last
   three) and `position_only_share` over finished episodes. A `transcript` source is added with the
   transcript-window tier itself; until then every LLM title is agenda-grounded.

**Built default off (2026-12-06, GH#2859).** `citypods/chapter_title_transcript.py` plus the
`ProviderChapterTitlesStage` tier, behind `provider_chapter_titles_transcript_fallback_enabled`
(false). Decisions made in the code, for review:
- **Trigger.** Only chapters the agenda chain finished as provider fallbacks (every model failed)
  or position-only titles, with transcript segments starting in `[start, next chapter start)`.
  Same model chain as the agenda tier; its own `transcript_failures`, so agenda failures do not
  use up the transcript tier. They are kept per transcript (`transcript_failures_key`), so a
  replaced transcript starts the chain again once and then advances through it.
- **Size.** Each section is capped at 60,000 characters (head and tail kept); a job packs chapters
  up to 60,000 transcript characters (`pack_transcript_jobs`), so one long section goes alone.
  Transcript jobs are never bundled across meetings.
- **Checks.** `window_failures` against the transcript section (names and numbers must appear in
  it, or in the provider title), plus a `POSITION_ONLY` rejection. Accepted titles carry
  `match: "transcript"` and `prompt_version: transcript-v1`; `/admin/status` counts them as
  `transcript`.
- **Reopen.** The lane records the `transcript_key` it settled against; a new or changed transcript
  for a meeting that still has a fallback or position-only chapter reopens it once, only while the
  flag is on. The encode gate has no reopen of its own: it holds the meeting once the lane writes
  the pending transcript job (`pending:in-flight`), so with the flag off nothing is held.
- **Off.** No transcript is read and nothing reopens; a pending transcript job is cancelled and
  dropped (like a job for a model that left the chain), so the meeting settles.

**Before enabling** (done 2026-12-10, §14.32): the item 5 eval (about 30–50 chapters with transcripts from the 2,460-chapter
pool: grounding against ASR errors, title quality, calls and tokens per chapter), recorded here.
Enabling is its own config change; turning it on reopens the eligible finished meetings once.

### 14.31 The agenda span: up to the next claimed item, multi-item chapters whole (2026-12-10)

**Question (maintainer).** A chapter covers everything until the next chapter starts, so should
its window run from its item line to the next chapter's item line?

**Measured: not literally.** Over finished episodes, of about 29,900 located chapters followed by
another, 3,500 (12%) have a next chapter that sits *earlier* in the agenda and 927 share a line:
meetings take items out of order. Of 22,387 in-order spans, 62% contain other agenda items and
1,833 contain 20 or more (skipped, consent or later items), which would invite the composite
titles the pilot showed.

**Changed (maintainer-approved).**
- A window stops at the next agenda line **any** chapter of the meeting points at, in agenda
  order, not meeting order.
- The 12-line and 1,500-character limits are gone. The item still ends at a blank line or its next
  sibling marker. `ITEM_MAX_CHARS` is 12,000, a safety bound only (3 of 7,496 production windows
  reach 11,000).
- A multi-item chapter ("Items 55 - 60", "Items 3, 5 & 8") gets one part per named item, joined
  with "[...]"; `start`/`end` are the outer bounds and `parts` lists the spans.

`LOCATOR_VERSION` stays "2": no accepted or failed chapter is reopened (see the production result
below). New and pending jobs use the new windows.

**Eval (frozen set, 223 chapters; 11 windows changed, no gold anchor lost, one more covered).**
App-title rubric, GLM then Nemotron, window-v1:

| Split | Windows | App mean | Full marks | Wrong item |
|---|---|---|---|---|
| dev (148) | old | 4.750 | 0.811 | 0 |
| dev (148) | new | 4.764 | 0.824 | 0 |
| test (75) | old | 4.680 | 0.733 | 1 |
| test (75) | new | 4.693 | 0.747 | 1 |

The differences are within run-to-run noise: of the chapters whose window did not change, 40%
still got a different GLM title. Runs: `span-*` in `evals/chapter-titles/results/` (GLM dev on
the NVIDIA route, test on OrcaRouter; Nemotron on NVIDIA with the lane's output limit).

**Production sample.** 40 chapters whose window grew by more than 30%, titled by GLM from the old
and the new window: real titles 31 → 30, position-only 3 → 3, rejected 6 → 7. The gain is
completeness, not acceptance: multi-item titles now cover their later items ("Berkman Terraces and
Nuckols Crossing", where the old window held only the first). On all 12,761 chapters of §14.28 the
count with a useful window is flat (position-only 4,724 → 4,704, fallbacks 1,282 → 1,281): this
change does not move the fallback share.

**Harness finding.** The eval capped output at 400 tokens per chapter; Nemotron now reasons
through that and returns nothing (`finish_reason: length`, 210 of 223 unparseable). The lane
sends the route's whole output limit (`max_tokens_mode: route_max`), so production is not
affected. `--route-max` makes the harness do the same.

### 14.32 Transcript-window eval (§14.30 item 5, 2026-12-10)

`scripts/eval_chapter_title_transcript.py` runs the built tier's own excerpt, prompt, job packing
and validators. `evals/chapter-titles/transcript-set.json`: 42 chapters sampled (seed 3036) from
1,690 production chapters that are fallbacks or position-only, have no useful agenda window and
have a transcript: 22 no-line, 12 thin-window, 8 short-agenda. Excerpts are read from storage
(`freeze --refill`), 94 to 59,995 characters, median 7,864.

| Stage (lane order) | Asked | Accepted | Tokens | Rejections |
|---|---|---|---|---|
| GLM 5.3 flash (OrcaRouter, `low`) | 42 | 35 | 170,252 | 5 ungrounded, 1 overlong, 1 invented outcome |
| Nemotron 3.5 super (NVIDIA) | 7 | 6 | 58,002 | 1 ungrounded |
| MiniMax M3.1 flash | 1 | 0 | 1,079 | 1 ungrounded |
| **Chain** | **42** | **41 (98%)** | | |

By cause: no-line 22/22, short-agenda 8/8, thin-window 11/12. About 5,500 tokens per chapter
(one call per chapter in this sample, which spreads meetings; the lane packs a meeting's chapters
up to 60,000 transcript characters).

**Quality.** Acceptance is mechanical (names and numbers must appear in the transcript). The agent
read 14 accepted GLM titles against their excerpts: all on the subject discussed, two general
("Land Development Code second reading", "Project review guidelines update"). This is an agent's
read, not a blind human ranking. Examples: "FY 2019-2020 salary schedules" (was "Item 10"),
"Lake Austin no-wake zones" ("Item 12"), "612 East 6th Street blade sign" ("Item 3 C8").

**Result.** Enabled by maintainer decision on 2026-12-22 (GH#3270). It only reaches chapters whose
episode has a transcript: 2,460 of the 6,923 without a useful agenda window on 2026-12-05.

### 14.33 A fourth model beside MiniMax (2026-12-26)

MiniMax M3.1 flash's one NVIDIA route has answered nothing since 2026-12-18 (timeouts). The
maintainer asked for another eligible model rather than removing it. Four free models ran the
window prompt on dev (`--route-max`, one worker, 22 calls each); the app-surface rubric:

| Model | Calls answered | Median s/call | App mean | Full marks | Fits | Provider served | Page mean |
|---|---|---|---|---|---|---|---|
| **DeepSeek V4.1 Flash** | 22/22 | 14 | **4.831** | **0.885** | 1.000 | 0.000 | 4.750 |
| Reflection Beam Contributor | 22/22 | 16 | 4.716 | 0.791 | 0.986 | 0.020 | 4.682 |
| GLM 5.3 flash (§14.13) | 22/22 | 3 | 4.750 | 0.811 | 1.000 | 0.007 | 4.642 |
| MiniMax M3.1 flash (§14.16) | 22/22 | 49 | 4.655 | 0.764 | 0.939 | 0.061 | 4.601 |
| Gemma 4 31B | route failures | | | | | | |
| GLM 4.7 flash | route failures | | | | | | |

No model named a wrong item. DeepSeek is appended fourth: it takes chapters the first three fail,
and MiniMax jobs may run on it while MiniMax is unavailable (§15.2). The test split was not run.
It shares its routes with the chapter locator and the adjudicator (OrcaRouter 800 a day, two
BeatAPI accounts at 1 a minute).

## 15. FLAME 64 kbps rollover (2026-12-21)

Status: **Implemented** — tracked in GH#3348. Build PR #3350 (Clang FLAME build and vector-path
check), runtime switch PR #3360, bundle pin PR #3361, production enable PR #3363. This amends
§13.9's codec choice.

**Decision.** Chaptered MP3s now use **64 kbps mono CBR FLAME** (`-flame 1 -b:a 64k -ac 1`) on the
pinned Clang-built bundle: `constraints/ffmpeg.env` sets `FFMPEG_BUNDLE_VERSION=7.1.6-flame2` with
SHA-256 `02ea96a166ed00fc2a79cf98d184938e3dd039c62441cfe4b07573606f769ecb` and FLAME commit
`7f495df1fab3872e51bdd28ddcdc6dec3a5777c1`. Production config sets
`embedded_chapters_flame_enabled: true` and `embedded_chapters_mp3_kbps: 64`; `audio_max_kbps: 96`
and the hosted M4A recipe (and `audio_spec_hash`) do not change. The default LAME/96 key payload is
unchanged; a non-default encoder or bitrate folds into `chapter_set_hash`, and `embedded_audio`
records `encoder` and `kbps`.

**Why.** The GCC-built x86_64 FLAME bundle silently used the scalar quantizer and diverged from
arm64; building with Clang activates the vector path (`FQ_NEON=1`, checked at build time). 64 kbps
also cuts MP3 storage by a third vs 96 kbps while keeping mono CBR.

**Validation.** Four real episodes, 138 20-second quality windows, 1,324-word ASR sample;
`7.1.6-flame2` Clang x86_64 FLAME vs stock `7.1.6` LAME, both 64 kbps mono CBR:

| Metric | LAME 64k | FLAME 64k |
|---|---|---|
| SNR (dB) | 19.10 | 21.63 |
| PESQ-WB | 4.4912 | 4.4908 |
| STOI | 0.99609 | 0.99645 |
| log-mel MSE | 0.1866 | 0.1662 |
| WER vs source | 2.64% | 3.93% |

Switch checks passed on all four (distinct keys, old LAME files untouched, correct dirty flags,
zero errors, empty sync audits, identical CBR output sizes). The earlier 96 kbps Clang x86_64
check matched arm64 FLAME quality (SNR 24.963 vs 24.965 dB, PESQ 4.610997 vs 4.611055, STOI
0.999397 vs 0.999396, log-mel MSE 0.055884 vs 0.055850) and beat x86_64 LAME on WER (2.04% vs
2.19%). The 64 kbps WER figure is from the same small mixed sample.

**Rollout and rollback.** Every existing 96 kbps LAME MP3 becomes stale under the new key. The
audio lane processes newest first, capped by `embedded_chapters_per_run` (25 uploads per audio
shard at rollout; raised to 50 per shard on 2026-12-21, §15.1). Old MP3s keep serving until the
replacement is uploaded, then weekly `audio-gc` deletes them after the 21-day orphan quarantine
(about 3-4 weekly runs). `/admin/status` shows the served encoder/bitrate mix (`mp3_by_format`).
Rollback:
`embedded_chapters_flame_enabled: false` starts a paced re-encode back to LAME at 64 kbps;
turning off `reference_chapter_overlays_enabled` returns feeds to M4A immediately with no
re-encode, and turning off `embedded_chapter_overlays_enabled` stops new MP3 work.

### 15.1 Rollout cap decision (2026-12-21, GH#3270)

Measured 4-hourly `audio.yml` runs before the FLAME switch (cap 25 per audio shard, four shards):

| Run created (UTC) | Run length | Shard minutes (0/1/2/3) | `embedded-mp3:transcoded` |
|---|---|---|---|
| 2026-12-20 20:18 | 28 min | 9 / 21 / 19 / 22 | 71 |
| 2026-12-20 23:51 | 28 min | 21 / 11 / 20 / 4 | 72 |
| 2026-12-21 06:21 | 27 min | 16 / 20 / 12 / 15 | 100 (25 each) |
| 2026-12-21 18:13 | 27 min | 16 / 10 / 20 / 4 | 72 (25 / 22 / 25 / 0) |

Each run has a 240-minute timeout (about 204 minutes usable at the stop margin); the longest shard
was 22 minutes, so the per-shard cap, not the stop window, limits throughput. At 18:13 UTC the
deduped backfill queue (`embedded-run-cap`) was 7,831 + 2,438 + 3,936 ≈ 14,200, the gate had
≈ 14,362 finished episodes, and all existing MP3s (1,484 on 2026-12-17) were also stale for
FLAME 64 kbps, for roughly 16-17k episodes to (re)encode.

**Decision.** Raise `embedded_chapters_per_run` from 25 to 50 uploads per audio shard (up to 200
per 4-hourly run, about 1,200 per day at six runs per day). The measured mean at 25/shard was
about 79 per run (71-100), about 35-40 days for 16-17k episodes; at 50/shard the expected
14-17 days is short enough to watch for a few clean days. Keep 50 until the first FLAME runs show
clean shard times and zero `embedded-mp3` errors; then consider 100/shard (about 7-8 days). The
first FLAME run (scheduled 21:47 UTC, delayed by Actions cron) had not completed at decision time.
Rollback is the previous value, 25.

**Update 2026-12-22 (cap-50 runs, slide-art no-op).** Two cap-50 runs completed: run 51053380484
(scheduled 12:07 UTC) transcoded 196 MP3s and logged 4 errors; run 51004922704 (manual 07:54
UTC) transcoded 195 and logged 5. All errors were
`slide art unavailable; the stored MP3 already has this plan`: a slide's art was still missing
after an earlier MP3 was written without it, so the next run rewrote the same plan and raised
instead of being a no-op. Each error consumed one of the 200 upload slots and set a 24-hour
`failed` backoff, which is why both runs stopped just short of 200. The audio lane now returns
the slot, records no failure marker, and defers as `art-unavailable` until the art exists. Shard
times in those runs were 22-42 min and 18-37 min (vs the 204-minute stop budget), with no other
errors. With that failure path fixed, 100 uploads per shard is safe: doubling the cap adds about
one more batch of 50 sequential FLAME 64 kbps encodes per shard, still far inside the stop
budget, and removes the only observed source of cap-slot waste. Expected throughput is up to
400/run and about 2,400/day at six runs per day; at the current ~16-17k backlog that is about
7-8 days instead of 14-17. The Worker trigger for `audio.yml` (`config/producer_triggers.yml`,
:43 every four hours) was added the same day because the observed cadence was 2-4 runs/day vs
the planned six. Keep watching shard minutes and `embedded-mp3` errors; roll back to 50 if either
regresses. The config value stays 50 until that clean observation window is confirmed.

**Update 2026-12-22 (cap raised to 200 per shard).** Maintainer decision raised
`embedded_chapters_per_run` from 50 to 200 per audio shard (up to 800 per 4-hourly run). At the
50/shard cap, the slowest shard in run 51053380484 took 42 minutes for 50 uploads; four times
that is about 168 minutes, inside the 204-minute stop budget and the 240-minute trigger interval,
with about 36 minutes of margin. At up to ~4,800 MP3s/day, the ~16-17k FLAME backfill should
finish in about 3.5 days. Rollback is 50. The slide-art deferral keeps missing-art episodes from
using a slot; episodes whose slides lane finishes later are picked up again because their plan
key changes.

**Update 2026-12-22 (slide-art repair path and producer yield audit).** A ready slides block
whose stored JPEG is missing is now repaired without waiting for manual regeneration: when audio
defers `art-unavailable`, it records an `art_unavailable` marker keyed to the current slides block
token. The slides lane treats that as pending work, puts the episode ahead of the regular backlog,
re-runs detection and re-uploads the missing content-addressed JPEGs; the audio lane then retags
the MP3 and clears the marker. A failed repair keeps the ready block and its marker, records its
attempt count on the block, and stops retrying after three attempts. The CodeRabbit queued-schedule finding fixed for audio was audited
across the other Worker-triggered workflows in `config/producer_triggers.yml`: the same
early-yield/guard-skip bug affected `chapter-agenda`, `chapter-locator`, `chapter-titles`,
`judge`, `moments` and `tag`, and all seven enriched lanes now ignore queued `schedule` runs when
deciding to yield. `llm-deferred-sweep` (bounded script, no yield predicate) and `decision-batch`
(short shell control job) are not affected.

### 15.2 MiniMax stays third, with a fallback while it is unavailable (2026-12-22)

On 2026-12-22 every MiniMax M3.1 flash call on its one NVIDIA route ran out of time, and a direct
16-token request returned a gateway 504. NVIDIA's Nemotron answered normally, so this is read as a
passing backend fault: MiniMax stays in the chain and the route health ladder backs it off. A
MiniMax title job now also names GLM and Nemotron, used only while MiniMax is unavailable.
