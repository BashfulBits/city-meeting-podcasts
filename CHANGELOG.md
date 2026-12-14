# Changelog

All notable changes to this project are recorded here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The project is **pre-1.0 (beta)** and does not
yet cut tagged releases, so entries are grouped by milestone (most recent first) rather than by version.
Once 1.0 ships, entries move under semver tags.

> This is the **living history of what shipped**. The forward-looking plan lives in
> [ROADMAP.md](ROADMAP.md) and [`review/11`](review/11-technical-design-roadmap.md); when an initiative
> is implemented, add it here as part of the same work (see the doc-update contract in
> [CONTRIBUTING.md](CONTRIBUTING.md)).

## Unreleased

<!-- NOTICE: Do NOT edit this section directly in pull requests! Add a fragment file in
     changelog.d/<slug>.md instead. A GitHub Action compiles fragments into CHANGELOG.md
     upon merge to main, preventing rebase merge conflicts. See CONTRIBUTING.md. -->
- **Judge-eval cohort: a repeated question never reaches a judge twice.** Cohort rows frozen
  before #2995 repeat 11 questions, which made every sibling packet holding one fail the
  duplicate-answer-id check and exhaust its retry marker. Packets now drop repeats for every
  judge (not only Karpo), keep the original recipe for packets already answered, and `freeze`
  and `run` warn when the cohort holds repeated keys.

- **Tests no longer file production "LLM request too large" issues (#3210).** The remedy workflow
  runs the full pytest suite on a runner whose `RUNNER_TEMP` holds the real oversize report, so a
  test that tripped an oversize path (fixture source `test-source`) filed a warning issue. An
  autouse fixture now points `CITYPODS_OVERSIZE_REPORT` at a per-test temp file.

- **A stale feed now points at the provider rows that probably replaced it (#2982 follow-up).**
  When a feed is stale, or past 60% of its stale threshold, the audit looks for provider rows
  published after its newest episode that match no feed's body filter and share meaningful words
  with that feed (`citypods/stale_hints.py`, no extra network calls). Matches are (a) appended to
  the feed's `stale` finding as a possible rename, (b) resurfaced in `unexpected-body` even when
  the label is already archived (so a failed or auto-resolved remedy no longer hides a still-broken
  filter), and (c) added to the remedy evidence as `stale_hint` and described in the classifier
  prompt, so the existing LLM classification and PR can propose the `body_any` union with that
  context. Dormant, paused and retired feeds are not hinted. Verified against the live Fort Worth
  provider: exactly the one renamed label is linked to the right feed, no other feed is flagged.

- **Fort Worth LIAC feed matches its renamed body again (#2982); archival agenda rejections no
  longer hold `agenda-quality` open (#2989).** The Granicus body was renamed from "Legislative and
  Intergovernmental Affairs Committee" to "Legislative and Intergovernmental Affairs", so every
  new meeting fell outside the feed's body filter and the feed went stale; the new label is now
  in `body_any`. `check_agenda_quality` skips rejected agendas for meetings older than 730 days
  (counted as assessed and named in the finding note): they are archive history that no
  extractor tuning will fix.

- **Truncated/throttled episodes now self-heal faster and stay visible (#3037).** Feed health
  counts the transient fetch codes `truncated`/`rate_limited`/`timeout` with the deferred
  backlog, so a stuck truncated backlog fires the deferred-audio aggregate instead of staying
  invisible. Backoff waits for those codes cap at 7 days instead of 30; other codes keep the
  30-day cap. A truncated encode now gets one in-run retry: the cached copy is dropped and
  refetched with the declared length, which falls back to the byte-verified Worker download,
  before any failure is recorded. Truncation failures persist the probed and declared seconds
  (`audio.error_probed_seconds` / `audio.error_declared_seconds`) so a short fetch can be told
  from a too-large declared length. No pipeline-version bump and no backfill: already-stored
  records are not invalidated; the shorter waits and new evidence apply on each episode's next
  materialization attempt.
- **Feed-health issues now wait for a second bad run and more transient failures clear
  themselves (#3037 follow-up).** `dead-enclosure`, `drift`, `view-cap`, `media-too-large`,
  `roster-quality` and `meetings-url-dead` no longer open a *new* issue on the first bad
  observation: `citypods/audit_confirm.py` holds the finding until the same `(check, feed)` was
  also bad on a run at least 12 hours earlier (state in `audit-pending.json`, persisted by
  `actions/cache` in `audit.yml`, enabled with `--pending-file`). Checks that already have an
  open issue keep updating as before, so no row is dropped or closed by the gate. A transient
  HEAD failure (network error, 429, 5xx) is re-probed once before `dead-enclosure` re-resolves
  or files. The timeline planner no longer records a `timeline-cache` failure when no source
  cache is configured (dry run), since that says nothing about the source. For
  `truncated`/`rate_limited`/`timeout`, backoff restarts from one day after every 8 attempts
  (stateless, never faster than daily) so long-stuck episodes get a fresh try without the manual
  reset script.

- **Chapter locator.** Re-enabled `nvidia/nemotron-3-ultra-550b-a55b:free` in the
  `chapter-locator` lane (`config/site_config.yml`) and pooled it in
  `select_production_locator_models` up to `NEMOTRON_TIMEOUT_SAFE_INPUT_TOKENS` (200,000) without
  changing recipe hashes; added one-shot cross-model verification for 0-anchor split parts in
  `chapter_locator_split_stage.py` and `stages.py`.

# Locator bundled decision judge (review/65 section 13).

- Added offline-only bundled judge in `citypods/chapter_locator_split.py`:
  one decision-model call per meeting (`bundled-choice-v1`). Each
  conflicted agenda item is one `choice` question (A/B/C... = candidate
  units). The reply gives `choice` plus per-option `probabilities` and
  `confidence`, which are more exact and easier to parse than chat JSON.
- Added `run_split_arms.py --with-judge` (OpenRouter
  `perplexity/pplx-decider-v1.3:free`, direct `POST /api/alpha/decisions`,
  same shape as `evals/decision-tagger`). Dry run `U,S4 --with-judge`:
  60 part calls + 12 worst-case judge calls = 72 base, within 84 cap.
  Judge output is bundled per meeting, resumable, and counted in budget.

# Locator R-budget iteration (review/65 section 13).

- Recorded the section 13 plan: deepseek-v4.1-flash, v2 dev / v3-dev test
  with one conditional v3-dev-tune / v3-test-confirm round, doubled largest
  rejection (709,545 -> 1,419,090 estimate) scaled by the 1M-window ratio
  (0.465), failed-job content audit first, arm R before S2/S3.
- Added offline-only `scripts/locator_r_budget.py` (budgets + failure
  summary, no live calls).
- Verified pooled route caps from the compiled catalog: v4.1 max 111,616
  estimate tokens (BeatAPI 128k legs only, no OrcaRouter leg -- the 1M
  assumption does not hold for v4.1); v4 max 980,000 via OrcaRouter
  (unvalidated for locator packets); MiniMax 650,738 confirmed.
- Added default-off R reduction in `citypods/chapter_locator_split.py`
  (structural / boilerplate / stride levels, fixed-max removal fraction)
  with unit tests; budget script sweeps keep levels 1.0/0.75/0.5 plus
  fixed-max targets per meeting to find the recall crossover.
- Redirect 2026-12-11: iterate on the three production lane models
  (v4 pooled max 980,000 via OrcaRouter, MiniMax 650,738 via NVIDIA,
  Kimi K3.1 Pro 967,842 via NVIDIA); v4.1 stays out (111,616 BeatAPI
  only, retired/reusable). Production fixed-max sweep on holdout-v1
  needs zero removal, so the 1.0/0.75/0.5 sweep carries the crossover.
- Smoke test 2026-12-11 (live, 1-token Ping): Orca v4 200 usable
  (healthy), BeatAPI v4 404 model-not-available-to-key (leg dead,
  Orca still serves the pool), MiniMax 200 with choices (healthy),
  Kimi K3.1 Pro ReadTimeout at 30 s and 120 s (recheck needed).
  R dev proceeds on v4 (Orca) + MiniMax; Kimi joins after a good ping.
- Follow-up: BeatAPI minimax leg also 404s (and keys as
  `minimax/...`, not the lane's `minimaxai/...`, so the lane never
  matches it). NVIDIA lists exactly one Kimi (`kimi-k3.1-pro`).
- Eval set 2026-12-11: v4 (Orca), MiniMax + Nemotron Ultra (1M class,
  pooled est 533,979 x3 legs, NVIDIA leg Pinged 200 usable) stay in;
  Nemotron 3.5 Super VL is OUT (262k window, pooled est ~115k, below
  the 191,294 cohort max). Kimi stays deprioritized. `run_model_arm.py`
  takes `--keep-fraction` for R arms; v4 R-1.0 pilot interrupted, no
  results yet.
- Pilot 2026-12-11 (1 meeting, R-1.0, baseline): v4 (Orca), MiniMax
  and Ultra (NVIDIA) all valid first-attempt with 14/14 anchors
  (204 s / 66 s / 126 s). UID has no gold targets, so this proves
  R-path health, not recall; the scored 1.0/0.75/0.5 sweep is next.
- Sweep 2026-12-11 (12 meetings, FULL/1.0/0.75/0.5, baseline): MiniMax
  `FULL` 80.5% timing / 84.8% item (11/12 valid) -> `R-0.5` 69.6% /
  75.5%; Ultra `FULL` 85.3% / 89.8% (12/12 valid) -> `R-1.0` 71.6% /
  73.1%, `R-0.75` 78.4% / 83.3%, `R-0.5` 67.6% / 67.0%; v4 `FULL`
  rejected 12/12 by OrcaRouter's ~80k free-tier cap (`max_ok=77,520`,
  `min_cap_fail=81,301`), `R-0.75` 70.9% / 77.5% (8/12 valid). Diagnosed
  `R-1.0` recall drop: `R_FILLER_MIN_CHARS=20` + `adjourn` regex in
  `is_low_signal_unit` stripped ~92% of units on short-unit meetings.
- Fix 2026-12-11: length rule removed (all 1,703 drops on 149e were
  length; 7 of 17 gold boundaries sat on dropped short transitions) and
  minutes-approval removed from the boilerplate regex (2 gold hits in
  116 groups). Re-test: MiniMax `R-1.0` 79.3% / 83.3% (12/12, -1.2 /
  -1.5 vs FULL), Ultra `R-1.0` 84.5% / 87.0% (12/12, -0.8 / -2.8 vs
  FULL); 149e recovered on both (MiniMax invalid->11 anchors, Ultra
  1->13 anchors). v4 retry of 27 rate-limited runs in progress.
- Fix 2026-12-12: narrowed the boilerplate regex to pledge + roll
  call only (recess/adjourn kept: bb56 gold sits on an adjourn unit),
  made `R-1.0` structural-only (`drop_low_signal` defaults to
  `keep_fraction < 1.0`), and made stride token-proportioned. Offline
  check on the 12-meeting cohort: `R-1.0` keeps 100% units/tokens on
  all 12; `0.75`/`0.5` hit 0.75/0.50 token share exactly. New MiniMax
  + Ultra `R`  sweep launched under the fixed code; v4 skipped (Orca
 free-tier cap + rate limits need a separate retry).
- Fixed-R sweep result 2026-12-12 (72 calls, MiniMax + Ultra):
  `R-1.0` ties/beats `FULL` (MiniMax 96/116 timing, 94/108 item,
  12/12 valid; Ultra 99/116, 97/108, ties `FULL` exactly);
  stride only costs (MiniMax -8.7 item pts at 0.75, -20.3 at 0.5;
  Ultra 0.75 collapses with 2 invalid, 0.5 at 64/116). Lenient
  agenda cover: MiniMax `R-1.0` 102/108, Ultra `R-1.0` 104/108.
  Reduction never helps recall; `R-1.0` is the compact format.

# Locator split: tolerant parse, double coverage, veto judge (review/65 §13.8+)

- S4 + bundled-judge sweep (2026-12-12, MiniMax, 72 calls): U 12/12 valid at
  78.9% recall; S4 and S4+J 10/12 valid at 76.1%. The judge ran on all 12
  meetings but matched the code merge almost everywhere, so S4+J == S4.
- Invalid-meeting correction: the two failures came from one out-of-window
  unit id per part-2 response, not from empty parts (empty is contract-valid).
  New pure `parse_part_anchors_tolerant` drops out-of-window anchors and keeps
  the rest; strict errors still raise. Wired into `merge_arm_responses`,
  `obtain_part` (saves a repair call), and the judge revalidation paths.
- Offline re-merge of the saved S4 responses with the tolerant parse (no new
  calls): 12/12 valid, 82.6% recall (+3.7 pts vs U). Pass bar: validity,
  non-inferiority, and false-anchor True; seam still False (2/4 cases).
- New offline-only pure functions: `plan_double_coverage_windows` (every
  interior unit in exactly two parts; cohort cost 1.16x-1.48x of S4 tokens,
  same call count), `merge_agreement_anchors` / `collect_veto_candidates`
  (agreement auto-accepts, rest goes to judge), and `build_veto_decision` /
  `apply_veto_winners` (per-item NONE escape so the judge can drop false
  anchors instead of forcing a pick). Recommended scope vets only the 22
  far-apart groups (singletons are 95.7% correct as-is).
- Live judge sweeps on the saved parts (2026-12-12, no part calls, $0.016
  total): D4 81.7% -> D4+V 83.5% recall (91/109) at 14.6% false-anchor and
  19.5% wrong-anchor, the best arm. Judging singletons too (`--with-agree`,
  `include_singletons=True`) loses on S4 (82.6 -> 79.8) and only ties D4, so
  singletons stay trusted.
- Chat judge transport (`--judge-transport chat`,
  `build_veto_chat_messages` / `parse_chat_letters`) lets a high-reasoning
  chat model replace the decisions endpoint: GLM 5.3 flash ties D4+V at
  83.5% recall and 18.8% wrong-anchor for about $0.001 per meeting.
- Strict two-part agreement was measured offline (no live calls) and is not
  usable: keeping only items two overlapping parts both reported leaves 24
  anchors on D4 (18.3% recall, 16.7% wrong) and 3 on S4 (1.8%). A part anchors
  an item only inside its own window and the note allows an empty part, so
  neighbours rarely repeat a claim. New offline
  `evals/chapter-locator/manual-review-v2/analyze_false_anchors.py` profiles
  every anchor: the 20% wrong-anchor share is the same unsplit (U 20.4% vs D4
  20.5%), 10 of D4's 23 are right time on the wrong item, and 12 mark items
  with no published chapter (review/65 §13.12).
- Wrong-label repair was tested and rejected (offline plus 12 chat-judge
  calls): a title-word relabel moves 1 to 3 anchors per arm and loses a hit,
  because a meeting rarely says an item's title words; a judge asked which
  item truly starts at each anchor keeps the claimed item on 106 of 109
  questions. Dropping administrative titles costs 7 hits for 3 wrong anchors
  (5 with a 60 s span limit), so no filter is adopted. New offline
  `evals/chapter-locator/manual-review-v2/relabel_anchors.py` (review/65
  §13.13).
- The wrong-anchor share was traced to its source: 18 of D4's 23 wrong anchors
  sit on the exact unit the unsplit packet also chose, 3 are items the unsplit
  packet never anchored and 2 were moved by the merge, so the split adds about
  5 (S4 7). Part anchors per hour of transcript seen are 3.1 (D4) and 3.7 (S4)
  against 2.9 unsplit: small windows bid for the nearest unit inside them,
  mostly at window edges. New offline
  `evals/chapter-locator/manual-review-v2/compare_unsplit_split.py`
  (review/65 §13.14).
- The design ties the single call on the 12-meeting cohort (D4 81.7% recall,
  20.5% wrong against U 78.9%, 20.4%), but every cohort meeting fits in one
  call: the largest part packet was 39,211 estimated tokens against the
  191,294 cap. A lone-claim edge rule was measured and rejects (4 right anchors
  lost, 0 wrong removed), so no offline tweak is left; the open test is the
  real over-cap packets, which have no gold labels.
- The split ran on real oversized meetings for the first time (live, production
  path, no gold): an 11.7 h meeting at 709,545 estimated tokens (5 parts, 11
  anchors, 3 merge conflicts) and a 14.3 h meeting at 510,589 estimated tokens
  (3 parts, 11 anchors, 0 conflicts) with its single call (27 anchors). On the
  second meeting the single call put 16 of 27 anchors inside one 250 s window of
  consent items; the split put one there. The route cap is 650,738 estimated
  tokens, so 191k to 650k meetings still go out as one unscored call. New
  `evals/chapter-locator/manual-review-v2/run_oversize_split.py` and
  `build_oversize_scoring_sheet.py`; results and the hand-scoring sheet are in
  `evals/chapter-locator/results/2026-12-12-oversize-split/` (review/65 §13.15).
- The over-cap anchors are now scored in a browser page instead of a markdown table: audio seeked
  to 15 s before each anchor, transcript context, agenda evidence, and true/false verdicts saved to
  `verdicts.json`. New `evals/chapter-locator/manual-review-v2/oversize_review_server.py` and
  `oversize_review_app.html` (stdlib only), served locally and reachable through a temporary
  `cloudflared tunnel --url` (review/65 §13.15). Playback came from a local copy of the audio, not
  the CDN: `audio.citymeetings.fyi` answers `200` with the whole 645 MB object when asked for a
  byte range, so a seeking browser stalled after about one second (review/65 §13.15). Serving that
  local copy with real `206` responses still stalled, because the media element streams the whole
  600 MB response through the quick tunnel. The page now plays a short clip cut from the local copy
  (`/api/clip/<uid>?start=&length=`, 1 min / 3 min / 10 min from 20 s before the anchor), which
  plays to the end. Clips are re-encoded to mono AAC at 40 kbit/s (5.2 KB/s, 313 KB per minute)
  because a stream copy keeps the 100 kbit/s source bitrate, and a phone on a weak cellular link
  then plays the first buffered second and waits. Verified through the tunnel: Chrome with an
  iPhone profile at 10 KB/s and WebKit with an iPhone 13 profile both played a 60 s clip without
  a stop. The page shows the player state, so a stall is visible. The hand verdicts turn into a
  score with the new offline
  `evals/chapter-locator/manual-review-v2/score_oversize_verdicts.py`: per arm true/false/unsure
  counts, correct and wrong shares over judged anchors, false anchors split into right time
  (within 60 s of a published chapter) and wrong time, and the items both arms anchor.
- The page now separates the two times it shows. A blue box holds the **marker** — the model's
  predicted start for the claimed agenda item, which is the value under test — and a line under it
  holds the nearest provider chapter with its own clock time, its signed gap to the marker, and the
  chapter the marker falls inside. Before, both times sat in identical pills with no label. The
  scoring sheet gets the same wording ("marker (item start)" / "gap"), and its header says that the
  nearest published chapter can belong to another item (review/65 §13.15).
- The scoring page now shows the meeting clock as the clip plays. The player counts seconds from the
  start of the clip, so no number on the page matched the marker time, and the transcript looked a
  few seconds late. It was: unit ids are one-based (`u00001` is the first unit) and both
  `oversize_review_app.html` and `build_oversize_scoring_sheet.py` read the suffix as a list
  position, so they showed the unit *after* the marker (02:40:54 marker, 02:41:00 text). Fixed in
  both, with a regression test (`tests/test_oversize_review_units.py`). The page now prints the
  meeting time under the player, the clip window, and a time on every transcript line. The
  timestamps themselves are correct: the word sidecar is on the served timeline (last segment
  51,649.22 s against a 51,649.59 s audio), and an independent transcription of the served audio at
  the marker reproduces the quoted text (review/65 §13.15).
- The 49 anchors of the two oversized meetings are hand-scored: split 19 of 22 correct (86.4 %),
  single call 26 of 27 (96.3 %), and 11 of 11 on the meeting that is over the route cap and has no
  single call. On the meeting both arms cover, the gap is coverage, not position: the single call
  anchors 27 of 42 items and the split 11, and the split drops 17 items whose single anchor the
  reviewer marked true, while the two arms agree within 8 s on 5 of the 10 items they share. Three
  verdict pairs do not fit one 60 s window and need a decision (review/65 §13.16).
- The scoring page now opens a single anchor from a link and has a row box to jump to one. A link
  of the form `#<uid>/<arm>/<row>` opens that row (split 28 at 01:54:05, for example), the header
  has `agenda row [ ] Go`, and the page writes the same hash as you move, so the phone address bar
  always names the row on screen. A row the open arm does not anchor says so under the audio bar.
  This makes the three rows that need a second look reachable on a phone without scrolling 49 cards
  (review/65 §13.16).
- The page, the scoring sheet and the scorer stopped calling an anchor's agenda position an "item".
  The printed agenda starts a new number series in each section, so its numbers repeat and none of
  them names a row: on the 14.3 h meeting the Consent Agenda is 1–71 while the zoning cases print as
  73, 95, 101–110. All three now print the parsed-list position plus one as `agenda row N of 42`,
  with the printed ref when the parser found one, so the row a reviewer was told was "item 40" reads
  `agenda row 41 · printed ref No. 19990513-70 · Chalmers Court East plan amendment`. Verdict keys
  keep the zero-based position, so the score is unchanged (review/65 §13.16).
- The scoring card now names the other arm's marker for the same item. Re-scoring a shared item used
  to mean opening two links and remembering the first time; the card prints it under the chapter
  lines (`other arm · single · marker 01:53:58 (6 s earlier than this marker, u02848) · marked
  true`). The payload gained `unit_id` for this line. Checked in headless Chrome at a phone width:
  split 27 → single 6 s earlier (u02848), split 40 → single 40 s earlier (u06203), single 26 → split
  191 s later (u03142), and nothing on the 11.7 h meeting, which has no single call.
- The hand scorer now reports coverage beside precision. The old summary only counted the anchors an
  arm emitted, so an arm that starts 11 of 42 items looked close to one that starts 27. It now takes
  the hand-true anchors as the confirmed item starts and prints, per meeting and per arm, how many
  of those items the arm anchors within 60 s: on the 14.3 h meeting the single call covers 26 of 27
  (96.3 %) and the split 10 of 27 (37.0 %); on the 11.7 h meeting the split covers 11 of 11. It also
  lists any item a reviewer marked true at two times more than 120 s apart (item 26 here), which the
  60 s rule cannot allow twice. `tests/test_oversize_coverage.py` covers the counting
  (review/65 §13.16).
- Traced where the split's missing anchors and its false ones come from, from the saved parts of the
  run (no new model call). The 17 coverage misses are not 17 misses: 16 of them are one 4-minute
  consent walk-through between 01:55:27 and 01:59:38, where the single call places 16 anchors 7 to
  66 s apart and the split places one anchor on the composite row instead. One part in eight
  answered with 6 completion tokens and no anchor on 28 % of the meeting, and the run recorded no
  error — a part that returns nothing is not evidence that nothing is there. Of the three false
  split anchors, one is a real early cue (70.9 s before its own confirmed start); the other two
  sit 6.2 s and 39.9 s from anchors the same reviewer marked true on the other arm, so those
  pairs contradict the 60 s rule rather than showing bad markers (review/65 §13.17).
- Decisions (2026-12-13): re-scored agenda rows 27, 28 and 41; verdicts stand. Row 12 (Citizen
  Communications) is an acceptable near-miss (70.9 s early) and is not counted wrong; row 41
  (Chalmers Court East plan amendment) is a confirmed error; row 28 (consent composite) stays
  false. Precision stays 19 of 22 (86.4 %). An empty part is retried on a different model when one
  is available and flagged as un-scored if still empty, instead of being recorded as a valid
  zero-anchor answer. The consent block stays one composite row (16 separate rows also acceptable).
- Measured how loose the 60 s window is on these meetings: of the 26 gaps between consecutive
  confirmed item starts on the 14.3 h meeting, 16 are under 120 s, the smallest 7.5 s, so one marker
  can be true for two items at once (that is how 13 anchors 7 to 29 s apart all passed). The median
  true anchor sits 34.8 s from the nearest published chapter start there, and 17.9 s on the 11.7 h
  meeting, so a published chapter cannot stand in for a gold item start (review/65 §13.16).

- **GPU transcripts no longer drop stretches of clear speech.** The batched decode path (Modal,
  Beam, `gcp-batch`) used faster-whisper's default VAD, which removed whole passages in the first
  production transcripts (26 s, 42 s and a muffled 2 min 50 s video section across three
  meetings). It now runs VAD at threshold 0.3. Gold set: WER 4.86% -> 4.36%, omitted 3.01% ->
  2.70% (within noise), no extra text over ten dead-air clips, no Spanish window translated. The
  sequential CPU path is unchanged. Evidence in review/67 §5.12.


- **`ASR_PIPELINE_VERSION` 4 -> 5.** Backfill: stored transcripts are **not** invalidated.
  Finished fresh-ASR transcripts from versions 3 and 4 are marked `refresh` and replaced only after
  workers have no untranscribed episode left to claim, newest meeting first, inside each backend's
  budget cap; the old transcript stays served until replaced.
  `defaults.asr_refresh_stale_transcripts: false` turns that off. Modal and Beam redeploy on
  merge. A `gcp-batch` image must be rebuilt to pick it up.

# Moments fit-smallest packing, tokenizer-first learned limits, no-reopen trackers

- **Moments fit-smallest packing.** The moments lane now sizes each packet to the
  smallest fitting main-route tested limit (opt-in via
  `CITYPODS_MOMENTS_FIT_SMALLEST=1`); backup routes stay fallback-only and are never
  packing targets. Oversize moments packets above every main-route cap are held as
  `over_input_cap` instead of submitting a doomed job, with a hierarchical
  chapter-split helper ready for the follow-up path.
- **Tokenizer-first learned input limits.** Counted model tokens compare directly
  against route ceilings with the chars/4 ratio only as fallback, and oversize
  reports snapshot the live ceiling context (learned caps, route generations,
  counted-vs-estimated basis) alongside static caps so static-fit-no-live-fit is
  visible. Only no-fit-everywhere failures file trackers; a job accepted on any
  route is ordinary dispatch, not a failure.
- **No-reopen oversize trackers.** An open tracker suppresses duplicates, and new
  events after closure file a dated follow-up tracker instead of reopening.
- **Review findings (CodeRabbit CLI, 2026-12-11).** The oversize report now reuses
  the recovery context's admission-time tokenizer counts (messages plus the
  structured contract and tools) instead of recounting messages alone, so
  `fitting_routes`/`static_fit` describe the request the Worker actually refused.
  Moments recipe identity is input-derived, never catalog-derived: fit-smallest
  selection still drives dispatch, but a catalog cap decrease can no longer strand
  a completed result behind the oversize hold under a new hash. And the
  fit-smallest hold no longer defers packets the tokenizer-first backend would
  admit -- a counted fit on any main route (messages plus the extraction
  contract, mirroring the dispatch payload) reprieves the packet to normal
  admission; the Worker still refuses what truly does not fit.

- **Remedy evidence pack v7: family-aware compact evidence.** Findings now carry
  `family_key`, `family_episode_count`, and `family_label_count` so dated labels split
  across batches report their true recurring size, plus `token_overlap_slugs`
  (joint-meeting candidates) and `no_overlap_slugs` (coarse negative screen).
- **Remedy evidence pack v7: catch-all intent preserved.** Feed entries keep
  `podcast_description`, add `is_catch_all`/`selector_count`, and carry a
  `body_includes` sample instead of dropping one-off history.
- **Remedy evidence pack v7: richer episode signals, smarter batching.** Episode
  evidence carries `duration_seconds`, a description snippet, and video presence from
  gather through compact samples; batches are prioritized so recurring families
  classify before one-offs.
- **Remedy evidence pack v7: tiered reviewer checklist.** The PR summary separates
  must-verify correctness checks from policy judgement, and the accepted/rejected
  report tables share one renderer.

- **Fixed misleading oversize LLM request warnings.** Worker-refused recipes now record an
  output-aware static fit (input plus output budget against each allowed route) instead of a
  bare maximum input window, and oversize reports file one tracker per lane/reason with counts
  and samples instead of one issue per request.

- **MP3 chapter-audio regression guard.** Adds a test proving chaptered MP3
  materialization writes only `embedded_audio` and leaves transcript inputs
  (`transcript_media_hash`, ASR recipe) unchanged, so chapter art never
  triggers re-transcription.

- **No wasted Karpo claims on a day already launched.** The one-launch-per-model-per-UTC-day rule
  was checked only after the Worker had claimed every queued job, so each extra `karpo-tick`
  claimed, bound and released them (rewriting their rows) and ended in an admission error. The
  ledger is now read first, and the tick reports `launched_today` (#2995).

- **LLM dispatch row-efficiency lab.** `evals/llm-dispatch-row-efficiency/` rebuilds the 2026-10-29
  prototype and its unshipped designs, and runs them on synthetic data.

- **Dallas BIA feed (#3208).** Added distinct
  `dallas-tx-building-inspection-advisory-examining-appeals-board` feed for the
  4 observed Building Inspection Advisory recordings (GUIDs 378667, 281329,
  345207, 338548). Maintainer override of the not-to-pursue 5-UID threshold to
  avoid misrouting these rows to the Permit and License Appeal Board feed.

- **Evaluation of the old LLM-tag window.** `judge_eval_cohort.py freeze` also asks each LLM tag
  question on the chapter-start passage production sent before, kept apart in `variants.json` and
  `chapter_start_answers`, so it can be scored against the same human labels (#2995).

- **Chapter titles: whole agenda items (GH#2859, review/62 §14.31).** A chapter's agenda window
  now stops at the next agenda line any chapter of the meeting points at (meetings take items out
  of order), is no longer cut at 12 lines or 1,500 characters (12,000 as a safety bound), and
  covers every item of a multi-item chapter ("Items 55 - 60").


- **Transcript-title eval (review/62 §14.32).** `scripts/eval_chapter_title_transcript.py` and a
  42-chapter set: the model chain titled 41. The tier stays off. The title eval gains
  `--route-max`, which sends the route's output limit as the lane does.

- **Karpo ticks fired by the Worker cron.** `karpo-tick` now runs every two hours from the
  dispatch Worker's cron, with the workflow schedule as a fallback. GitHub ran the old hourly
  schedule about twice a day, so finished jobs waited hours to be reconciled (#2995).

- **LLM tags judged on the right passage.** The tag judge read only the rule tagger's `t`
  timestamp, so an LLM tag's evidence window was centred on its chapter's start instead of the
  quoted words (`start`), often leaving the quote out. Answers already stored are not re-asked
  (#2995).

- **`asr-bench` can score a gold/held-out reference and reports coverage.** `citypods asr-bench`
  gains `--reference-file PATH` (score against a supplied reference/gold text instead of the
  episode's stored provider transcript — required for any gold gate, since a city transcript often
  does not exist) and two new per-row columns: `Cov` (hypothesis words / reference words) and `TS`
  (share of the audio timeline carrying a timed cue). Both are diagnostic-only: no decoding,
  artifact, or pipeline-version change. The columns make a batching comparison show what a WER-only
  table hides — the batched VAD path times more of the meeting while emitting fewer words.
  `--vtt-dir DIR` additionally writes the VTT each run produced (`<model>-b<batch>.vtt`), so a
  later, independent judge can score the exact cue text a config emitted instead of re-running
  the benchmark to recover it.

- **Fresh ASR no longer loops on cross-segment conditioning (`ASR_PIPELINE_VERSION` 3 → 4).**
  The sequential production path never passed `condition_on_previous_text`, so faster-whisper's
  `True` default carried the previous segment's text into the next window's prompt. On one H15
  gold clip (City of Austin Special Joint Sustainability Committee) a single bad segment then
  repeated the prior sentence, ended early, and silently dropped the following ~30 s: **86.7% WER**
  inside the affected window versus **5.6%** with conditioning off. Nothing else recovered it —
  the production prompt and `temperature=0` did not. `asr.transcribe()` now decodes the sequential
  path with `condition_on_previous_text=False`; the batched pipeline already decoded without
  cross-chunk conditioning, so both paths now share that property.
  The trade is measured on audio that does not loop and is small — `d749` 0.0% → 1.1%, `038e`
  8.1% → 12.2%, i.e. 4.6% → 6.1% pooled over those two clips — against 32.9% → 5.9% pooled over
  all three gold clips. A silent 30 s omission is not recoverable downstream, so the predictable
  decode wins.
  **Backfill:** ASR-only and never ahead of untranscribed episodes; see the refresh entry.
  Provider-native and provider-aligned transcripts carry their own version strings and are never
  invalidated.

- **Fresh ASR now gets the meeting's names, and ships with measured decode settings.** The same
  `ASR_PIPELINE_VERSION` 4 bump also changes `asr.transcribe()` to:
  - send the latest prior minutes roster and capitalized agenda terms (no title or body) as
    `hotwords` (at most 200 tokens). `initial_prompt` only reached the first 30 s once
    conditioning was off. The external GPU worker previously sent no prompt at all;
  - run VAD with threshold 0.3 and 20 s padding, which removes long dead air, hold music and
    closed-session hum without cutting speech in testing;
  - set `hallucination_silence_threshold=2.0`;
  - detect language per window (`multilingual=True`), so Spanish is not silently translated.
- **Evidence.** Measured on 109 human-transcribed 30 s windows from 42 sources: WER 4.42% → 4.23%,
  no
  unpunctuated windows (was 10), name recall 89.0% → 91.1%. 35 Spanish windows showed no
  translation. `large-v3`, batched decoding, VAD defaults and longer name lists were rejected.
- **Limits.** Hotwords are skipped for distil models. Agenda and roster text is not part of the
  ASR spec hash.
- **Dependencies.** `faster-whisper` floor raised to 1.2. A public-domain word list
  (`words_web2.txt.gz`, 0.75 MB)
  is bundled to tell names from ordinary words.

- **GPU workers (Modal, Beam, GCP) decode batched, without the names list.** About 2.6x faster at
  equal accuracy on the gold set (4.86% vs 4.75% WER). With names, batched decoding skipped speech,
  so it gets no prompt. Its captions are
  re-split from word timings into sentence-length cues. CPU workers stay sequential with hotwords.
  Set by
  `compute_backends.<name>.tasks.transcript-asr.batch_size`.


- **`gcp-batch` backend for the one-off GCP credit.** Cloud Batch Spot L4, $250 lifetime ledger
  budget (an
  estimate-based stop, not a billing cap; watch billing), with
  `scripts/compute/gcp_batch.py` to set up, build and submit it. Nothing is submitted without
  `--yes`.

- **Older transcripts are replaced after the backlog.** Pull workers (GitHub, Modal, Beam) re-do
  fresh-ASR transcripts from an older `ASR_PIPELINE_VERSION`, newest first, only once they have no
  untranscribed episode of any duration left to claim. `defaults.asr_refresh_stale_transcripts`
  turns it off.
- **A one-off credit can be capped for its lifetime.** `budget.campaign` keeps a backend's spend
  ledger from rolling over monthly, so a $250 cap cannot be spent twice across New Year.


- **GitHub worker names.** The internal GitHub worker, production's transcription path, now passes
  the meeting vocabulary.

- **H15 review challenger now uses production's ASR prompt.** `_generate_asr_challenger_candidate`
  passes the same `asr_initial_prompt(author, body, title)` as the ASR stage instead of `None`, and
  the challenger recipe id includes a short prompt hash so samples with different prompts do not
  share a recipe. Review-only: no `ASR_PIPELINE_VERSION`, artifact, or routing change. Earlier
  unprompted H15 results remain historical evidence, not a like-for-like comparison.

- **H15 samples one clip window instead of the whole meeting.** Each sample's provider-align and
  ASR-challenger candidates are now generated from a single ffmpeg-cut `[clip_start, clip_end]`
  window (widened to whole provider sections) rather than aligning/transcribing the entire episode,
  and candidate word times are remapped onto the served timeline via `time_offset`. The evaluator
  only ever *scored* that window, so whole-episode work spent minutes of CPU per sample on audio no
  metric read and pushed most samples past the 600-second per-sample budget: a 10-sample dispatch
  produced one reviewable issue. `build_sample_manifest` also round-robins across `source_key`
  over a
  recent tail four times the batch width, so one busy feed can no longer fill a whole review batch
  with its own meetings. Review tooling only — no `ASR_PIPELINE_VERSION` or batching change.

- **ASR gold set** (`evals/asr-gold/`): 109 human-transcribed 30 s meeting windows from 42
  sources, 35 Spanish windows, their audio and agenda text, and scripts to score a decode run.

- **Stuck chapter-agenda stop test made deterministic.** Its in-memory discards now take as long
  as real storage calls, so the worker can no longer run several ahead of the stop check.


- **Unused decision-batch identities.** The `decision-producer` and `decision-builder` service
  accounts and the `DECISION_BATCH_PRODUCER_SA` variable; review/59 records the final state
  (#2995).

### Documentation

- **Karpo license and hosting record restored.** The pinned Karpo 9B/12B revisions are
  Apache-2.0, not a Community License; review/59 also regains the hosting and storage-class
  decisions that were committed after #3012 had merged and never reached main (#2995).

- **CLI build summary `held` status.** Handled `CityResult.status == "held"` in
  `citypods/cli.py` (`_run_build`) instead of raising `KeyError: 'held'` during `render`.

### Documentation

- **Karpo close-out documentation.** review/59, review/11, ARCHITECTURE, ROADMAP and the
  decision-batch runbook record the Karpo live state, the 2026-12-07 stall and its fixes, the
  2026-12-17 human-label evaluation, and the 2026-12-10 removal of the GLiDE, probe and
  review/60 cloud resources (#2995).

- **Dead GLiDE and evaluation code removed.** The GLiDE pilot and review/60 evaluation code
  whose cloud jobs and weights no longer exist: the GLiDE streaming and hashed-download loaders,
  the slice deriver, the kernel warm-up job, the probe and evaluation workers, images and CLIs,
  and the `rehearsal`, `prepare`, `launch`, `collect` and `settle-failed` actions of
  `decision-batch.yml` (#2995).


- **Shared manifest helpers renamed.** The manifest helpers the Karpo loader shares moved from
  `judging/glide_stream.py` to `judging/weight_manifest.py`; the decision-batch runbook now
  describes only the Karpo route.
- **Tests name only live models.** Repository tests refer only to the live Karpo 9B/12B FP8
  models: planner tests use a synthetic profile fixture, and tests for other checkpoints are
  gone. The evaluation plumbing (profiles, pins, loaders) is unchanged (#2995).

- **GH#3054 prune manifest sync.** Updated `scripts/prune_duplicate_uids.py` and
  `.github/workflows/prune-duplicate-uids.yml` (via `statesync.publish_manifest_entries` and
  `--sync-manifest`) so `catalog/manifest.json` is refreshed via CAS after pruning, ensuring
  `Build & Deploy`'s `build-state-` cache restores the pruned `episodes.json` files from B2.

- **General Picture-in-Picture (PiP) slide detection** (`citypods/slides.py`, `citypods/stages.py`):
  Pass 1 now detects both full-frame static slides and split-screen/PiP slides in a single
  streamed pass by tracking block-level motion over a 32x18 grid (`160x90` grayscale keyframes)
  and cropping any persistent 16:9 slide region (>= 60% of frame width and height) when motion
  stays outside it. Bumps `SLIDES_PIPELINE_VERSION` to `"2"` (`SLIDES_RECIPE`
  `"2:jpeg-1280x720-pad-q82-v1"`), so already-stored `ep.slides` records are auto-invalidated
  and gradually re-processed within the per-run caps (`max_episodes_per_run`,
  `max_video_gb_per_run`).

- **Build & Deploy Pages timeout fix.** Raised `actions/deploy-pages` `timeout` from the
  10-minute default to ~18 minutes (`1100000` ms) with `error_count: 20` and a 10-second
  post-upload metadata wait in `.github/workflows/deploy.yml`, preventing ~730 MB `syncing_files`
  deployments from aborting at 10 minutes while staying within the 60-minute job timeout.

- Evaluation cohort (#2995): a meeting listed under two sources no longer adds a question twice,
  and Karpo packets drop repeats instead of failing with a duplicate question ID.

- **Locator split packing with tokenizer counts**: `worker_part_tier` and `plan_split` in
  `citypods/chapter_locator_split_stage.py` now read the Worker's counted `token_limit` tier
  (`size_tiers(..., counted=True)`) and shrink split windows when `count_input_tokens` exceeds
  the model's real-token limit, falling back to `input_estimate_limit` when uncountable.
- **Choice & score question sizing**: Added `base_by_type.score: 7` and
  `per_question_by_type.score: 27` for `gemini/gemini-decision-1` in `config/tokenizers.yml`
  (within 0.9% across 1-25 live `score` questions) and unit tests in `tests/test_token_count.py`
  covering `choice` and `score` question token counting across decision and Karpo models.

- `scripts/judge_eval_cohort.py` (#2995): freezes a stratified set of tag and moment yes/no
  questions, asks every anchor and sibling judge all of them, and keeps the answers outside the
  judging ledger, for scoring against human labels.

- **Queued LLM jobs carry real token counts per model.** Producers count each job with the
  tokenizer of every model it may run on (`config/tokenizers.yml`) and the Worker uses those counts
  instead of a learned chars/4 ratio; the chapter tagger packs against each route's `token_limit`.
  Over 1,015 stored calls no provider reported more tokens than counted, where chars/4 was off by
  up to 3.1x. Without a count, behaviour is unchanged; `CITYPODS_TOKEN_COUNT=0` turns it off.
- **Typed-question (decision) models are counted too:** Gemini Decision 1, Perplexity Decider and
  both Karpo models, whose real input is far above chars/4 (Karpo reads each question twice). The
  judge packers size packets by those counts. Over 4,347 Karpo eval requests the count was never
  more than 6 tokens off.

- **LLM producers size packets from the Worker's live limits.** The chapter tagger now reads
  `GET /v2/calibration?model=` and mixes batch sizes in proportion to each size tier's daily calls,
  instead of sizing from static catalog ratios (Nemotron's counted as 1.0 against a measured ~2.1).
  A chapter over the largest limit is split before it is submitted.
- **The chapter-locator split follows the Worker too.** Parts are capped at the overflow model's
  live limit, and a packet the Worker failed `unadmissible` is re-planned as smaller parts (only
  with `CITYPODS_LOCATOR_SPLIT` on, which it is not by default).
- **LLM Dispatch v2 prefers the smallest route class a job fits.** Within the same free and tier
  class, routes about 1.5x apart in input limit are ranked smallest first, then by remaining
  capacity, so large-context calls are kept for large jobs.
- **A request too large to submit now files a warning issue.** The chapter locator (held over-cap),
  tagger (a chapter that cannot be split), judge (an item over its packet limit), remedy, and any
  lane whose recipe the Worker refused as `unadmissible` record the UID, estimated tokens and limit;
  `scripts/oversize_issue.py` files one issue each. Locator splitting stays off: it failed its
  2026-11-30 quality evaluation (more false chapter starts).
- **Nemotron 3.5 Super VL routes state `input_token_ratio: 2.1`** in `provider_limits.yml`, so the
  tagger's fallback when the Worker cannot be read no longer sizes them at 1.0.
- **The chapter tagger sends each transcript once.** A chapter's `transcript_text` repeated the text
  of its `transcript_segments` in the same prompt; it is now left out of the request when it adds
  nothing. Evidence checks still read the full chapter.

- **LLM Dispatch v2 `prompt_cap_estimate` TTL and `backup_models` fallback.** Added a
  `prompt_cap_at` timestamp column to `routes` and `effectivePromptCap()` using
  `LEARNED_CEILING_TTL_MS` (7 days) so learned `err_free_prompt_cap` limits expire and re-test
  instead of pinning routes permanently. Also checked `prompt_cap_estimate` in
  `routeFitsContext()` and threaded `sizingFor` into `modelsForJob()` so `over_prompt_cap`
  refusals unlock declared `backup_models` when primary routes cannot fit the packet.
- **LLM Dispatch v2 Gemini per-minute input quota yields to served evidence.** A single Gemini
  input above `tpm` was refused as `input_over_minute_quota` even when the route had already
  served that size (Gemini 3.5 Flash Lite accepted ~289k against a 250k `tpm`). The limit is now
  `max(tpm, learned input_accepted_max)` (`minuteQuotaInputLimit`), in pacing and in the
  structural oversize check alike, so the two agree: a job pacing refuses forever now fails
  `unadmissible` and is re-planned smaller instead of sitting queued (8 `topic-tags:tagger` jobs
  for ~4.8 days). A later size refusal still sets `input_rejected_min`, and the learned size
  expires after 7 days.
- **Packed route ledgers written before `prompt_cap_at` still parse.** `parsePackedRoutes` reads
  an absent `prompt_cap_at` as `0` (a present value is still validated), so the deploy cannot
  reject the live packed state. Backup activation keeps the size gate on the structural path.

- **GH#3054 stale & duplicate UID pruning.** Added `scripts/prune_duplicate_uids.py` and
  the `prune-duplicate-uids.yml` manual workflow (dry-run by default; `--apply` under
  `record_write_lock` from `main`) to remove mismatched-video duplicates and orphaned
  pre-#3064 duplicate-GUID records where a single live counterpart exists.

- **Embedded-chapter sync audit flagged every slide-art MP3 (GH#3057, GH#2859):** slide art is
  identified by recipe and source slide (`square-neutral-shadow-v1:<file>`), but the audit compared
  that identity with the SHA-256 of the `APIC` bytes, so 51 feeds failed. Recipe-identified art is
  now checked for a JPEG `APIC` and for identical bytes per id; content-hash ids are compared as
  before.

- **GPT-6.1 Sol free routes.** `gpt-6.1-sol-free` returns 404 on both BeatAPI accounts, and the paid
  model will not be used. Both routes and the `remedy:p3` lane entry are removed. The retired
  `legacy-sol-v1` role plan stays so old stored observations still read; production runs
  `flash-deepseek-human-v3`, which never used Sol.

- A Karpo shadow packet whose recipe is blocked by its terminal-failure marker no longer uses up
  the run's shadow allowance. The judge skips it (up to 20 per model per run, counted as
  `shadow_blocked:<model>`) and sends the next packet, so the same blocked packets can no longer
  stall the shadow sample on every run (#2995).

- The Worker's hourly retired-lane-model sweep no longer fails queued Karpo decision-batch jobs
  (admission already exempts them from the `judge:anchor` lane's model list). It had failed every
  Karpo shadow job queued since 2026-12-07, before `karpo-tick` could claim it. A Karpo claim that
  finds no queued job also resets the stale queued count in `/v2/stats` (#2995).

- `decision-batch.yml` action `karpo-inspect` (#2995): calls the read-only
  `/v2/decision-batches:inspect` for both Karpo models with the environment's bridge token and
  prints the results, so a stuck queue can be diagnosed without handling the token locally.


- `errored_submit:<model>:<reason>` now labels the dispatch client's own errors (for example an
  idempotency conflict), not only Worker rejections, with job ids removed (#2995).

- **H15 review ledger split-brain.** The transcript-quality rollup evidence lives in an R2 CAS
  ledger and a B2 mirror, but each read used one exclusively: a sample written by an evaluation run
  with B2 credentials but no R2 credentials was invisible to ingest, so every checked review box
  failed with "sample evidence not found" and the workflow only logged a warning. Reads now union
  both stores and mirror pushes merge instead of overwriting the runner's pulled view (which had
  shrunk the durable mirror to two samples). New `transcript-quality merge-ledger` recovers stranded
  evidence into the CAS ledger, `package-review` refuses to publish a batch from a non-CAS store
  (`--allow-local-ledger` for dev), the sampler skips sample ids from the ledger rather than the
  mirror, and the review resolver can target explicit `review_issues` (closed or previously failed)
  while commenting a hard ingest failure on the issue instead of hiding it in a warning.

- Karpo diagnostics (#2995): judge runs count failed submissions as
  `errored_submit:<model>:<reason>`, using the Worker's rejection reason when the error carries one,
  so a silently rejected shadow packet is visible in the run summary. A manual, bridge-token-only
  `POST /v2/decision-batches:inspect` returns one Karpo model's jobs grouped by state, claim mode
  and terminal reason, the oldest open rows, the stored counters and the current claim. It scans
  the jobs table once and returns no payloads, keys or policies.

- **Unexpected-body remedy PRs are reviewable at a glance.** Each accepted rule's report row now
  carries locally derived evidence (row count, date range, GUIDs) instead of only the model's
  rationale. Edits that put a recent meeting on a dormant, paused or retired feed are flagged as a
  lifecycle impact. Every applied rule is recorded in `tests/data/remedy_routed_labels.jsonl` and
  asserted against the real config. The PR body opens with a status block (rules applied, labels
  still unmatched, the issue stays open until the audit passes) and a reviewer checklist.

- **Unexpected-body remedy PRs are checked against the audit before they open.** After applying
  edits, the remedy re-runs the audit's own matcher on the collected evidence; an accepted label
  that still matches no feed fails verification instead of shipping, and the report states how many
  labels remain for manual review. Labels that are only a respelling of a body accepted in the same
  run (`Task Force` vs `Taskforce`) are now routed to that body's feed rather than left in manual
  review by a different batch.

- **A stale lane can no longer write a legacy record's data over a repaired one.** The lane merge
  now also compares video URLs, so a record with no stored source list is covered.

- **Jobs no longer push record files they did not change.** The remote sync manifest is only
  refreshed by whole-file pushes, so its digests for record files written by the merge push were
  stale (43 of 48 on 2026-12-09) and every later job read them as modified. A pull now records the
  digests of the bytes it downloaded as the baseline for "changed since this pull".

- **Same-day recordings keep their identity.** A reordered or newly inserted session no longer
  swaps UIDs between recordings, which had left some episodes serving another meeting's audio and
  transcript. Records built from a different video are now discarded and rebuilt.

- **Concurrent record writes are serialized.** Each source's record file is now fetched, merged
  and uploaded under a short per-source lock, including from the maintenance scripts, which now
  apply only the fields they changed. Transcripts and other results could previously be
  overwritten seconds after being saved. The lock does not fence a write that stalls past its
  10-minute lifetime. A push that would change nothing is
  skipped without locking or uploading, which also stops piling up identical stored versions.

- **Aggregate feeds no longer reuse a canonical meeting's UID for a different recording (#3054).**
  Per-listing same-day sequencing could give an aggregate-only video the UID of a dedicated feed's
  meeting, so one record overwrote the other, the recording was never published, and its repeated
  re-encodes of the shared meeting's audio could be left unreferenced and reclaimed. The
  aggregate-only recording now gets its own UID.
- **Reclaim watchdog skips rewritten objects (#3054).** A deleted key that storage shows the
  pipeline has since written again no longer raises a data-loss alert. A failed existence check
  still alerts.

- **Consolidated issue-command workflows.** `stale-commands.yml`, `r12-commands.yml`,
  `remedy-commands.yml`, `provider-catalog-commands.yml` and `review-issue-resolve.yml` are
  replaced by one `commands.yml` ("Issue commands"). GitHub starts one run per matching workflow
  for every event, so a single comment used to create five runs, four of them `skipped`; the seven
  days to 2026-12-08 measured 615 `issue_comment` runs with 610 skipped, and two of those
  workflows executed no job at all. One comment is now one run, and each slash-command job still
  runs only for its own prefix. The review jobs are separate from that dispatch: a comment on an
  `agent:weekly-review` issue starts `review-debounce` without matching any prefix, and
  `review-resolve` follows it. Every job keeps its own `if:` gate, job-level `permissions:`
  block and serialisation,
  so the merged file grants no authority the separate files did not have. Per-issue ordering moved
  from the workflow level to the jobs (`stale-command-<n>`, `remedy-command-<n>`); the provider
  catalog writer lock stays at the workflow level. The `/apply` discovery-retry receipt is now
  authenticated against the `catalog-apply` job of an `issue_comment` run, and the reader also
  scans `provider-catalog-commands.yml` so a receipt uploaded before the cutover keeps its
  promised retest (`citypods/provider_catalog/evidence.py`). Deleting the retired files does
  not delete their run
  history; `CONTRIBUTING.md` documents the `gh run delete` prune.

- **Workflow failures now surface as one deduplicated issue, and designed deferrals stop going
  red.** `workflow-health.yml` (daily) reads the Actions API and reports only runs that executed
  and failed, grouped by (workflow, outcome, failing step); `skipped`, `cancelled` and `neutral`
  runs are counted and named but never filed, and the issue closes itself when the window is
  clean -- but never when coverage was incomplete (a create-filtered search caps at 1,000 results,
  so the window is read one day at a time and a capped day keeps the issue open).
  `startup_failure` is called out separately because it has no jobs and no log. In
  `scripts/provider_catalog_commands.py` a designed deferral -- main moved, retry `/apply`, a
  provider pause, a gate that is not met yet -- now exits 78, and only an unexpected crash exits 1,
  so the three deferred `/apply` runs of 2026-12-05 no longer read as breakage. ASR and Audio treat
  an exit 143 as a runner reclaim -- only when the worker logged no stop marker and no traceback --
  instead of a failed shard: per-item completion is persisted, so the next run resumes, and a
  worker that failed on its own still goes red. `tests/test_workflows.py` now fails the build if any
  workflow uses `pull_request_target`, which GitHub blocks by default in public repositories since
  2026-12-02 -- every merged PR had produced a zero-job `startup_failure`.

- **Transcript-window chapter title fallback (GH#2859, review/62 §14.30):** Added
  `citypods/chapter_title_transcript.py` and wired it into `ProviderChapterTitlesStage` and
  `embedded_chapters.title_gate` (`TITLE_SOURCE_TRANSCRIPT = "transcript"`) so chapters left in
  `provider_fallbacks` or `POSITION_ONLY` are titled from their full `[start, end)` transcript
  section, with automatic reopen when ASR backfill populates `transcript_key`. Behind
  `provider_chapter_titles_transcript_fallback_enabled` (default false) until the review/62 §14.30
  eval; jobs pack up to 60,000 transcript characters, and turning the flag off retires pending
  transcript jobs. The `/admin/status` embedded-chapters note now says provider-title fallbacks
  are encoded and counted.

- **Chaptered MP3 backfill never reached already-hosted episodes (GH#2859, review/62 §13.5
  step (e)):** `run_stages` re-checked audio dirtiness without `embedded_chapters_enabled`, so an
  episode whose M4A was already current counted as clean and skipped the MP3 step. Only episodes
  that needed M4A work in the same run got an MP3 (the first production run made 1). The flag is
  now passed, matching the source-level dirty set in `run.py`.

- Re-enabled the Karpo shadow canary (`judging.shadow_anchors`, 2 packets per judge run per model)
  now that the dispatch Worker's `DECISION_BATCH_KARPO_LIVE_ENABLED` secret is set (#2995).

- **Throwaway chaptered-MP3 test feed builder (GH#2859, review/62 §13.5):**
  `scripts/embedded_chapters_test_feed.py` renders a `[TEST]` feed of episodes that already have a
  chaptered MP3, with the production renderer and `embedded_chapters=True`, as a static site for
  podcast-app checks while serving is off. Reads only the selected sources' `episodes.json`.

- **Chaptered MP3 production on, serving off (GH#2859, review/62 §13.5 step (e)):**
  `embedded_chapter_overlays_enabled: true` with `embedded_chapters_per_run: 25`. The audio lane
  now encodes finished episodes, newest first, to 96 kbps mono MP3 with ID3 chapters and slide
  art. `reference_chapter_overlays_enabled` stays unset, so feeds keep serving the M4A.

- Turned the Karpo shadow canary off (`judging.shadow_anchors: {}`): the dispatch Worker's own
  `DECISION_BATCH_KARPO_LIVE_ENABLED` flag is off, so it rejected the shadow packets and failed the
  judge run. Re-enable after the Worker flag is set (#2995).

- Karpo shadow canary (#2995): `judging.shadow_anchors` in `config/site_config.yml` sends up to 2
  first-tier "supported" tag packets per judge run to each of `karpo-9b-fp8` and `karpo-12b-fp8`
  through the real judge, Worker bridge and `karpo-tick` path. Shadow answers are recorded under the
  Karpo model's own identity and never join `judge:anchor` models, so calibration, display and
  escalation are unchanged.

- **Chapter-title source counts on `/admin/status` (GH#2859, review/62 §14.30 item 6):**
  `embedded_chapters.title_gate` records where each chapter's short title came from, and
  `status_counts()["chapter_titles"]` reports per-chapter counts (`llm`, `position_only`,
  `provider_fallback`, `abstained`, `invalid_short`) with fallback and position-only shares over
  finished episodes, so a title-quality regression shows even while episodes still finish.

- **Karpo Run:ai FP8 rollout & cleanup (#2995):** Removed ~130 GiB of unused GCS model copies,
  deployed the Run:ai-enabled `karpo-review59` image and `derived_fp8` manifests to both
  `us-east4` Karpo L4 jobs, verified per-tensor SHA-256 loading on both models, and enabled
  `DECISION_BATCH_KARPO_LIVE_ENABLED`.

- **Square slide art renderer (GH#2859, review/62 §13.7):** Replaced edge-wash/blur fills in
  `citypods/slide_art.py` with the slide's dominant neutral colour plus a subtle raised-card drop
  shadow (`ART_TAG = "sq3"`, `ART_RECIPE = "square-neutral-shadow-v1"`).

- **Transcript-fallback design (GH#2859, review/62 §14.30):** Documented the L2 design for
  titling remaining fallback / position-only chapters from their full `[start, end)` transcript
  section when agenda matching cannot help, with gradual re-opening as transcript backfill lands.

- **MP3 cost and quality plan (GH#2859, review/62 §13.9):** Recorded measured archive
  storage/egress figures for 96 kbps mono CBR `libmp3lame`, the M4A rollback policy, and the
  live production M4A app check (§13.1 item 6: Overcast shows `ffmpeg` M4A chapters; Apple
  Podcasts does not).

- **Raise agenda text safety cap (GH#2859):** Raised `AGENDA_TEXT_MAX_CHARS` and
  `MAX_TEXT_CHARS` from `50_000` / `1_000_000` to `3_000_000` (~3× the longest 951-page packets in
  the catalog), re-extracting only previously truncated/50k-capped agendas while bounding
  `episode_tag_inputs` to `100_000` chars for non-chaptered episodes.

- **Karpo FP8 Run:ai streaming (`citypods.judging.karpo_stream`, #2995):** Added an optional
  `derived_fp8` manifest path that streams pre-quantized FP8 shards via `runai-model-streamer`
  with GCS generation/size preflight and per-tensor SHA-256 verification before GPU copy, and
  pinned `runai-model-streamer` / `runai-model-streamer-gcs` in the `decision-gpu` lane.

- **Chapter titles: the agenda locator finds labelled items (GH#2859, review/62 §14.29).** An
  item number alone on its line ("27.", "S2") now takes the text below it, a heading with no
  sub-items takes its paragraph, and "Item #R1", "Item B.1", "Item A" and Dallas titles with a
  leading item number are matched. Chapters with a usable agenda window: 42 → 4,574 of 10,793
  position-only titles, 757 → 1,264 of 1,968 provider-title fallbacks. A new `LOCATOR_VERSION`
  reopens only those chapters once; accepted titles stay, and the encode gate waits for it.

- **Chapter-title fallback: item labels and cut titles (GH#2859, review/62 §14.28).** A capital
  "A" ending a title ("Item A", "Item IV-A") is an item label, not a cut-off article, so the
  `clipped` check no longer rejects it. Title-casing keeps item labels as written, where the
  fallback had served "Item a" for 600 chapters. A fallback over 45 characters drops its leading
  agenda markers ("2.", "6. B.") and is cut between words, never after "of" or "and".

- **Title Case grounding rule not adopted (GH#2966, review/62 §14.27).** The shadow rule would
  have rescued 198 chapters (0.16% of LLM-titled chapters, against a 1% bar), so it, its shadow
  record and the rolling monitor issue job in `chapter-titles.yml` are removed.


- **Rejected chapter-title answers are kept for every reason.** `failures[cid][i].answer` stores
  the rejected titles, the words the grounding check held against them, whether the chapter had
  agenda text, and a 300-character excerpt, so provider-title fallbacks can be studied. Never
  served.

- Karpo batch reconciliation now uses the Cloud Monitoring cost estimate as is, without the 1.15×
  safety multiplier. The billed `us-east4` GPU, delayed CPU and delayed memory rates matched the
  reconciliation constants on the 2026-12-03..05 billing export ($1.44 gross, $0.00 net after
  credits); the $8 monthly gross cap is the headroom (#2995).

### Documentation

- review/59, review/11, ARCHITECTURE and ROADMAP record the Karpo close-out: canaries passed,
  profiles measured, unattended `karpo-tick`, billing verified; the hosting comparison remains.
  The decision-batch runbook documents the reviewer-free `decision-batch-canary` environment.

- **Remedy feedback runs again on PR close (fix).** GitHub began refusing `pull_request_target` on
  public repositories by default (~2026-12-02), so every PR close made `remedy-feedback.yml` fail
  with `startup_failure` and no decision event was recorded live. The workflow now triggers on
  `pull_request` (`closed`, `reopened`); the job guard (same-repo head, `github-actions[bot]`
  author, remedy marker, human sender) and the `main`-only checkout are unchanged, and
  `signal_from_event` accepts both event names. Remedy PRs opened before this change keep no
  `pull_request` trigger and are recovered by the daily reconciliation. Design note: `review/51`.

- **Unconfirmed media verdicts get their confirming fetch.** The timeline stage's completion marker
  hid an unchanged episode from the silence/availability pass, so a `suspected_empty` meeting sat
  on one silent confirmation indefinitely and never reached `confirmed_empty` (Fort Worth City Plan
  Commission `5e9e1deb`, unrechecked since 2026-11-28). `records.availability_recheck_due` now
  re-dirties the timeline stage and bypasses EDL reuse: one backoff base (1 day) after the last
  check for `suspected_*`, and the flat 30-day cadence for confirmed-dead/partial verdicts.
- **Withheld media no longer files `timeline-chapter-out-of-range`.** Its stale hosted object is out
  of every feed, so the chapter-range check skips it like the other duration checks (GH#795, #2990).

Add post-job Cloud Monitoring usage reconciliation to Karpo finalization (`karpo_execution_usage`
and `finalize_karpo` allocation adjustment with a 15% safety buffer), failing closed to the full
conservative reservation when metrics are unavailable.

Record the 2026-12-05 `us-east4` 128-job `envelope` canary results (`sgp6t` and `cxs6t`) and
promote `karpo-9b-fp8` and `karpo-12b-fp8` `L4_KARPO` profiles to `measured` in
`config/gpu_profiles.json` (live admission remains disabled).

- **Residual work-lease census diagnosed.** Review/11 records the detail-mode census of the two
  static `done`-lease buckets: the 107 `manifest=done, artifact=no` rows are duplicate feed views
  whose objects live under another source prefix, and the 58 `MISSING_FROM_MANIFEST` rows are
  intact history under a source the config no longer produces — neither is a record claiming a
  missing object. The section proposes canonical-source lease keying and a dry-run-first prune of
  terminal leases for unconfigured sources; no pipeline behavior changed.

- **Work-lease census detail mode.** The manual `audit_work_leases.py` audit can restrict detail
  rows to bucket-key fragments (`--only`) and now reports, per retained row, whether the source is
  still configured, whether a record exists, whether the record's own transcript/words keys
  resolve to objects, and every transcript object stored under the uid. Those facts distinguish a
  record claiming a missing object from a census classifier that cannot see a provider-native
  layout or a source the config no longer produces.

- **Provider-catalog `/apply` no longer fails its own validation.** The fresh-lanes retirement test
  read the live state artifact whenever `GITHUB_REPOSITORY` was set, which is always true in the
  workflow, so `reconcile` was never reached. The test now clears that variable.

- **Roster-quality audit (#2782): fewer false "disjoint" rosters, same signal for real ones.** The
  comparison now needs evidence on both sides: a roster is judged (and kept as a baseline) only with
  3+ distinct surnames, so a presider cue ("Cluck") or a junk fragment ("I)") neither condemns nor
  poisons the next roster. A roster that shares nobody with the body's baseline is held out of that
  baseline; a later roster that shares a name with it settles it as turnover (new mayor, election)
  and it stops being reported, while an uncorroborated outlier stays reported and never becomes the
  baseline. A roster holding only absentees is counted with the empty rosters, not as disjoint.
  Replayed over all 224 feeds' archived records: the six feeds in the issue drop to Fort Worth's
  one genuine wrong-text roster plus stale-parser empties, and no feed gains a finding.
- **Minutes roster parser v8 (#2782).** Reads `PRESENT: Chair A. Vice-Chair B. Commissioners: ...`
  (sentence-separated titled members) and a list wrapped between a first and last name, treats a
  bare `Commissioners:` list as present when only the absentees carry a status word, drops
  organisations/offices ("Community Services Department", "Committee Chairman") from names, and no
  longer reads a speaker-card sentence ("... recognized by Mayor Price but was not present") as an
  absent member. **Backfill:** `MINUTES_ROSTER_PARSER_VERSION` 7 -> 8, so cached minutes are
  re-parsed from their stored text artifact over following runs (one object read each, no provider
  fetch or OCR); nothing is deleted. On 224 archived minutes the old and new parsers agree on 220;
  the other four gained completed names or lost junk entries.

- **Provider-catalog `/apply` logs why its validation tests failed.** The public comment names only
  failing test IDs, so a CI-only failure could not be diagnosed. The last 150 lines of the pytest
  output now go to the workflow log (not the comment).

Keep Karpo L4 batch placement in Virginia (`us-east4`) after Iowa (`us-central1`) L4 quota
requests were denied, and clean up duplicate Iowa Karpo models/manifests and one-off `r59-*`
profiling jobs/images.

Move the planned Karpo L4 batch placement to Iowa, with its regional model and batch storage.
Live admission remains disabled pending deployment pins, qualification and cost verification.

- **Finished work stops needing the operator requeue path.** A terminal `done` work lease is now
  only written once the item's transcript **record** push lands and the run's budget is settled
  (`external_worker._settle_claims_done`, after the GH#1019 batch flush, so a killed worker never
  strands a reservation the reaper can no longer see), and `compute reconcile` no
  longer infers `done` from a visible artifact while the reconciled records still queue the item.
  That artifact is a run's write half, and treating it as completion stranded ~1,167 episodes behind
  terminal leases their own queue could never reopen (adoption only runs inside a claimed run).
  Discovery now keeps those candidates, re-claims them (`claim(..., adopt_terminal=True)`) and
  re-runs the cheap adoption path, so the missing record repairs itself. The R2B-02 suppression
  snapshot is now `failed`-only: a `done` settle writes nothing, and entries an older build left
  retire on read and are pruned by their bucket's next write. The audio orphan GC reopens
  settled lease when it deletes the transcript that verdict was inferred from. Backfill: no
  pipeline-version bump and no artifact invalidation — stuck items repair on their next claim
  (adoption where the transcript survives, re-transcription where the GC already removed it).

- **Fort Worth's city-hosted agenda PDFs are unwrapped (#2779).** A viewer redirect that wraps
  a PDF on the city's own `city_website` is now followed. Re-probing on 2026-12-04 showed that
  host serves the PDF to a plain library UA (`200 application/pdf`) while 403ing the project's
  browser UA, so that one hop uses `LIBRARY_USER_AGENT`. Only the city the caller names is
  accepted (`city_website_hosts`: exact host and apex), and a direct city-website URL is still
  refused (review/29).
- **Swagit agenda documents go through the Worker on a denial (#2779).**
  `/videos/{id}/agenda` joins the Worker's accepted path list, and every document fetch uses the
  shared provider-recovery policy, so an agenda URL that gets a Swagit `403` is retried through
  the authenticated Worker instead of being recorded as an unparseable document.
- **Feed-health issues list the documents they name (#2779).** Consolidated issue bodies gain a
  `### Documents` section with each affected feed's per-uid agenda/minutes URLs, carried in the
  hidden state block so a later run keeps them.
- **PrimeGov's compiled documents reach their tenant's storage account (#2779).** A
  `/Public/CompiledDocument` link 302s to `pgwest.blob.core.windows.net/<tenant>/…`, and
  the redirect allowlist now accepts that one hop for the requested tenant's container
  only (verified live 2026-12-04), so Waco's agenda, minutes and packet PDFs are not
  newly refused.
- **A zero-byte agenda settles instead of re-probing forever (#2779).** Austin's stored agenda
  answers `200 application/pdf` with zero bytes; that is now `rejected`/`empty-document` (and the
  OCR probe is skipped) rather than the retryable `ocr-probe-failed`, so the row settles once it
  reproduces under the current pipeline version. A later upload with real bytes changes the
  `document_hash` and starts a fresh assessment (review/29).
- **An audit run without a record store no longer closes issues (#2779).** A state pull that
  restored nothing left the `--city` audit reading no records, and it closed `agenda-quality` with
  "no feed currently fails this check" while those rows were still listed; it now prints
  `SKIP-CLOSE` and leaves the issue for a run that has the records.

- **The terminal-suppression snapshot is routed to the CAS backend, so it actually works.** PR #2984
  wrote and read `work-suppression/<pipeline-version>/bucket-<n>.json` but never registered the
  prefix in `COORDINATION_PREFIXES`, so `RoutingStorage` sent it to B2 — which has no CAS surface.
  Every add and clear failed soft (`backend 'b2' is not cas_capable; get_bytes unavailable`), which
  made the feature inert in production: an operator requeue on 2026-12-04 reopened 529 leases and
  reported `clear_failed: 609` while nothing was ever suppressed. The prefix is now a coordination
  prefix, declared ephemeral/derivable with the rest (a lost bucket costs one refused probe per item
  it held, and that refusal re-suppresses it). Unit tests had handed the ledger a CAS fake directly,
  so a new test asserts the *production* router mapping for a real bucket key rather than trusting
  the constant.

- **Karpo decision batches.** Add explicitly routed, default-off Karpo 9B and 12B Cloud Run
  batch support with durable LLM Job claims, pinned deployments, reconciliation and a shared
  budget fence. Paginated claims and results support up to 256 jobs per execution, subject to
  request, input, runtime and budget bounds. The larger 4-vCPU/16-GiB envelope remains disabled
  for recurring use until measured and qualified.

- **Terminal leases are kept out of the discovery candidate set, so a scan no longer pays for
  finished work.** `work_leases.claim` refuses a `done`/`failed` lease at the current recipe for the
  price of a Class-B GET, but the manifest-derived candidate list still contained those episodes:
  the 2026-12-03 worker report showed 7,647 failed plus 1,167 done leases among 12,214 pending ASR
  entries (`review/r2-class-b-usage-audit-2026-10-18.md` R2B-02). Every worker, every run, probed
  them again. A terminal settle (`release(..., suppress=True)`, the worker failure path, and the
  reaper's inferred completion) now records the item in a derived snapshot at
  `work-suppression/<pipeline-version>/bucket-<n>.json`, and discovery drops those candidates before
  the claim loop — one bounded read of `SUPPRESSION_BUCKET_COUNT` (64) buckets per scan instead of
  one refused probe per finished episode, and the run summary reports `suppressed`.
- **The snapshot is derived and fail-open, never claim authority.** An entry is written only *after*
  a terminal settle succeeds (never for a queued or leased item), it is keyed by pipeline version so
  a recipe bump starts an empty snapshot, an absent/unreadable/corrupt bucket yields the full
  candidate list, and the authoritative GET/CAS before a real claim is unchanged. Suppression can
  therefore only remove probes that would have been refused anyway — it cannot hide claimable work.
- **Reopens and drift stay visible.** `compute requeue-failed-work-leases` (operator recovery)
  deletes the entry when it reopens a lease, so the item is scanned again, and a clear that fails to
  write is reported as `clear_failed` in the summary instead of being swallowed — re-running the
  command is safe and finishes it (the already-`queued` lease's entry is cleared by that path);
  entries also stop suppressing after `SUPPRESSION_TTL_DAYS` (7), and lapsing costs only one refused
  probe because that refusal re-suppresses a still-terminal item.
- **The pre-existing terminal backlog is learned from refused claims, not backfilled by script.**
  A refused same-recipe terminal lease is authoritative evidence that the item is finished, so the
  claim path records it (`suppress_refusals`, on for both worker classes) — the first scan pays
  those probes, every later scan skips them. No census script, no bulk rewrite, and nothing is
  suppressed on a lease that is merely held.
- **No pipeline-version bump and no backfill.** No artifact recipe changed: stored transcripts,
  leases and records are untouched, and nothing is re-transcribed. Existing terminal leases stay
  terminal — reopening them remains the explicit `compute requeue-failed-work-leases` action the
  audit requires not be automatic. The saving builds up over the scans that discover each finished
  item, then holds at one 64-bucket read per scan.
- **Reading the snapshot is a pure read; pruning rides writes.** A scan performs exactly
  `SUPPRESSION_BUCKET_COUNT` bucket GETs — no lease reads, no writes, no repair work — so discovery
  never mutates coordination state. Aged entries are ignored at read time and compacted by the next
  write of their bucket, which keeps the snapshot bounded without a repair sweep.

- **Token-budget monitor names each route's own deadline (GH#2975).** The `slow_calls` row now
  reports the route's `response_timeout_seconds` as its ceiling instead of a hardcoded 720 s, so a
  call aborted on the 780 s OrcaRouter/NVIDIA GLM leg no longer reads as a 720 s overrun (and a
  route without a declared deadline claims none). The report also guards its `/v2/stats` request:
  the Worker truncates the `failure_class` filter at 10 names and one filtered response shares a
  single row window, so the monitor now fails loudly rather than silently dropping a class, and a
  test pins the acted-on classes × routes to the Worker's 1000-row filtered window so
  `provider_response_timeout` cannot crowd the other classes out as the catalog grows.

- **Internal transcribe workers no longer retire their claim budget on lease refusals.**
  A refused probe — a terminal `done`/`failed` lease at the current recipe, or a still-held one —
  used to spend one of the 256 scan-budget units. With a scanned window dense in terminal leases
  (the shape `review/r2-class-b-usage-audit-2026-10-18.md` R2B-02 describes), that exhausted the
  budget before anything was claimed: on 2026-12-03 all three transcribe workers logged
  `scan budget exhausted: attempted=256 candidates=8813 claimed=0 skipped=256` and exited after
  about four minutes of a 290-minute admission window, run after run. `max_scan` now bounds
  *acquired* claims for internal workers, and refusals get a separate bounded allowance
  (`_INTERNAL_SKIP_ALLOWANCE_FACTOR` x the claim budget, default 1,024 probes) that scales with a
  configured `max_scan` and preserves `0` as the documented no-probe setting. External workers
  (Modal/Beam) are unchanged — every attempt still spends a probe — so R2B-01's read-bound
  guarantee holds; the internal per-run envelope rises from ~256 to ~1,280 probes per worker
  (~0.58M R2 Class-B reads/month at five runs/day, three workers), still bounded, versus the
  ~3.88M/month the audit measured before R2B-01. An exhausted refusal allowance is logged
  (`refusal allowance exhausted`) so a still-dense queue stays visible instead of silent.
- **`scanned` is now worker-specific, and the internal budget message says so.** Internal workers
  log `claim budget exhausted: claimed=<n> limit=<cap> candidates=<n> refused=<n>`; external
  workers keep `scan budget exhausted: attempted=<n>`. Nothing branches on `scanned` — its readers
  are the operator summary JSON, the in-loop budget checks, and tests — but `ARCHITECTURE.md` now
  states the difference instead of describing the field as attempts for every worker.
- **`compute requeue-failed-work-leases` accepts a repeatable `--source-key`.** A failed population
  as large as the 2026-12-03 one (7,647 reopenable leases across 12,219 pending items) should be
  reopened in observed stages rather than all at once, per R2B-02; the `reclaim-transcript.yml`
  dispatch now forwards its existing `source_key` input to the requeue operation for the same
  reason. Omitting the flag still means every source is considered, so existing operator runs are
  unchanged.
- **No pipeline-version bump, and no backfill.** This is claim bookkeeping only; no stored
  artifact recipe changed, so nothing is invalidated or re-processed. Existing terminal leases
  remain terminal — reopening them stays an explicit operator action
  (`compute requeue-failed-work-leases`), which the audit's R2B-02 explicitly requires not be
  automatic.

- **Provider catalog rolling issue lifecycle and actionable checkboxes (#2554).** Marked already
  removed `not_entitled` routes as fulfilled in `fulfilled_choices`, stopped rendering checkboxes or
  holding issues open for `testing` candidates awaiting limit measurement, rotated open catalog
  issues after 14 days or 20 comments instead of reopening closed threads, and handed off full run
  state across runs via `provider-catalog-state-<run_id>` workflow artifacts.

- **Token-budget monitor reports deadline aborts (GH#2975).** The monitor now counts
  `provider_response_timeout` — a call aborted at the route's own response deadline, e.g. 720 s —
  as a failure class with lane-named advice, and its `/v2/stats` request fetches that class.
  A `slow_calls` row also prints how many of the lane/route's calls returned no usage, which is
  where those aborts appear in `usage_today`, instead of leaving the 8 slow calls behind #2975
  readable only as latency. `chapter-titles` joins the lanes known to send
  `max_tokens_mode: "route_max"`, so its `output_budget_exhausted` advice says the model reasoned
  to the route's own limit rather than suggesting a fixed budget be raised.

- **Fix chapter-title dotted markers and mechanical grounding false positives** (`GH#2859`):
  - Extend `_STRIP_MARKER` and `locate_expected()` to strip multi-segment dotted outline prefixes
    (`6.1.`, `4.8.`, `3.a.`) without truncating decimals (`10.5`), handle single-line prefixed
    agenda items, and preserve ambiguity between adjacent numbered items.
  - Strip short possessives (`'s` / `’s`) before `_norm()` in `_words()`, and allow two-digit
    year-span end years (`2024-25`, bound to that token span), ordinal quarter phrases (`Q1`-`Q4`),
    and `TxDOT` expansion (`Texas Department of Transportation`) during grounding checks.

- **Bounded merge-push memory footprint on `ubuntu-24.04` runners (Refs #2859).** Fixed late-run
  runner drops where `push_records_merged()` overlapped live `pipeline` and `build_manifest`
  record caches on a 15.6 GiB host while holding 16 concurrent `remote`/`local`/`merged`
  episode dicts in RAM (`_MERGE_PUSH_MAX_WORKERS = 4`, explicit dict release + GC, and cache
  reclaim before finalize). Also skipped no-op record/calendar rewrites and dirty-journal marks
  when serialized contents on disk did not change.

- Un-pause `beatapi_glm_5_3_flash_free` and `beatapi_secondary_glm_5_3_flash_free` and configure
  `reasoning_controls` (`low: {reasoning_effort: low}`) so `zai/glm-5.3-flash` lanes stay under
  BeatAPI's ~125 s edge cutoff (Refs #2859).

- Meter `chapter-titles` `max_dispatches_per_run` on actual Worker requests after bundling
  rather than pre-bundle meeting groups (Refs #2859).

- Fix CF Worker `output_budget_exhausted` retries to record the cut-off route in
  `size_excluded_routes` so sibling larger-output routes are tried instead of repeating the same
  too-small route (Refs #2859).

- **GH#2859 step (e) readiness: MP3 orphan GC, ID3/JSON/TOC sync audit, and `libmp3lame`
  checks.** `scripts/gc_audio.py` now manages `.mp3` chaptered audio artifacts alongside `.m4a`
  (referenced `audio.embedded.key` stays protected in `referenced_audio_keys`). Added
  `audit_episode_sync` (`citypods/embedded_chapters.py`, wired into `citypods/audit.py` and
  `scripts/audit_feeds.py` as `embedded-chapter-sync`) to verify ID3 `CTOC`/`CHAP`/`APIC`
  frames, `<podcast:chapters>` JSON, notes TOC, and stored plan agree (including a distinct
  `APIC`-per-`CHAP` fixture test). Added `libmp3lame` encoder checks to `audio.yml`,
  `audio-runner-image.yml`, and `ci.yml`. Refs #2859.

### Performance
- The chapter-titles lane no longer reads agendas or builds jobs for meetings it cannot send
  once the run's dispatch cap is spent, and reads the next meetings' agendas and pending
  records on a small thread pool instead of one at a time (GH#2859).

- **Generated chapters are published.** `generated_chapters_enabled` is now true (maintainer
  decision, GH#2859): episodes with no provider or served chapters, about 2,000, get the
  locator's generated chapters in their feeds and pages. Published chapter sets are unchanged. The
  frozen validation gate named in the old comment has not passed; set the flag false to return to
  shadow-only.

- Chapter titles and the MP3 encode gate now cover episodes whose chapters we generated or that
  are served-only, not only provider chapters (GH#2859, review/62 §13.8). A generated chapter is
  located in the agenda by the line it was placed on, which finds the right item for 87% of
  chapters against 33% by title. Concat "(Part 1 of 2)" markers are not titled.

- **The `chapter-titles` lane now saves its work mid-run.** It was missing from the lane
  checkpoint set (`tag`, `diarize`, `speaker-identity`, `judge`), so a run killed by GitHub's step
  timeout kept nothing: every run since generation went on ended cancelled or timed out and no
  title was ever stored, while the deferred sweep completed the jobs. The stage now works in
  chunks of 200 meetings, newest first, the run checkpoints between chunks, and once the stop
  signal is up the remaining chunks wait for the next run (GH#2859, review/62 §14.20).

- **Agenda rejections now settle when the bytes do (#2779).** `ambiguous-native-and-ocr` and
  `corrupted-native-text` are deterministic in the document — native text extraction and the OCR
  probe are pure functions of the file — so re-assessing identical content could only reproduce the
  same verdict while the attempt counter climbed forever. After `AGENDA_TERMINAL_ATTEMPTS` (3)
  identical rejections the stored assessment is marked `terminal`, and `AgendaTextStage`
  short-circuits before `assess_agenda_document` whenever the fetched bytes hash to the same
  `document_hash` at the same source URL, skipping the OCR pass and leaving the record (and any
  retained known-good artifact) untouched. `check_agenda_quality` excludes terminal assessments from
  the `agenda-quality` issue — they are still counted as assessed and named in an
  "Excluded: N document(s)" note when the issue fires for other reasons — so a feed whose
  remaining rejections are all settled can close, and the leftover population is a decision
  backlog (accept the native layer, or widen the OCR budget) rather than a retry. Excluded does not
  mean invisible: a report-only `agenda-quality-settled` finding names the settled population on
  every audit run (it is listed in the audit script's `_NON_ISSUE_CHECKS`, so it prints with the
  run's findings and files nothing), and it never ages out of the report the way the
  recency-bounded open-rejection alert does. `placeholder-or-low-quality-html` stays
  non-terminal: a viewer shell can legitimately resolve to a real document on a later fetch. A
  changed document hash or an agenda-quality pipeline version bump reopens the assessment. Design
  note: `review/29` §8.

- **`deferred-audio` files only on a real backlog (#2781).** The project-wide tracker fired whenever
  *any* episode was in materialization backoff, and backoff retries forever, so a single straggler
  kept the consolidated issue open indefinitely even while the backlog was draining. It now requires
  either `DEFERRED_AUDIO_ALERT_THRESHOLD` (5) deferred episodes or at least one episode that has
  exhausted `DEFERRED_AUDIO_STUCK_ATTEMPTS` (8) retries without recovering
  (`count_stuck_deferred`, read from the persisted `audio.attempts`), and the message names the
  stuck count so the case that will not drain on its own is explicit. Transient backoff now stays
  silent and the issue closes as it should.

- **Feed-health issues keep the resolution text they need (#2782).** Consolidated findings were
  truncated to 180 characters except `agenda-quality`, which left `roster-quality` issues with a
  headline and no actionable rows or steps. `_LONG_EXAMPLE_CHECKS` now covers both checks, keeping
  their examples up to `_LONG_MAX_EXAMPLE_CHARS` (500) while every other check keeps the short form.

- **Generated chapters record the plan they belong to (#2783).** A served-only chapter set that a
  planner authored itself (concat's per-segment markers) was left at `chapters_basis = "served"`,
  which `RemapStage`'s write-once path can never revisit and no audit could tell apart from a set
  matching the current audio — so a re-planned timeline silently left markers pointing outside the
  served duration. `TimelineStage` now stamps such a set `served:<plan-signature>@<edl-digest>` at
  the moment the planner that produced it also fixes the timeline, and never re-stamps one a later
  plan left alone, so an older set stays visibly stale. The digest is load-bearing: a re-plan by the
  *same* planner set leaves `Timeline.version` identical, so the signature alone would report a
  stale set as current — the `timeline-chapter-out-of-range` finding compares the stamped digest
  with the episode's current `timeline_digest` and reports the mismatch (`chapters were built for
  timeline 'silence:3+swagit-concat:1@1a2b…', current is '…@9f8e…'`), naming the remedy that
  applies: a generated set is write-once (re-plan and re-materialize), while a set with retained
  source-time originals is a stale projection to recompute from them.
- **One shared stamp helper (#2783).** The stamp format, its parse and the staleness comparison
  live in `citypods.chapters` (`served_chapters_basis_for_current_plan`, `served_chapters_plan`,
  `served_chapters_plan_is_stale`), so `TimelineStage`/`RemapStage` and the audit's
  `timeline-chapter-out-of-range` message cannot drift apart. A stale set with retained source-time
  originals is described as a *stale projection* to recompute — true for a multi-source timeline
  too, where the stored copy is not re-derived from the originals — while only a generated
  served-only set is called write-once.
- **`RemapStage` stamps the same plan identity (#2783).** Its basis was `served:<edl-version>`,
  compared against `Timeline.version` — the planner-set signature — so remappable chapters built
  from an older plan by the same planner set looked current and were never reprojected. The stamp
  is now `served:<edl-version>@<edl-digest>` too, and `_needs_chapter_remap` compares the digest
  when one is present (signature-only stamps written before this change keep the version
  comparison, so they remap only once for the version change they already detected). The
  `_GUIDANCE` text no longer claims a remap will heal a generated set: for a write-once set the
  resolution is to re-plan the timeline and re-materialize.

- **Deferred sweep names a failed enqueue's cause.** `_enqueue_batch_with_retry` now carries the
  underlying exception's type and message into each job's `LLM dispatch v2 enqueue recovery batch
  failed` error instead of a fixed string, so the pre-submit guard that rejected a whole chunk is
  visible in the workflow log. The sweep failed every hourly run from 2026-12-02T23:52 with
  nothing in the log able to name its cause.
- **The deferred sweep registers the `chapter-title-window` contract.** `_register_known_contracts`
  now registers `citypods.chapter_title_window` alongside the other features' structured-output
  contracts, so a pending `chapter-titles` record can be validated in the sweep's own process;
  without it `response_model("chapter-title-window")` raises `unknown structured-output contract`.

- Chapter art for the MP3 chapters: each stored slide becomes square 1400 px art whose top and
  bottom bands continue the slide's own background colour (not a thin header or footer strip), or
  are washed out from the rows beside them for photos and branded slides. Behind
  `embedded_chapter_overlays_enabled` (review/62 §13.7).

- **Purge never-submitted deferred records for one purpose.** `citypods.compute.llm_deferred` gains
  `purge_unsubmitted_deferred`, and `scripts/llm_deferred_sweep.py` a `--purge-purpose <purpose>`
  mode (a dry run unless `--purge-apply` is given), exposed as the `purge_purpose` / `purge_apply`
  inputs of the weekly `llm-deferred-full-prune` workflow so a maintainer can clear one lane from
  the Actions UI. It deletes only that purpose's pending records whose `ref` is a refusal
  (`deferred-<reason>-<recipe>` or `deferred:<recipe>`): nothing at a Worker owns them, and only a
  resubmission of the same recipe could settle them, so a producer that has since changed how it
  builds that work (for example the bundled chapter-title request) can plan it again in its current
  shape instead of the old one. Submitted handles and completed records are never touched; each
  record is reread and compared inside the canonical-write lease (so a producer's newer write wins),
  and its pending index pointers are removed with it. The pass lists the full canonical prefix
  rather than the indexed listing, which hides the exhausted or paused route partitions where a
  refusal sits.
  The mode cannot be combined with `--repair-index` or `--full-prune-only`, and the scheduled run
  never passes it.

- **Bound one chapter-titles run to a day of its reserved work.** `llm_lanes["chapter-titles"]` now
  sets `max_dispatches_per_run: 701`, its own reserved jobs for a day (2,804 reserved write units at
  4 per job). On 2026-12-02 a manual catalogue-wide run planned 6,280 title jobs (42 sources, 10,753
  candidate episodes) in 37 minutes; the queue admitted 1,415 and the other 4,865 were persisted as
  `purpose_queue_full` deferred records, which is the 4,865-record backlog the sweep then could not
  drain. A run now plans at most 701 dispatches and leaves the rest for the next two-hourly run, so
  a backfill proceeds at the lane's own arrival rate instead of a burst that outruns the queue.
  Lane-scoped exception to review/58 §12.1 (no client-side per-pass counter): no other lane sets the
  cap, and the Worker's admission budget remains the only enforcement for them.

- **Enable bundled chapter-title requests** (`provider_chapter_titles_bundle_meetings`): the
  chapter-titles stage now packs several meetings' new title jobs for one model into one request
  instead of one job per meeting, as measured in review/62 §14.21 (4.3x fewer calls on the eval
  set, test rubric 4.747 → 4.787). Only new work is packed; a stored answer is applied as it
  stands, and a bundle of one stays the single-meeting job it was. Prompt, rubric, chain and
  stored-answer formats are unchanged, so nothing re-extracts and no served title changes; the
  4,865 single-meeting deferred records already in the registry are not batched retroactively.

- **A full lane's queue count is cached exactly, not for 30 seconds.** The per-lane queued count
  that enqueue and `ingress-status` take is now remembered under the queue's generation (UTC day,
  today's billed-row tally, total queued counter), the key `stats` already uses. Any enqueue, lease
  or retire moves it and a refused enqueue does not, so refusals cost no reads and an opened slot is
  seen on the very next request. Replaces the 30-second "full" memory and its clear-on-lease.

- **Several meetings in one title request (default off).** `provider_chapter_titles_bundle_meetings`
  packs the new `chapter-titles` jobs of up to 30 chapters from several meetings of one city into a
  single request per model, instead of one job per meeting. On the eval set, GLM 5.3 flash used 8
  calls instead of 35 for 223 chapters: test rubric 4.747 to 4.787, dev 4.777 to 4.723 without the
  count note; dev with the note is not measured (review/62 §14.21). A bundle
  states its chapter count and asks for exactly that many answers; a chapter it leaves out goes to
  the next model like any failed chapter. A queued bundle is followed by its recipe and its stored
  answer is applied to each meeting; a bundle the registry lost is asked again. The eval harness
  takes `--bundle-chapters N`.

- **The chapter-titles stage now runs once per source, not once per episode.** It was an audio-pass
  stage, so each meeting made its own one-job `enqueue` request to the dispatch Worker. Against a
  full queue (2026-12-02) that was thousands of refused requests and about 6M Durable Object row
  reads. `chapter_titles` joins the source-scoped stages (`_SOURCE_STAGE_NAMES`), so a source sends
  one bulk request (up to 1,000 jobs) for all its meetings, and bundling several meetings per job
  (a separate, default-off change) can see more than one meeting. Meetings are still titled newest
  first within a source; the per-run dispatch cap is spent source by source, in source order.

- **A full lane no longer costs a queue count per refused request.** The dispatch Worker counted a
  lane's queued rows (up to its cap) on every enqueue and ingress preflight. A producer sending
  thousands of one-job requests at the full 1,402-job `chapter-titles` queue read ~6M Durable Object
  rows on 2026-12-02, past the free tier's 5M/day. A "full" answer is now remembered for 30 seconds
  and forgotten when any job is leased; "has room" is never cached, so the cap cannot be exceeded.

- **A full lane queue now stops the producer asking.** `purpose_queue_full` joins the purpose-closed
  rejections in the dispatch client: after the first one, later jobs for that lane in the same
  process become deferred handles with no request. Before, `chapter-titles` kept sending one-job
  requests at a full 1,402-job queue (2026-12-02), each costing the Worker a count of the queue.

- **Provider chapter titles are now generated (GH#2859).** `provider_chapter_titles_enabled` is
  on, and the `chapter-titles` workflow runs every two hours, fired by the dispatch Worker with a
  GitHub schedule fallback. Titles are stored but not yet served (review/62 §14.20).


- **Chapter-title grounding monitor (GH#2859).** When the lane rejects an answer only because a
  capitalised word is not in the agenda, it also records, in shadow, whether a Title Case rule
  would accept it. After each run the workflow keeps one GitHub issue with the counts, examples
  and a recommendation on enabling the rule. Served titles do not use it (review/62 §14.20).

- **Provider chapter titles: length per surface, absolute rubric and `titles-v2` eval (GH#2859).**
  review/62 §14 records two lengths: the short title (at most 45 characters; five words is advice
  only) for ID3 chapters, the JSON sidecar and description timestamps, and the standard title for
  the website. New `citypods/chapter_title_rubric.py` scores a served title 0-5 (grounded, specific,
  readable, detailed, fits), with the short title as the primary surface; the eval harness gains
  `--prompt`, `--tag`, `rubric`, `rubric-chain` and `rubric-round`. The `titles-v2` prompt was
  compared with `titles-v1` on the dev split. Particle 1 is no longer free, so the frozen chain and
  the `chapter-titles` lane's `models` are re-frozen as GLM 5.3 flash (`low`) then Nemotron (§14.9);
  `chain` now applies the locator cross-check and takes `--tag`. A short-title ranking round (r3,
  `export-round --judge short`, phone-friendly ranking page) preferred GLM `titles-v2` over GLM
  `titles-v1` 19-7 and showed the rubric does not separate models on the short title (§14.10). A
  draft `titles-v2c` (v2 without the neighbour-matching line) removed v2's one-item shifts on dev
  and gave the best GLM → Nemotron chain (§14.11); Nemotron's prompt makes no difference inside that
  chain (§14.12). To meet the maintainer's no-fallback-over-45-characters requirement, a new
  item-window tier (`citypods/chapter_title_window.py`, harness variant `w`) titles each chapter
  from a deterministic agenda window with a title-only prompt; on dev the four-tier chain gives
  every chapter an LLM title of at most 45 characters with no wrong item (§14.13). A ranking
  round (r4) found the window titles at least as good as GLM v2c's; `score-round` now splits
  head-to-head counts by how different the two titles are (§14.14). The default-off
  `chapter-titles` lane is now window-first: it sends only each chapter's item text and checks the
  titles against it, with no meeting-level stage (§14.15). Four more free models ran the window
  prompt on dev; none beats GLM, and MiniMax M3.1 flash is the measured standby (§14.16).
  None of it is adopted yet. The sealed test run of the window-first chain gave no wrong items
  and an app score of 4.653, with GLM titling 71 of 75 chapters (§14.17). MiniMax M3.1 flash is
  now the lane's third model, after GLM and Nemotron (§14.18). The window check now accepts
  common abbreviations, spelled-out numbers and acronyms the agenda spells out, so GLM titles
  every eval chapter; a chapter every model fails is encoded with the provider's title in
  headline case, cut to 45 characters, instead of keeping the whole episode off MP3 (§14.19).
  Every flag stays default off; nothing deployed.
- **Fixed:** the provider chapter-title evidence check treats typographic dashes (U+2010-U+2014,
  U+2212) as hyphens, so agendas that number items with them no longer fail every model.

- **An OrcaRouter 429 no longer spends the shared 800/day pool on a long `Retry-After` alone.**
  `orcarouter-daily-window` matched `free_rate_limited` plus any wait over 120 s, and `own_rpd`
  raises the route's counter to the whole pool, which blocks every sibling route until the UTC
  reset. On 2026-12-02 one 429 at 09:48Z did that to GLM, DeepSeek V4 Flash and HY3 for the rest
  of the day: `rpd_count 800/800` against 4 requests actually made, six `r6-moments` jobs held,
  and a fresh one-token call answering 200 at 18:04Z. The wait now has to corroborate — it must
  land within 15 minutes of the next 00:00 UTC, or our own share of the pool must be at its limit
  — and the Durable Object vetoes the day outright when its own pool total is below the limit.
  A `free_rate_limited` that fits neither window takes the bounded per-route buffer instead.
- **An OrcaRouter free-tier cap refusal is read as this job's size whatever `Retry-After` it
  carries.** The cap rule required the header's absence, so a cap-shaped 429 with a header fell
  through to the daily rule. It now matches on the `err_free_prompt_cap` reason, size language in
  the message, or an input at/above the route's known ceiling.

- **The token-budget monitor no longer flags reservations on request-rate-only routes.** A
  reservation is only spent from a provider token bucket (`tpm`/`tpd`), so on a route with
  neither, a large or small one changes nothing. The monitor now passes the compiled route
  catalog into its `usage_today` check and skips `reservation_too_small` /
  `reservation_too_large` for those routes, while still reporting slow calls. This clears the
  `judge:sibling` finding on the NVIDIA and OpenRouter Nemotron 3.5 Super legs
  (19,101- and 16,234-token p90 replies against a 2,048-token reservation, all of it reasoning
  output on routes that declare no token quota). `judge:sibling` is unchanged: its jobs are sent
  with `max_tokens_mode: route_max`, so 2,048 is only the scheduling reservation.

- One chapter renderer for MP3 episodes behind `embedded_chapter_overlays_enabled` (default off,
  review/62 §13.5, GH#2859): ID3 chapters in the C4 layout, a titled-only JSON sidecar and an
  agenda-only `H:MM:SS Title` TOC in the episode notes, all from one stored chapter plan.
- Encode gate: an episode is transcoded to MP3 only once every chapter has an LLM short title of
  45 characters or fewer; pending and provider-fallback episodes keep their M4A. Counts are on
  `/admin/status`. A title reset gets one ID3 tag rewrite, no re-encode.


- Audio feed `<enclosure length>` carries the hosted object's recorded byte size instead of `0`.

- Planned chapter embedding uses LLM titles only: an episode is encoded to MP3 only after the
  chapter-titles lane has finished it (review/62 §13.5). Slide art fills from the slide's edges.

- Slide chapter entries are titled `<agenda title> - s<n>` (review/62 §13.4), and episode
  description timestamps list agenda chapters only.

- The LLM dispatch Worker's shared-pool 429 test no longer fails in the first 10 minutes after
  midnight UTC.

- Recorded the slide-entry layout test (review/62 §13.4): agenda chapters now span to the next one,
  with titled slide entries nested inside, so Overcast and Pocket Casts show every slide.

- Recorded the chapter distribution plan (review/62 §13.3): embedded ID3 chapters in the MP3 are
  primary, the JSON sidecar carries titled chapters only, and description timestamps are added.

- Recorded the minimal-JSON podcast-app test (review/62 §13.2): neither Overcast nor Apple Podcasts
  used a JSON-only chapter tag on a plain feed, so embedded ID3 chapters remain the verified path.

- The LLM dispatch Worker's stranded-job tests no longer fail when CI runs between 23:00 and
  24:00 UTC.

- Reference-only chapter title candidates no longer stop mid-phrase: wrapped agenda entries are
  joined, long ones shorten at a clause or word boundary, and a literal `\u0026` is decoded.
- Recorded maintainer labels for the new title rule: 35 of 60 complete, 0 wrong items; deterministic
  titles are closed out in favor of the LLM title lane.

- Record the #1855 reference-title labels (60 candidates: 23 complete, 37 right-item-but-cut-short,
  0 wrong item) and report truncation separately from wrong-item errors in the scorer.

- **Weekly H16 availability-digest workflow.** Removed `.github/workflows/availability-digest.yml`
  and its workflow tests in `tests/test_workflows.py`; empty recordings continue to be
  automatically promoted from `suspected_empty` to `confirmed_empty` by `citypods.availability`.

- Renovate now bumps the `city-request-intake` wrangler pin together with the workflow pins, and
  a test fails if any wrangler pin diverges (the cause of the GH#2900 smoke-job failure).

### Documentation

- review/62 section 13.1 (GH#2859): podcast-app test results and the decision to embed overlay
  chapters and art as MP3 ID3 chapters (art-only frames outside the table of contents), with a
  spec-correct JSON sidecar for the Apple Podcasts directory. review/61 and review/11 updated.

- **Worker `model_routing` overflow expansion.** Implemented `model_routing` expansion in
  `modelsForJob` (`workers/llm-dispatch-v2/src/routes.js`) and included `model_routing` (with
  `index_version: 3`) in `_catalogDigest` so queued `deepseek/deepseek-v4-flash` jobs are
  re-indexed and dispatched to `deepseek/deepseek-v4.1-flash` overflow routes.

- **DeepSeek V4 Flash overflow routing.** Added `deepseek/deepseek-v4-flash` ->
  `deepseek/deepseek-v4.1-flash` to `model_routing` in `config/provider_limits.yml` so pinned
  DeepSeek V4 Flash jobs can overflow to BeatAPI's V4.1 routes when V4 routes are exhausted.
- **Context-limit admission ratio in `routeFitsContext`.** Scaled `input_token_estimate` by
  `admitRatio` (matching `inputSizeRefusal` and `_exceedsEveryLiveCeiling`) instead of the
  conservative TPM `inputRatio`, unblocking MiniMax M3.1 Flash packets between ~551k and ~649k
  estimated tokens that were admitted by `chapter-locator` but stuck on `no_eligible_route`.

- **LLM dispatch v2 `stranded_since` schema upgrade.** Added `column:jobs.stranded_since` to the
  `additiveOnly` upgrade allowlist in `LLMSchedulerDO` so compact/packed production Durable Objects
  add the column in place instead of failing startup with `Compact queue schema not ready`.

- **PR preview no longer rebuilds the static search index.** `preview.yml` now renders with
  `--skip-search`, matching `deploy.yml` and `search.yml`, so a PR keeps the last complete index
  already present in the restored `docs/` instead of re-indexing the whole ~25k-episode catalog on
  every push. That inline build had grown to roughly 10 of the step's 14 minutes; the preview drops
  back to the ~3-minute render it used to be. Index changes are still covered by `search.yml`, which
  builds and checkpoints the index on its own schedule and hands it to `deploy.yml`.

- **Static search index build no longer spends most of its time re-doing the same work.** Four
  costs in `citypods/search.py`/`chapters.py` compounded per record.
  `episode_served_chapters()` computed the full `timeline_digest` of every episode's EDL just to
  ask "is this the identity timeline?" — a `dataclasses.asdict` plus JSON encode over every
  segment, per record. `_city_for_record` re-parsed every candidate feed's body selectors on every
  call. Each record's cache hash was computed twice (current and pre-migration base-URL variants).
  And every source ended with a full gen-2 `gc.collect()`.
  Now the identity check is a cheap predicate (`timeline.is_identity_timeline`, exactly the
  `timeline_digest(...) == ""` test), owning feeds are resolved once per `(body, provider GUID)`
  per source, the legacy hash is computed only when a record's current hash misses, and the
  per-source collection is limited to generations 0-1. Shards also gzip at level 6 instead of 9
  (~2x faster for ~1% larger output).
  Measured on a catalog-sized synthetic corpus (6,367 records / 42 sources, 600-segment EDLs): a
  cold index build dropped from 59.5 s to 25.2 s and a one-shard rebuild from 14.9 s to 13.3 s,
  with peak RSS unchanged (~3.5 GB). Cache identity is unchanged: shard hashes, per-record hashes
  and written shard bytes are byte-identical to the previous code, so no stored index is
  invalidated and no backfill is required.

- Agenda/minutes extraction (#2779): a Google Docs viewer redirect from `<customer>.granicus.com`
  that wraps a PDF on the same customer's `<customer>.legistar1.com` file host is now unwrapped.
  Fort Worth agendas on `fortworthgov.legistar1.com` were stored as the empty viewer shell before.
  No other `legistar1.com` host, and not the city's own website, qualifies. Stage fetches also check
  the unwrapped URL against the city's host allowlist plus that one derived host. A throttled or
  empty viewer-shell response no longer stops the unwrap.
- Minutes roster (#2779): `MINUTES_ROSTER_PARSER_VERSION` moves to 7. Backfill: already-stored
  minutes are re-parsed gradually from their stored `minutes-text` artifact (one object read each,
  no provider fetch or OCR). Episodes whose stored text is a viewer shell or empty, such as Fort
  Worth `MinutesViewer.php` links wrapping `fortworthgov.legistar1.com`, re-fetch the real document
  once.

- **Agenda OCR probe compares like with like (#2779).** The probe's three OCR pages are compared
  with the native text of those pages, not the whole document, so long Crystal Reports agendas that
  repeat a roster per item are no longer withheld as ambiguous. OCR keeps its line breaks, so a scan
  with a sparse text layer can be read by OCR, and Austin's "No action will be taken" quorum notices
  are accepted as short notices.

- **Cross-source audit ignores distinct joint-meeting recordings (#2780).** A joint meeting
  posted once on each body's Swagit view lands one uid in two record stores with different media
  refs, so its audio spec hashes differ by construction and could never converge. The
  `cross-source-audio-divergence` check no longer reports or reconciles those copies; copies that
  share a recording are still compared and repaired as before.

- **Minutes rosters read titled attendance blocks; roster audit stops false "disjoint" (#2782).**
  Parser v6 reads one titled member per line under "members present, to-wit:" (Arlington) or a
  bare "Present" heading (Fort Worth), "Board Members:" headings without a status word (Denton),
  "Mayor Pro Tempore"/"Pro-Tem" titles and an "A." initial, keeps the presider a titled list
  omits, drops "I)"/"|" layout junk, and reads nobody from "A quorum was not present". The
  `roster-quality` check compares surnames, compares each body of a combined feed with itself,
  looks back two years only, and skips joint meetings. Re-simulated on stored minutes, 8 of the
  14 affected feeds clear; the rest hold one or two genuine leftovers each.

### Documentation

- review/62 §13 (GH#2859): after the podcast-app test, the final slice embeds overlay chapter titles
  and chapter images in the audio together with the JSON sidecar, with a single renderer, a
  metadata-rewrite step, GC and backfill plans and an embedded-vs-sidecar sync audit.
  review/61 D3 and review/11 are updated to match.

### Documentation

- review/62: record what is known about embedded versus sidecar chapter titles in podcast apps
  (AntennaPod's merge order is read from source; the other apps still need a device check).
- review/51: close out the P3 production paths (#2280) without a live exercise, with the caveat.

### Documentation

- Folded the backlog issues #2649 (Apple Silicon inference worker, new review/66), #2522 (Ubuntu
  26.04 and FFmpeg upgrade, review/22) and #2247 (model admission, review/51) into the review docs,
  with pointers from the review/11 deferred backlog, so the issues can be closed. #2318 and #1839
  were already recorded there.

- Approved the returned model name `glm-5.3-flash` as a verified alias on the OrcaRouter Flash
  route (`z-ai/glm-5.3-flash-free`), maintainer decision 2026-11-30 (GH#2257). It is scoped to that
  route, is an identity signal only, and leaves FlashX, full GLM and BeatAPI routes unchanged.

- **A daily 429 moments after the day reset no longer spends a shared provider pool for 24 h.**
  `own_rpd` raised the route counter to the pool size and blocked until the next midnight, so one
  OrcaRouter request already in flight when 2026-11-30 rolled (answered at 00:00:00.5 UTC) opened
  the new day at `rpd_count 800/800` after 12 claims and stood down GLM, DeepSeek V4 Flash and HY3
  for the day. A daily 429 inside the first ten minutes of a reset is now treated as the previous
  window's answer: bounded retry, ledger untouched. A later daily 429 still spends the pool.
- **The NVIDIA GLM 5.3 Flash route is reachable.** `nvidia_z_ai_glm_5_3_flash` had no `model_key`,
  so it compiled under `z-ai/glm-5.3-flash` while every lane names `zai/glm-5.3-flash`; the route
  was present, free and unusable. It now compiles under the lane model, giving `judge:adjudicator`
  and `topic-tags:tagger` a third GLM leg, and a test fails any compiled route that no model's
  route list contains. `chapter-titles`, which spelled GLM with the NVIDIA route's key, now names
  the canonical model; it is disabled, and its GLM attempts can reach the other routes (see
  `review/62`). One compiled consequence: the two stood-down BeatAPI GLM routes no longer borrow
  OrcaRouter's `json_object` (a model-level method applies only when every route on that model
  agrees), so they fall back to BeatAPI's provider default `prompt_only`. Both are at `rpd: 0`, so
  nothing live changes; re-verify the method before either is served again.
- **Queued jobs whose lane dropped their model are retired.** 26 `judge:sibling` Gemma jobs dated
  from before 2026-11-13, when the lane removed Gemma; ingress would reject them today, but the
  model still has live catalog routes, so the unroutable sweep left them alone and no claim could
  spend the lane's budget on them. `_reconcileRetiredLaneModels` now fails them
  (`terminal_reason: retired_lane_model`, hourly, one 500-row page) so the producer rebuilds the
  work under Nemotron/Qwen.
- **A job whose every route refuses it is retired after a week instead of waiting forever.** The
  retirement above covers a lane that dropped the job's model; the other way a row was immortal on
  2026-11-30 (the `chapter-locator` rows on `deepseek/deepseek-v4-flash`, OrcaRouter blocked and the
  only BeatAPI leg cooling) is a job whose lane is intact but whose every route is blocked, cooling
  or at its daily cap. Nothing failed it and no producer re-planned it, so it held a lookahead slot
  indefinitely. The claim now fails such a job (`terminal_reason: route_stranded`) once every route
  it fits has refused it for `ROUTE_STRAND_AFTER_SECONDS` (604800, one week; `0` disables). The
  interval is tracked per job (`jobs.stranded_since`) from the first claim that observed the
  refusal and cleared by any claim that can route the job again, so it measures continuous refusal
  rather than queue age: a job that spent a week behind real work and only then saw its routes
  reach the day's cap is left queued, never failed for the backlog. The check reuses the routes
  and gates the claim has already computed, so it reads no extra rows; a model the capacity ranking
  drops entirely (every route at cap) is probed at the head of its queue on an hourly cadence.

- **Retire the stood-down JEV adjudicator from `remedy:p3`.** BeatAPI withdrew free
  `typesafe/jev-1.13` on 2026-11-05 and its only route has been paused (`rpd: 0`) since review/58
  WP3a. A paused route is never paced and `_reconcileUnroutableJobs` deliberately refuses to fail a
  job that merely waits, so every P3 job indexed under it sat `queued` forever. The lane and both P3
  role plans now name `gemini/gemini-decision-1` (route `gemini_decision_1_primary`) for the
  adjudicator slot, through `DecisionBackend`. The slot keeps its `jev` role key so stored
  observations and role-plan fingerprints stay readable; schema-1 observation bindings are frozen to
  the JEV-era route on purpose. P3 stays closed until `config/remedy.yml` admits the new route.
- **Lane consistency now fails on a model with no live route.** `tests/test_llm_lanes.py` no longer
  allow-lists stood-down lane models (`_STOOD_DOWN_LANE_MODELS` is gone): a lane model must resolve
  to at least one route with `rpd != 0`, and the check reads the committed config rather than the
  process-cached registry. This is what kept JEV green while it stranded jobs.
- **Chapter titles retire pending jobs whose model left the lane.** `ProviderChapterTitlesStage`
  drops (and cancels) a stored pending entry pinned to a model no longer in the lane's chain, so the
  episode re-plans that chapter on the current chain instead of waiting forever on a handle the
  Worker only validates at admission. Mirrors the retirement chapter-agenda, chapter-locator and the
  judge lanes already perform.
- **Fix judge test isolation.** `tests/test_judging.py` installs its mechanics lanes through a
  per-test fixture instead of mutating the shared cached registry at import, which lost the patch
  (or leaked it into other modules) whenever `tests/test_llm_lanes.py` cleared the lane cache.

- **`/v2/stats` always reports per-lane pending from the queued rows.** The field used to be
  `null` unless the caller passed `?pending=1` or `?lanes=1`, which made consumers that cannot
  distinguish "not requested" from "nothing queued" fall back to their own hard-coded tables —
  the mechanism review/58 §12.11 recorded for retired lanes, and the same shape as a frozen
  20–30 "pending" floor in the operator widget while the real queue was unchanged. `stats()`
  now counts pending with one grouped read over the partial covering index
  `idx_jobs_queued_purpose` (skipped when the queue is empty, cached 15 s and invalidated by the
  queue counter), and reports `jobs.by_state.queued` from that same row sum so a consumer's
  total equals its lane sum even when the maintained counter has drifted since the last hourly
  recount. Cost is bounded by live queue depth, not retained history; `test/rows-read.test.js`
  pins both halves.

### Documentation

- Chapter-locator time-window split (GH#2651): the live 12-meeting MiniMax evaluation failed the
  review/65 pass bar (validity, non-inferiority, seam recall), so splitting stays disabled and the
  issue is closed as will-not-implement for now. Scored results are kept under
  `evals/chapter-locator/results/2026-11-30-locator-split-eval/` and the code remains merged
  default-off.

- Search result cards show a text "Participating bodies" line for joint meetings
  ([review/63](review/63-joint-meeting-participant-discovery.md), GH#2018, step 5), keeping the
  official label and the existing live result-count announcement. Absent until a ledger row exists.

- Search page body filter matches proven joint-meeting participants
  ([review/63](review/63-joint-meeting-participant-discovery.md), GH#2018, step 4): additive
  union with the document's own label (`docMatchesBody`), one result per UID. No behavior change
  until a ledger row exists.

- **Review/64 PR 5: render AI-extracted resource links, default off (GH#2250).** New
  `feeds.episode_resource_mentions_html` plus a permalink block show verified statute links under
  their own "Referenced in this meeting (AI-extracted; links checked automatically)" heading,
  never in `ep.links` or the official links. Rows are re-checked at render (https, ok/recheck
  only, at most 8, canonical resolver labels). Feed and page hashes include the rows only while
  `resource_links.enabled` is true, so output is byte-identical when the flag is off or empty.

- **Review/64 PR 4: shadow `ResourcesStage` (GH#2250).** New `resources` record block
  (`links`, `recipe_hash`, `sidecar_key`; omitted when empty, so records are byte-identical while
  off), a flag-gated stage that finds statute cites in the transcript, verifies each URL with
  `verify()` and writes a content-addressed ledger sidecar `resources/<recipe>.json` (kept in the
  GC live set). It renders nothing and is only registered when `resource_links.enabled` is true
  (default false); no recipe-hash or pipeline-version change for any existing stage.

- Chapter locator split, enqueue step (default off, `CITYPODS_LOCATOR_SPLIT`): with the switch on,
  a packet above the route cap is planned into time-window parts and each part is submitted as its
  own locator job (own recipe hash, producer slot per new part, time order, never re-sent once
  queued or complete), and the split plan is recorded on the episode as `locator_split`. Completed
  parts are not merged yet. With the switch off the over-cap hold is unchanged; no routing-version
  bump and unsplit recipes are unchanged (Refs #2651).

- Chapter locator split, merge step (default off, `CITYPODS_LOCATOR_SPLIT`): once every part of an
  over-cap packet is complete, each part is validated against its own units and merged by the
  deterministic time-window rules; the merged answer is recorded as a completed result and
  finalized by the existing locator path (same boundary artifact and episode metadata, plus
  `locator_split` with the merge conflicts). An invalid part is discarded and re-sent once, then
  the episode blocks like an unsplit locator. No routing-version bump; splitting is not enabled in
  production (Refs #2651).

- Joint-meeting participant ledger seed status
  ([review/63](review/63-joint-meeting-participant-discovery.md) section 9.1, GH#2018, step 3):
  no rows added because none could be verified without state records or a live provider call;
  candidates and the missing inputs are documented. Docs only.

- Search documents carry proven joint-meeting participants
  ([review/63](review/63-joint-meeting-participant-discovery.md), GH#2018, step 2):
  `participants` and `official_label` from the ledger, manifest `bodies`/`body_coverage` include
  participant bodies, search schema 3 to 4 and cache 4 to 5 (one-time rebuild). No ledger rows yet,
  so no document changes; UIDs, audio, raw records and feed URLs untouched.

- Joint-meeting participant ledger, step 1
  ([review/63](review/63-joint-meeting-participant-discovery.md), GH#2018):
  `citypods/joint_participants.py` schema, loader and validator for append-only
  `config/joint-participants/<source_key>.jsonl` (empty). Inert: no search, index, feed or UID
  change.

- **Review/64 PR 3: resource-link verification gate (GH#2250).** New `citypods/resource_verify.py`:
  `verify()` over an injected single-hop fetcher re-validates every redirect hop (https, public
  IPs, host allowlist), requires a final 200 with an HTML or PDF content type, rejects soft-404s
  that lack the cited section number, and treats network errors as deferred, not failed. Includes
  the ok/recheck/dead lifecycle and the 30-day re-verify rule. Offline tests only; unused.

- Chapter locator split: offline evaluation harness (`scripts/eval_locator_split.py`) with arms
  U/S2/S3/S2-600 request builders, per-part validation and merge, and the review/65 section 8
  scorer and pass bar (recall, seam recall, false anchors, paired bootstrap). Tested on synthetic
  data only; no provider call is made and the live MiniMax evaluation is not run (Refs #2651).
- Turnkey live runner for the split evaluation
  (`evals/chapter-locator/manual-review-v2/run_split_arms.py`): dry run by default, 72 base calls
  with a hard 84-call cap, route pause, resume from saved parts, stop on repeated provider errors,
  committed raw results and scored report. Not run by agents (Refs #2651).

- **Review/64 PR 2: resource-links eval set and scorer (GH#2250).** New `evals/resource-links/`
  (agenda-text units from the committed chapter-agenda main and holdout sets, README, a candidate
  labeling sheet) and `scripts/eval_resource_links.py`. Gold is human-only: until labeled, scores
  report "pending human labels" and claim no precision or recall. No production change.

- Chapter locator: pure time-window split and deterministic merge functions for packets above the
  route cap (`citypods/chapter_locator_split.py`), a read-only packet recount script
  (`scripts/locator_split_recount.py`) and a `split` recipe key for split parts. Default off and
  not used by any stage: no routing-version bump, no recipe hash change for unsplit requests, no
  provider call (GH#2651, review/65; Refs #2651).

- **Review/64 PR 1: Tier 0 resource-link building blocks (GH#2250).** New
  `citypods/resource_links.py` with the URL-free `ResourceMention` contract, verbatim quote
  grounding, regex window finder, closed resolver table (Texas statute, config-only municipal
  code, agenda-packet and numbered instrument), Open Meetings §551.071–.089 denylist and
  commenter-privacy screens. Pure functions, unused by any stage; `resource_links.enabled` is a
  new default-off config flag. No pipeline, recipe-hash or feed change.

- **Expanded Cloudflare Workers AI embedding comparison (#2705).** Evaluated `@cf/baai/bge-m3`,
  `@cf/qwen/qwen3-embedding-0.6b`, and `@cf/baai/bge-{small,base,large}-en-v1.5` alongside
  `@cf/google/embeddinggemma-2` and `gemini-embedding-2` in `evals/embedding-search/`, and
  recorded the model selection recommendation in `review/13-per-meeting-pages-and-search.md` and
  `review/11-technical-design-roadmap.md` (`@cf/google/embeddinggemma-2` primary for 7×–120× fewer
  neurons and 256d `int8` shard fit; `@cf/baai/bge-m3` quality-first runner-up).

- **Joint-meeting participant discovery design (review/63).** Development-ready contract for
  evidence-backed participant memberships, separate from the official label and page ownership,
  with one-result-per-UID search/browse and a derived-index rebuild plan. Docs only; refs #2018.

- Design contract for AI-extracted, verified resource links in episode notes
  ([review/64](review/64-meeting-resource-links.md), GH#2250): deterministic-first extraction,
  grounded mentions, closed resolver set, separate labelled rendering. Docs only; default-off
  rollout plan, no production change.

- **Provider-limit maintenance design (#2264).** review/54 §8.16 maps what the cap re-measurement,
  production-traffic learning and rate sampling already cover, defines tiered spend bounds for the
  remaining burst/refill and provenance gap, and recommends keeping active probing deferred.

### Docs
- Add review/65, a design for splitting chapter-locator packets above the largest route's input
  capacity (time windows, full agenda per part, deterministic merge, split-vs-unsplit pass bar).
  Design only; no code or routing change. Refs #2651.

- **Dispatch DO row writes, #1844 P5 + P6.** An idle cron tick no longer writes the scheduler row:
  recovery checks that find nothing to reap are held in memory and persisted with the next claim,
  reaped lease, reason change or every ten minutes (idle tick 1 -> 0.15 billed rows, ~1,200
  rows/day). `claim.*`, `reason_counts_today`, `empty_count_today` and `recovery` in `/v2/stats`
  are sampled and may lag (`claim.sampled`); nothing in admission reads them. A job that ends
  `failed` is now retired by consumption: after the deferred sweep records its failure marker it
  deletes the job's B2 payload and calls `/v2/jobs:retire-batch` with `{id, state: "failed",
  payload_key}`, which deletes the row only while it is still `failed` with that payload key
  (3.2 -> 1.05 billed rows per failed job; the 38-day `failed` backlog stops growing). Completed
  results and schema correction are unaffected. `bench/rows-written` gains `/failed`.

- **Offline evaluation studies for #2675 and #2705.** Added standalone, cached evaluation harnesses,
  frozen inputs, raw results, and reports under `evals/decision-tagger/` (Perplexity Decider V1.3
  Free and Flash V1.3 Free on OpenRouter: match/beat raw tagger precision at equal recall, but
  fail the >=95% span-recovery gate at 8.6%/14.6% via `/api/alpha/extractions`, so standalone
  adoption is rejected; pre-filter shortlist retains 98–100% gold recall in ~7.7 tags) and
  `evals/embedding-search/` (Workers AI `@cf/google/embeddinggemma-2` vs `gemini-embedding-2` and
  lexical BM25 on 60 chapters / 24 queries: `embeddinggemma-2` scores `0.943`/`0.927` NDCG@10 at
  768/256 dims vs Gemini's `0.560`/`0.342` and BM25's `0.945`, with shard-size and 25k-meeting
  cost projections). No production routes, configs, or schemas changed.

- **Review/62 agenda-grounded provider chapter titles: default-off overlay (GH#2859).** A new
  `chapter-titles` lane (`enrich --lane chapter-titles`, manual-dispatch workflow) writes
  validated agenda-grounded titles into a new lane-owned record block,
  `provider_chapter_titles`.
  - **Per-chapter chain.** Each job is pinned to one model of the chain Particle 1 → Nemotron 3.5
    Super VL (thinking off) → GLM 5.3 flash (low reasoning). A chapter that fails a mechanical
    check, or the new locator item cross-check, is asked again of the next model. It keeps its
    provider title only when all three fail.
  - **Two flags, both off.** Generation is gated by the new `provider_chapter_titles_enabled`.
    Serving reuses `reference_chapter_overlays_enabled`: the standard title goes to the chapters
    JSON and the meeting page, never to audio.
  - **Reasoning settings** are declared on the Nemotron and GLM routes and chosen only by this
    lane. The Kilo Nemotron setting is unverified.
  - **Reservations re-split.** The lane reserves ratio 25 (about 700 jobs/day), so every other
    non-live lane's reservation shrinks by about 15%. With the flag off, nothing is queued.
  - **Unchanged:** audio, pipeline versions and served output.

- **Review/62 agenda-grounded provider chapter titles (design + eval).** A frozen title-eval set
  (`evals/chapter-titles/`: dev split, sealed test split, gold agenda anchors, and an exploratory
  Denton County backup-document supplement) and an offline harness
  (`scripts/eval_chapter_titles.py`). The harness compares five variants across free-tier models,
  with deterministic validators, separate route-failure accounting, checkpointed resumable runs,
  eval-only in-process route overrides (`--route`, `--request-param`, e.g. to turn reasoning
  down) and blind ranking rounds. The frozen design is variant d with a per-chapter fallback chain
  (Particle → Nemotron → GLM); the provider title is kept only when every model fails a chapter.
  It was run once on the sealed test split. No production behavior, route, pipeline version or
  audio changes.

- The feed-health audit's GH#849 served-duration self-heal now writes the top-level
  `served_duration_seconds` as well as the legacy `audio.duration_served`. The top-level field
  wins on read, and lane merges re-derive the legacy field from it. Healing only the legacy field
  was a no-op that the next merge reverted, so a probed `--persist-timeline-integrity` pass never
  cleared a stale value and the no-probe `timeline-duration-mismatch` /
  `timeline-short-coverage` checks re-filed it every day. Denton Public Utilities Board 3ebb6a9a
  hit this: the hosted audio probes at 4006.614 s, matching its EDL, but the record was stuck at
  4009.972 s.

- **Compile-constraints behaviour tests no longer fail off Linux/amd64.** The linux/amd64 target
  gate added to `scripts/compile_constraints.sh` (GLiDE GPU runtime lock, #2846 series) exits before
  the timeout/retry logic, so `tests/test_ci_install_ffmpeg_libs.py`'s two
  `test_compile_constraints_*` cases failed on every macOS/arm64 developer machine while passing in
  CI. They now stub `uname` alongside the other external commands they already stub, so the tests
  stay host-independent instead of only green on the CI runner.

- Prepare default-off reference-only chapter title overlays and an offline main-set labeling
  scorer. Provider chapters remain unchanged; no LLM calls, backfill, or pipeline-version bump.

- **Per-task LLM evaluation coverage inventory (GH#1852).** `evals/coverage.yml` maps every
  `llm_lanes` purpose to a committed evaluation directory or a dated exemption, and
  `tests/test_eval_coverage.py` fails a lane with neither. `review/11` now carries the
  provenance-checked inventory and prioritized gap list: `chapter-agenda` is complete,
  `chapter-locator`, the three `judge:*` roles and `remedy:p3` are partial, and
  `topic-tags:tagger`, `r6-moments` and `interactive-classify` have no set yet. No shared
  runner, new eval set, model call, lane edit or pipeline-version change.

- **Permanent 404 minutes links no longer sit in `minutes-text-backoff` forever (#1727, #2804).**
  `MinutesTextStage` now records `minutes_text_dead_url` (in the existing `minutes_text` record
  block, additive) when a minutes URL answers HTTP 404/410 three times in a row. While
  an episode still points at that URL the stage skips it and counts `minutes-link-dead` as a
  quality state instead of a deferral; a changed URL retries at once. No stage version bump, so
  nothing is re-fetched; UIDs, audio and existing records are untouched. This clears the
  ~971 Addison episodes whose derived `agenda_publish.cfm` minutes links 404.

- Swagit concat planning now measures each cached segment on the decoded clock instead of
  trusting the mp4 header, which can overstate a truncated segment (Austin Parks 2009-11-24:
  header 429.76 s, decoded 51.84 s). Short segments go through the GH#851 partial-source gate.
  No planner version bump: only repair-flagged episodes re-plan.
- A fresh audio-lane re-plan is no longer reverted by a non-audio lane's stale snapshot. Lanes
  that do not own audio already kept remote's audio. They now also keep remote's timeline,
  sources and chapters, so audio and the EDL it was rendered from stay together. Previously the
  moments lane left Dallas Landmark a1de3377 with new audio under its old timeline.

- Record a proposed, unadmitted route-scoped returned-name candidate (`glm-5.3-flash`) and its
  evidence for #2257; the identity gate is unchanged and the name stays held (#2257).

- Provider catalog (#2554): the daily health check no longer erases a candidate's automatic-try
  counter (every model read "try 2 of 4" forever and never spent its budget); a 429 after a
  verified input admission is retried once, not seven times (~45 min/day of identical ~500k-token
  probes that starved other candidates); such a lower bound moves on to the output axis instead of
  re-searching input; Gemini usage totals that only add unitemised thought tokens no longer make a
  correct input admission "inconclusive".

- **Bounded producer pacing so a quota wait no longer parks a runner.** `_run_policy_job_paced` now
  leaves the handle deferred for the sweep after `_PACING_WAIT_BUDGET_SECONDS` (600s) instead of
  sleeping until the lane's multi-hour window ends. The budget is cumulative per lane purpose for
  the whole run -- not per dispatch, which would let several paced calls add up to the same hang,
  and not per backend, which serves several lanes in a combined enrich run. It is scoped to the
  batch producer lanes (`PRODUCER_PURPOSES`); live/interactive lanes stay unbounded, and
  `validate_lane_classification` refuses a newly registered lane that is in neither set, so a new
  lane cannot silently revert to unbounded pacing. On 2026-11-24..28, 21 of 26 workflow failures
  were "The hosted runner lost communication with the server" in the five producer lanes, every one
  at 52-54 minutes against a 14-17 minute normal pass.
- **Per-run pacing summary for verification.** Each LLM-capable build ends with one log line,
  `[llm] pacing summary: <lane> waited=<n>s deferred=<n> ...`, from a run-wide registry keyed by
  lane purpose (a combined enrich run builds a separate backend per lane, so backend-local counters
  would miss the lanes that paced). A healthy run shows its waits and zero deferrals, or a deferral
  at the budget that finishes in minutes instead of the 52-54 minute silence.
- **Hardened dispatch-pause control.** A `ReadTimeout` while re-arming a pause is now reported as a
  contended result (`PauseOutcome.renew_failed`) instead of raising `DispatchPauseError` and failing
  the run; the pause still expires Worker-side, so a lapsed pause is a caveat, not an outage.
- **Beam worker deploy retries its remote build.** Two deploys failed on an Ubuntu mirror hiccup
  inside Beam's build container (`Unable to locate package curl`), not on our code; the deploy now
  retries three times with backoff.
- **Search index workflow pinned to `ubuntu-24.04`.** It was the last long-running job on
  `ubuntu-latest`, which is migrating to 26.04; successful builds take 21-140 minutes, the widest
  window in the repo for a mid-build runner reclaim.

- Timeline repair flags stamped by the feed-health audit (`timeline-replan`,
  `audio-rematerialize`) now make the `timeline` and `audio` stages dirty for the flagged
  episode, so the repair is finally consumed. Previously the stage input fingerprints ignored
  the flag, `run_stages` never passed those episodes to `process`, and the audit re-filed the
  same duration mismatches (GH#2801, GH#2802, GH#2783) every cycle after a repair dispatch.
  The fingerprint gains the repair cohort only for flagged episodes: every other episode
  keeps its fingerprint, so there is no mass invalidation. Backfill story: only the ~45 flagged
  episodes re-plan and re-encode, once per `timeline_repair_cohort`; no pipeline version bump.

- **Search index OOM & runner-loss recovery.** Externalized per-source partial caches from the
  monolithic `.search-cache.json` into `.search-partials/<source>.json` (with automatic migration
  of legacy checkpoints), bounded the in-memory sidecar `artifact_cache` to 64 MiB with per-source
  cleanup, added incremental working checkpoints per completed source, handled `SIGTERM` for
  graceful deferral, and added a 150-minute step timeout to `Build bounded search` in
  `.github/workflows/search.yml` so `Save resumable search checkpoint` always runs.

- Minutes rosters (#2804): titles that a scan split at a stray space ("Council Me mber Johnson",
  "Pr o Tem Gregory", "Ma yor Pro Tem Kamp") are recognised and stripped, "Alternate Member" is
  stripped, and staff acronyms ("ACM", "CIP") and slash-joined offices ("Engineering
  Director/City Engineer") are no longer read as members. On the stored Denton City Council
  minutes this repairs 238 of 248 damaged rosters, which had made real members look disjoint from
  their body's prior meetings. `MINUTES_ROSTER_PARSER_VERSION` is "5", so affected episodes
  re-parse their stored text once, with no re-fetch and no second OCR pass.
  Staff acronyms match only as printed in capitals, so surnames "Cao" and "Pio" survive, and split
  titles are repaired only for the reviewed office spellings, so "Al Derman" is not "Alderman". A
  parenthetical attendance note ("Alice Smith (via phone)") is dropped from the stored name so the
  member matches the registry's bare name.

- Re-arming a dispatch pause now retries a stalled Worker three times, after 2, 5 and 10 s,
  instead of once and at once. A single `ReadTimeout` pair on a pause renewal aborted run
  45550037105 after 15 minutes and discarded its state and evidence. Resume and status keep their
  single immediate retry, and admission and reservation calls still never retry.

- A 429 backoff now stops after three waits when the last session's halved retry was refused too
  (`gemini-4-hydrogen` and `hy4-flash-free` repeated seven sessions on a spent quota), instead of
  walking the whole 30 s to 10 min ladder.
- A canary answered with an unmatched 5xx is reported as a provider server error rather than an
  unrecognized response (`gemini-flash-latest` returns 503 for days).

- **Expose audited tag recovery in Actions.** The terminal-failure maintenance workflow can now
  inventory and reset exhausted tag markers with a fresh retry generation, using production
  coordination credentials. Apply remains restricted to main and dry-run remains the default.

- **Recover exhausted topic tags with actionable failure evidence.** Allow up to 200 suggestions per
  multi-chapter response without changing the tag recipe or invalidating existing results. Terminal
  dispatch markers retain the safe route, model, HTTP status, outcome, class, and attempt count.
  An audited, generation-fenced reset requeues exhausted tag recipes without replaying old failed
  Worker jobs; deploy the producer and Worker before running the reset. Existing stored tag
  artifacts remain valid and are not automatically backfilled.

- Discovery confirms a carried input bound when the provider's count of the re-tested prompt falls
  within the bound's width, not only at or above it. The provider counts an identical prompt a few
  tokens differently per call, so `gemini-flash-lite-latest` spent a whole six-probe session
  re-testing 84,950 and never climbed. A bound is never restored above what a fresh probe admitted.
- A canary that stays inconclusive records its report-safe reason and HTTP status in canary memory,
  so a route such as `gemini-flash-latest` can be diagnosed.

- Input-size probes accept a usage block whose total includes reasoning tokens that
  `completion_tokens` leaves out (Gemini thinking models such as `hydrogen`), which were rejected
  as `total_invalid` so no size was ever recorded.
- The daily plan re-measures an input axis that stalled (every probe failed verification) instead
  of treating its kept lower bound as a finished measurement (`flash-lite`, ~85k).

- The input-size search accepts a model answer wrapped in one markdown code fence when grading
  the sentinels. Gemini `flash-lite` fenced its JSON, so every probe failed verification and the
  search stalled at a stale ~85k lower bound.

- A planned size search now retries its reachability check after spaced waits when the provider
  answers busy (429, 503, timeout), instead of losing the day's session to one overloaded response
  (Gemini `hydrogen` and `flash-latest` were skipped this way).
- A partial input bound left by a search cut short by 429s (`quota_deferred`) is re-measured by the
  daily plan, not treated as a finished input measurement (`flash-lite` kept an ~85k lower bound).

- The input-limit search now paces its probes against the account's per-minute token budget
  (`tpm`), sharing one rolling one-minute ledger per provider account across the run. Probes used
  to drain the budget themselves, so Gemini routes got 429s at every size and stayed unmeasured.

- The input-limit search now starts below the route's per-minute token budget (`tpm`) and steps
  down on a 429 at that size, instead of probing 1M tokens and giving up. `tpm` only seeds and
  guides the search; it never caps a route that admits larger requests. Gemini free-tier routes
  such as `gemini-flash-lite-latest` and `gemini-4-hydrogen` could never be measured before.

- **A re-run of city onboarding or the remedy classifier is no longer stuck on an old failure.**
  The Worker keeps a permanently failed queued job under its recipe hash and replays that failure
  to every later submission, so a retry after a transient cause (a full route) failed again at
  once. The interactive wait now moves on to the next retry recipe hash (bounded), so earlier
  failures cannot block it.

- **`/apply` can now re-check routes on the second Gemini account.** The apply workflow had
  `GEMINI_API_KEY` but not `GEMINI_API_KEY_SECONDARY`, so a re-check of a secondary-account Gemini
  route could not authenticate. The reconcile workflow already had both.

- **LLM budget monitor advice.** Reservation alerts now ask maintainers to check the applicable
  output-counting token quota before tuning, and to preserve route eligibility when increasing a
  reservation. An output above the reservation alone does not establish a TPM constraint.

- **Remedy P3 offline exercise.** Add a synthetic integration test covering publication
  validation, isolated local Git proposal creation, duplicate planning and feedback recovery.
  Fake GitHub and storage keep the exercise offline; production publication and model admission
  remain unchanged and their end-to-end production behavior remains unverified.

- **`/apply` can no longer hang silently until the job timeout.** A run on 2026-11-23 sat in the
  apply step for the whole 120 minutes with nothing logged, because every command ran with its
  output captured and no time limit. Each command now has one (5 minutes, 20 for tests), each
  `gh api` download has 3 minutes with its retries, and the log names each stage. A stalled
  command fails the `/apply` and says so on the issue instead.

- **City onboarding's queued classification may use its fallback models (#2249).** The first live
  run asked for Gemini 3.7 alone, which allows 20 requests a day per account, and waited the full
  ten minutes for capacity. It now lets the Worker choose among 3.7 and its three vetted fallbacks.

- **City onboarding and the remedy classifier queue on one `interactive-classify` lane (#2249).**
  Both called Gemini directly, spending quota the Worker's ledger could not see. They now submit at
  priority 0 and wait for the result in the same run (about a minute per call), through
  `citypods/compute/interactive.py`. The lane is a live lane over the union of their routes (50 of
  the 150 live jobs a day), so the other lanes' reservations shrink by about 1%. A classification
  not finished in time defers to the next run. Limit-measuring searches stay direct.

- **Static search no longer gates or duplicates the Pages deploy.** `deploy.yml` publishes the
  render directly on every `main` push, and a new `search.yml` owns the bounded, resumable index
  build on its own 4-hour cron and `pages-search` concurrency group. A run that spent its whole
  budget indexing used to hold the `pages` slot — and was torn down at its edge — so merges queued
  behind it and the site stopped publishing. Search now stages only its index and asks `deploy.yml`
  to publish; that run overlays the index before rendering, so the publisher always composes the
  newest content with the newest completed index and a search run can never republish a two-hour-old
  site. Every publish resolves the index from the newest successful search run instead of the
  evictable `build-state-` cache, so a cache eviction can't publish a site without search, and the
  search run saves its resumable checkpoint explicitly so a late upload or dispatch failure keeps
  the indexing progress. The search job's ceiling moves from 150 to 180 minutes over the unchanged
  120-minute indexing budget.

- **Queue round trip measured for the #2249 design (review/54 §8.15.G).** The latency probe shows
  a queued job takes about 60 seconds at priority 0 and at priority 1 alike, because the Worker
  claims jobs on a one-minute cron and priority only orders jobs within a tick. One-call callers
  (city onboarding, interactive remedy) fit route A with a registered lane; the provider catalog's
  limit-measuring searches do not, and already coordinate through the dispatch pause.
  The probe's backlog readout now reads `jobs.by_state`.

- **Queue latency probe uses a registered lane and reports why a submission is refused (#2249).**
  The Worker refuses `city-onboarding` jobs as `purpose_not_registered` because that purpose is
  deliberately non-dispatching, so the first probe run measured nothing. The probe now defaults to a
  registered lane (`topic-tags:tagger`, a `purpose` input on the workflow), records the Worker's
  rejection reason, and review/54 §8.15.G notes that queueing onboarding needs a registered lane.

- **LLM queue latency probe (review/54 §8.15.G, #2249).** A manual `LLM queue latency probe`
  workflow submits tiny sequential `city-onboarding` jobs to the v2 Worker queue at priority 0 and
  priority 1, alternating so both see the same backlog, and reports submit time and total time to
  result per priority (plus Worker backlog before and after). It measures whether interactive
  callers could use the priority 0 lane instead of calling a provider directly. It spends a few
  free-tier provider calls.

- **A queued `/apply` is no longer cancelled by unrelated comments, and the reconcile workflow
  gets the second Gemini key.** The provider-catalog commands workflow shared its writer lock
  with every issue and PR comment (and every skipped reconciliation completion) that merely
  started it; GitHub keeps one pending run per concurrency group, so a `/apply` queued behind a
  running reconcile was replaced and cancelled by the next such event, which is what happened to
  the 2026-11-22 apply. Only an authorised `/apply` on the catalog issue and the success of a
  scheduled run on main now take the lock; every other event gets a group of its own. The
  reconcile workflow also passes `GEMINI_API_KEY_SECONDARY`, so the ten Gemini routes on the
  second account are no longer skipped as having no API key.

- Minutes (#2782): a scanned minutes PDF with no text layer is now OCR'd with the agenda lane's
  existing Tesseract engine (`extract_minutes_document`). OCR runs only when the text layer is
  sparse and states no member roll call or votes, so the two sources are never mixed. It keeps
  Tesseract's line breaks so attendance headings parse, runs over at most 120 pages inside one
  deadline sized from the page count, and is discarded when it reports under 85% mean confidence.
  A missing or failed Tesseract is deferred for a later run instead of cached as an empty roster,
  and OCR is not started once the run budget is spent. Stored minutes record their page count and
  how they were obtained, so legacy extracts are re-fetched once, mostly blank scans are caught
  by density, and accepted OCR text is reused on parser upgrades. Denton has 433 scanned minutes,
  none of which had a roster. The minutes stage version moves to 3.

- Minutes rosters (#2782): `parse_roster` now reads prose attendance sentences ("Mayor A called
  the meeting to order... Councilmembers B, C and D were in attendance", "Commissioners in
  attendance: ..."), attendance lines with printed line numbers, "PRESENT IN PERSON/VIRTUALLY"
  headings, names on the line below a heading, and attendance lines that wrap onto a second line.
  Prose is read only around the call to order, staff lists are skipped, a person listed beside a
  staff title is dropped, and a flattened heading table stays empty rather than guess.
- Names that were wrong are now right or dropped: wrapped first names ("Council Members Keely"),
  "Mayor Pro Tern" scan variants, inline "Commissioners:" labels, "Council"/"Jr" fragments and
  repeated attendance blocks. `MINUTES_ROSTER_PARSER_VERSION` is 4 so stored minutes are re-parsed.

- **Concurrent re-measure waits for artifact room instead of skipping routes (review/54 §8.14.G).**
  On the third weekly run 19 axes were skipped as "budget spent" after only 13 sessions: each
  session in flight reserved the worst-case 400 KB of evidence-artifact room, so two running
  sessions left none for a third provider. A route that finds no room only because other sessions
  are still running now waits for one to end; a budget spent for good still skips at once. The
  room kept per session follows the largest session this run has produced, between 100 KB and
  400 KB.

- **Provider catalog history survives a transient network error.** `gh api` reads of workflow
  runs and evidence artifacts retry up to three times (after 5 s and 20 s) on connection resets,
  timeouts and 5xx responses; other errors still fail at once. The 2026-11-22 weekly run lost its
  whole configured-route re-measure to one "connection reset by peer" on an old artifact. The skip
  message now says why the history was unavailable.

- **Weekly re-measure verifies unchecked routes and raises the ceiling (review/54 §8.14.G).** The
  second weekly run re-measured 12 axes and left 76 waiting, 30 of them as "daily quota not
  confirmed": routes with a daily limit that the weekly health pass skipped (a second account's
  route of an already-checked model, or a scarce route checked in the last 28 days). Such a
  route now gets the same one-request health check, through the dispatch ledger, before its
  session, only while the re-measure budget is open and spaced from the provider's last request;
  a scarce route still waits unless its remaining quota is known and covers a search, and that
  quota bounds and shrinks with its sessions.
  The session ceiling goes from 12 to 28. The daily slice is unchanged.

- **Daily slice of configured-route cap re-measurement (review/54 §8.14.G).** The daily
  incremental run re-measures up to six caps in 40 minutes on providers it already visits, for
  routes the day's health check proved. Each session has a hard call cap of 10% of the route's
  daily request limit and of the provider's shared pool, less what the slice already spent that
  day (saved by UTC day, so a repeated run continues from it); where nothing publishes a daily
  limit the provider gets 20 requests. No session starts without enough calls to finish, and a
  gap in the verified history disables the slice for that run. Its evidence counts as history
  for the weekly review, which still makes the offers.

- **Granicus proxy fallback and stderr diagnostics for video slides.** Wire Cloudflare Worker
  media proxy fallback into `SlidesStage` for video probe, detection, and frame capture when
  Granicus returns HTTP 403 Forbidden to GitHub Actions runners. Include redacted stderr in
  subprocess error logs and reset failed attempts on dirty slide records so that previously failed
  episodes are retried. Add `scripts/reset_slides_backoff.py` for targeted state recovery.

- **Concurrent configured-route re-measurement (review/54 §8.14.G).** The weekly run re-measures
  up to three providers at once, each in its own dispatch pause and HTTP session, after the
  provider loop; routes of one provider stay sequential because they share its quota. Starting a
  session is atomic, so the session ceiling and the evidence-artifact guard hold across threads.
  With one worker the re-measure runs inside the first drain as before.

- **More configured-route cap re-measurements per weekly run (review/54 §8.14.G).** The weekly
  run's ceiling was the limit, not its clock: it re-measured 4 of 92 due axes in 97 of 360 minutes.
  The session ceiling goes from 4 to 12, the re-measure window from 1 to 3 hours, and the evidence
  artifact from 16 to 32 sessions, with a stop before the artifact could pass its 2 MiB limit. A
  bracket already measured tightly around the configured cap is re-tested in two calls instead of
  searched again, and a refusal there falls back to the full search. The rolling issue now reports
  session time, provider calls, confirmed brackets and the reasons axes waited.

- Minutes extraction (#2782): Granicus `MinutesViewer.php` links whose Google Docs viewer wraps a
  PDF on a sibling `*.granicus.com` host (Pflugerville serves PDFs from `legistar1.granicus.com`)
  are now unwrapped instead of stored as the viewer shell (`Loading…`). Stored shells are no longer
  re-parsed from cache: `MINUTES_ROSTER_PARSER_VERSION` and the minutes stage version move up, and
  `_stored_minutes_text` returns nothing for a shell, so affected episodes re-fetch the real
  document once. Unwrapping stays limited to the same host or two hosts under `granicus.com`.

- **Legistar auxiliary agendas for Swagit video feeds.** Relaxed `granicus_base` requirement in
  `LegistarProvider` to enable Legistar as an auxiliary agenda/calendar companion for non-Granicus
  video providers (Roadmap R11). Supported extracting Swagit video IDs (`/videos/(\\d+)`) into
  `AgendaRecord.video_guid` for Priority 1 GUID-based joining with Swagit episodes, populated
  clean canonical video URLs, and configured Dallas, TX (`dallas-tx`) to pair its Swagit video
  feeds with its official Legistar calendar.

- **Replace raw invisible Unicode characters with explicit escape sequences.** Converted literal
  zero-width spaces (`\u200b`) in `availability_digest.py`, `test_availability_digest.py`, and
  `check_endpoints.py` to explicit `\u200b` escapes, replaced literal `\uFEFF` in
  `structured_output.js` with explicit `\uFEFF`, and removed an invisible zero-width space in
  `review/05-endpoint-contract-tests.md`. This clears Renovate's hidden Unicode security warning.

- Feed-health audit (#2779): agendas the publisher itself reports as unpublished (Granicus
  "This agenda is not currently published", served for older meetings that never had one) now get
  the `agenda-not-published` reason and no longer count toward the `agenda-quality` finding. Earlier
  assessments are recognised by the page's document hash. On production records this drops the
  issue from 60 feeds and about 2,650 rejected agendas to 13 feeds and 34.

- Feed-health audit (#2280): a consolidated issue whose hidden state block would push the body past
  GitHub's 65,536-character limit now sheds state detail (long examples, then rows) instead of
  failing `createIssue` and turning the whole audit run red. This surfaced once the audit began
  reading canonical state and found a large `agenda-quality` finding.

- **Manual weekly-full provider catalog run.** The reconciliation workflow takes a `weekly_full`
  dispatch input that runs the weekly path by hand from main: new-route discovery and the
  configured-route cap re-measure (review/54 §8.14), with the weekly 360-minute budget and
  discovery evidence retained. It refuses to combine with the due-only, incremental, discovery or
  context-canary modes, and does not take the scheduled rate sample. It spends real provider quota
  and updates the same rolling issue as the scheduled run.

- **Review/48 provider catalog decisions.** Acknowledged recurring inconclusive anomalies
  for BeatAPI secondary catalog timeout and OpenRouter decisions endpoint (Refs #2554).

- Feed-health audit (#2280): `audit.yml` now configures the R2 routing backend. Without it the audit
  restored a stale 425-object B2 manifest with no `sources/` entries, so it ran against empty
  records and reported false `unexpected-body` findings (#1623) and wrong backlog inferences. A
  test keeps every workflow that reads canonical state configured for R2.

- **Review/53 judge clear workflow.** `judge-clear.yml` runs `citypods.judging.clear` from GitHub
  Actions (dry run unless `apply`), in judge.yml's `llm-judge` concurrency group so it never runs
  beside a judge pass. Inputs are the task, the scope (`stale-evidence` or `before` a date), an
  archive name and `apply`.

- **Review/53 judgment clear archives as plain JSONL.** The state sync uploads only `.json` and
  `.jsonl` files, so the first gzip archives were silently left local. `citypods.judging.clear`
  now writes `<source>.jsonl` and, before any record is pushed, reads every uploaded archive back
  from storage and stops if one is missing or differs.

- **Review/53 anchor acceptance check.** `python -m citypods.judging.calibrate --evaluate` scores
  any anchor model (a retired one, a Cloud Run endpoint, a new free route) at the thresholds
  already in `judging.tasks.<task>.thresholds`, over that model's own era (`--anchor-model`,
  `--since`, `--until`). It reports agreement, the false-accept upper bound and whether the
  thresholds are accepted for that model, for validate, gate, grade and choose questions, and
  `--record` stores the result under `evals/judge/acceptance/`. Nothing is fitted or written to
  the site config.

- **Review/53 judgment clear pushes through the merged record push.** `citypods.judging.clear`
  now writes the changed records with `push_records_merged` (the judge lane's protected blocks),
  so a block another lane wrote since the pull is kept, and the archive is uploaded before the
  records change.

- Review/51 P3 daily evidence collection (#2280): `remedy-p3-daily.yml` now passes the Granicus
  and Swagit proxy secrets that the feed audit uses, and `audit_feeds.py
  --unexpected-body-evidence` exits non-zero (after writing the file) when any source is
  unreachable. Previously unreachable providers were dropped silently and every run reported
  "0 findings" without ever seeing a source.

- **Quota-pool design decisions (#2249).** Record the maintainer's answers in review/54 §8.15.G:
  the design is accepted, the interim split will not ship, and interactive callers must finish
  within 10 to 30 minutes per call rather than be strictly synchronous. Correct the design: the v2
  queue already has a priority 0 lane, so routing interactive calls through it is a second route
  next to reserve/settle, and a latency measurement decides between them.

- **Review/53 judge recovery tool and `best` calibration.** `python -m citypods.judging.clear`
  archives and removes stored judgments so the planner asks for them again: by default only rows
  asked of evidence that differs from what the current builder produces (the truncated moment
  window fixed on 2026-11-18), or everything before a date. It is a dry run unless `--apply`,
  refuses to run during a judge workflow run, archives to `state/archive/<name>/`, and restores
  with `--restore`. `choose_due` now treats an anchor winner that changes with the option order
  as contested, and samples the calibration share, even when no sibling answered, so
  `moment:best` can collect adjudicator data.

- **Unified quota authority design (#2249).** Add review/54 §8.15 (L2, design only): the direct
  Python CAS ledger and the v2 Durable Object ledger can spend the same provider allowance
  without seeing each other. It records the code inventory, a read-only mapping step (key
  fingerprints, ledger use, retired-bucket references, per-pool counters), a recommendation to
  make the Durable Object the single authority for shared pools via reserve/settle endpoints, a
  staged migration with seeding and rollback, and the tests that would prove the allowance
  cannot be exceeded. No code, quota or bucket changes.

- **Review/53 PR7 judge calibration report.** `python -m citypods.judging.calibrate --task <task>`
  fits each judged question from the adjudicated set (contested items plus the 3% calibration
  sample, weighted to the population) on Gemini Decision 1 anchor judgments since 2026-11-12. For
  `validate`, it picks the admit/reject pair with the highest agreement whose upper 95% bound on
  the weighted false-accept rate is at most 5%. For `gate`, it picks the anchor flag level that
  misses no adjudicator flag. `grade` and `choose` agreement are reported. Items whose deciding
  sibling quote lies outside the adjudicator's evidence window are excluded and counted.
  `--write` stores the proposal under `judging.tasks.<task>.thresholds`; tasks stay in shadow mode.

- **Chapter locator fallback routing.** Keep the size-selected DeepSeek or MiniMax primary, and
  allow size-eligible alternatives and Kimi K3.1 Pro as Worker backups after repeated failures or
  when all primary routes are excluded, including a content-filter refusal. A 6,144-token admission
  reservation fits Kimi's configured maximum; `route_max` still sends the selected route's own
  output limit. The Kimi long-meeting probe timed out, so its reliability remains unverified.
  Queue accounting now conservatively budgets three model indexes instead of one. No prompt or
  pipeline version changes: completed compatible locator artifacts remain reusable; previously
  pending jobs retain their old policy until they are re-planned or re-enqueued. The changed lane
  fingerprint reopens retry-exhausted locator work, without intentionally invalidating completed
  artifacts.

- **Configured-route cap re-measurement (review/54 §8.14).** The weekly provider-catalog run now
  re-measures due configured free routes' input and output caps inside each provider's drain,
  after new-route discovery (up to 3,600 s and four sessions; the weekly job timeout rises from
  300 to 360 minutes). One session raises a cap. A reduction needs consistent refusals on two
  different days, and the older configured-route calibration now needs the same. `/apply` lists the
  session evidence and files a producer packet-size review issue for each reduced route. The
  scheduled Worker context session, which never ran (#2221), is no longer opened (#2264).

- **Configured-route cap re-measurement design.** Add review/54 §8.14 (L3): the weekly drained
  provider-catalog run re-measures configured free routes' input and output caps with the
  review/48 discovery search. A raise is offered from one session. A reduction needs two sessions
  on different days and files a producer packet-size review issue (#2264). Docs only.

Treat HTTP 200 content-filter refusals as job-specific policy failures. Retry eligible alternatives
without reusing the refusing route, preserve reported token usage, and surface refusals in the
LLM budget monitor. Jobs with no permitted route fail with the existing policy terminal reason.

Fixed misleading unroutable-job monitoring advice: job-specific exclusions and retired routes can
also exhaust eligibility, and one job may contribute to multiple route counters. Inspect the job
and catalog before changing route configuration.

- **Route-bound evaluation identity.** Remedy evaluation and route-level P3 admission share the
  previously approved, physical-route-scoped returned-model alias. Evaluations retain their raw
  replies and report exact, approved-alias, or unknown identity; a name from a different allowed
  route cannot validate the route that answered. Model-bound P3 behavior and admissions are
  unchanged. Unreviewed short names remain held; no media backfill or pipeline version changes.

- **Dispatch row-write attribution.** Concurrent coordinator RPCs now report their own committed
  SQL writes instead of combining them into another call's log. Rollbacks discard their diagnostic
  counts; the persisted daily budget is unchanged. The cause of the historical 6,006-row logging
  gap remains unconfirmed.

- **Video slide chapter images (GH#2707, review/61).** A new `slides` lane
  (`.github/workflows/slides.yml`, every 4 h) streams each meeting's video once through ffmpeg
  `freezedetect` (keyframes only, 320 px gray), captures one frame per static span of 15 s or more,
  filters holding slates, black or blank frames, soft camera shots, recurring frames and
  duplicates, and stores each slide as a content-addressed 1280×720 JPEG at B2
  `slides/<uid>/<hash>.jpg`. The Podcasting 2.0 chapters JSON puts the image on a matching agenda
  chapter or adds a `"toc": false` slide entry, mapped to the served clock at render. Episodes with
  slides but no agenda chapters now get a chapters document. **On by default**: a feed opts out with
  `slides: {enabled: false}`, and site `slides.enabled: false` is the kill switch. Feed-only:
  `feed_content_hash` changes once, so the first deploy re-renders every feed; `audio_spec_hash`
  and the M4A chapters are untouched, so nothing re-encodes. **Backfill:** a new stage at
  version 1 with no prior artifacts, so nothing is invalidated; the archive drains newest-first
  under `max_episodes_per_run: 20` and `max_video_gb_per_run: 40` per run. The orphan GC keeps
  referenced slide keys and manages `slides/*.jpg`.

- **Video slide chapter images design.** Add `review/61` (L3, on by default) for extracting static
  presentation slides from meeting video as timed Podcasting 2.0 chapter images (GH#2707,
  supersedes deferred #26). Docs only; no code or pipeline change.

- **LLM producer fallback.** Run the scheduled fallback when the latest dispatched run failed,
  even if an older dispatch succeeded within the guard window.

- **Provider catalog: added routes leave the list; `/apply` retries a busy re-check.** A route that
  lands on main no longer lingers in the rolling issue with a lone `ignore` box. The `/apply`
  re-check now retries a rate-limited or timed-out route twice (20 s, 60 s) before deferring it,
  and a deferral says what the re-check saw instead of "no current test result".
- **`/apply` adds a rate-limited route on its stored proof.** When the re-check still gets an HTTP
  429 or spent quota after its retries, a stored JSON check from the last 28 days stands (catalog
  values are still re-compared); the PR notes it. A 5xx, timeout, 401/402/403 or 404 still defers.

- **OpenRouter shared free-model quota.** Free-model routes now use one provider-wide 1,000-request
  daily pool, matching the published allowance after a qualifying $10 credit purchase. Individual
  RPD caps were removed from the Gemma, Nemotron, and Perplexity routes. The Perplexity decisions
  route now shares the provider identity while retaining its custom AI Gateway URL through
  route-level endpoint settings.

- **Clear-terminal-failures timeout raised to 120 minutes.** Listing ~35k markers takes ~21 minutes,
  which left a 30-minute job too little time for the locked per-marker deletes.

- **Provider catalog decisions: add / ignore / remove.** The rolling issue now shows each new model
  as one quality line (AA Index vs. our lanes' range, lanes it clears, size, context, free-tier end)
  and one line per provider route (ready/testing/needs you, tested caps), with only `add`/`ignore`
  (or `remove`/`ignore` for paid routes). Lane-assignment, `test again` and `AA match` rows are
  gone; old ticks carry over. The body drops from ~65k to ~10k readable characters.
- **`/apply` opens the PR.** Additions no longer defer on new identities, lane changes or contended
  proofs; routes inherit backup tier from backup-only providers; additions-only applies skip the
  per-provider drain (previously up to 13 minutes each). A pinned BeatAPI route test that failed
  every catalog addition now checks invariants instead.

- **Clear-terminal-failures workflow takes `max_clear`.** The script's 300-marker safety cap can
  now be raised deliberately from the Actions form (used to clear the 389 exhausted locator markers
  left by the 2026-11-10..12 timeout wave).

- **NVIDIA MiniMax ceiling, retired DeepSeek V4.1 route, no NVIDIA TPM.** A 2026-11-19 direct
  probe admitted 1,034,675 prompt tokens on MiniMax M3.1 Flash (HTTP 400 `context_length` above
  1,048,576), so the route's `hard_input_ceiling` is 1,034,675 in a 1,048,576 window. The
  chapter locator's MiniMax overflow cap is now derived from that route (ceiling / input-token
  ratio = 650,738 estimated tokens) instead of the stale 500,000 constant. NVIDIA's
  `deepseek-ai/deepseek-v4.1-flash` returns HTTP 410 (end of life 2026-11-16), so its route is
  removed; V4.1 stays on the two BeatAPI routes. NVIDIA has no token-rate limit, so the provider
  and its routes drop `tpm` and pace on RPM alone; the old 100,000 x 5 reservation gate was
  refusing every large MiniMax job.
- **Upstream capacity refusals retry without limit.** The Worker classifies HTTP 529 "overloaded"
  as `upstream_capacity`, and an `upstream_capacity` failure now requeues without spending the
  job's retry budget (the route cooldown and health ladder pace it). MiniMax reads a bare 429 as
  upstream capacity.

- review/59 and the review/11 rows now state the goal, what shipped, and that review/60's results
  supersede its GLiDE-9B model choice (Karpo 9B FP8 on an L4 is the candidate).

- Maintenance leases held by a GitHub Actions run that GitHub reports as completed are now taken
  over instead of blocking for the 6 h TTL. A runner that dies mid-run (twice on 2026-11-18, in the
  chapter-locator lane) never released its lease, so every later scheduled and dispatched run
  failed with `MaintenanceLeaseBusy`. Any uncertainty still fails closed.

- Moment judging evidence now centres its 400-word cap on the quote when a long provider-aligned
  segment would have cut it off (review/60 found 34 of 60 sampled quotes missing from the passage).
  Evidence is unchanged, digest included, when the quote was already inside the first 400 words.

- Added `torchvision` to the `decision-gpu` lane (locked at 0.29.2) so Qwen3.5-based Karpo models,
  whose image processor imports it, load in the production decision worker image.

- `scripts/derive_karpo_manifest.py` now validates the bucket name before building the request and
  refuses redirects, so its bearer token can only go to `storage.googleapis.com`.

- **Review/60 Phase 4 decision memo (§9).** Karpo 9B FP8 on an L4 is the recommended Perplexity
  fallback, with L4 and RTX routes, step-up points, the models not recommended and why, and the
  firmness caveats (Claude-made chapter gold, holdout-only intervals include zero, estimated not
  billed costs). Docs only; no production behaviour changes.

- **Gemma models are family `gemma`, not `google`** (review/60 section 2, maintainer decision
  2026-11-17). `llm_families` now labels `google/gemma-4-31b-it` and `google/gemma-4-26b-a4b-it`
  `gemma`; Gemini models stay `google`, so no Gemini model can sibling the Gemini Decision anchor.
  Behaviour change: a Gemma-produced entry is now anchored by Gemini Decision 1 (before, by
  Perplexity Decider), a Gemma model is no longer barred as a sibling by the anchor's family
  (neither Gemma is in the dispatched `judge:sibling` lane, so no lane changes), and adjudication
  and the agreement report pair a Gemini anchor reading with a recorded Gemma sibling reading.

Added `review/60`, the evaluation plan for open-weight decision models on Cloud Run: candidate
matrix for the judge lane and multi-question tagging, the Gemma-as-separate-family decision,
phasing, a $20 spend cap, and a local screen for the small models before any cloud integration.

Added `evals/open-weight-decision/`, a frozen evaluation set (240 tag items, 60 moments, 60
chapters) with separate inputs, truth, and production reference, a dev/holdout split, and a test
that keeps labels out of the inputs. Records the provenance of every label (human or Claude).

- Add the review/60 Phase 3 evaluation harness and its first results. Request builders read only
  the frozen `manifest.json`; scoring gives accuracy against gold (tag strata re-weighted to the
  production mix), ECE, Brier, agreement with Perplexity, invalid rate and paired cluster-
  bootstrap intervals. Includes an OpenRouter and Gemini decision runner, a cloud worker for Karpo
  (9B, 12B, 31B; FP8 and BF16, chapters grouped and one question per request) and GLiDE 9B,
  elephant-1 (through the Phase 1 adapters), a list-rate cost script, and dated
  results for dev and holdout under `evals/open-weight-decision/results/`.

- Add a model-neutral torch sink for the authenticated streaming loader (`TorchSink`,
  `CollectSink`) with FP8 quantize-on-complete, and `load_karpo`, a streaming loader for Karpo
  decision models (Gemma 4 12B and 31B, Qwen3.5 4B and 9B), plus `load_hf_backbone` for the
  weights of Copernicus-31B and elephant-1. Revisions are pinned with their exact weight sizes.
  Weights go straight to the GPU through verified slices and are quantized one tensor at a time,
  so Karpo 12B fits an L4 without loading BF16 first and without a 24 GB host copy. On an L4 the
  12B loads in 103 s at 313 MB/s with 1.55 GiB of host RAM (8 MiB slices) and in 80 s at
  408 MB/s with 1.76 GiB (32 MiB slices), with a 12.8 GiB GPU peak (Phase 0: about 250 s and
  24 GB of host RAM). The 9B loads in 92 s (FP8) or 69 s (BF16), the 4B in 56 s, and on an RTX
  PRO 6000 the 31B loads in 236 s as FP8 (31 GiB) and 173 s as BF16 (58 GiB), each with under
  2 GiB of host RAM. In each tested configuration every streamed tensor matched, byte for byte,
  the same model loaded through its own path at the same precision (for FP8 that is Karpo's
  quantizer applied after a BF16 load; for 12B the Phase 0 layer-wise path); answer parity is
  reported separately. Adds a manifest derivation script, a cloud probe and calibration profiles.
- Add a decision adapter for elephant-1 (OneJev `qev` and the checkpoint's own engine and
  readout) in `citypods.judging.open_weight_runtimes`. It streams the weights through the loader,
  checks the pinned author sources by SHA-256 before importing them, and answers with the Karpo
  adapter's call.
  Answers equal the authors' own loading path on 60 sample questions (RTX; on an L4 elephant-1
  keeps its embedding table and head in host memory, computes the head in float32 and chunks
  the MLPs, mean difference 0.001). elephant-1 does not fit an L4 as authored (22.4 GiB peak);
  with those options a 32,400-token state with 50 questions (39,795 tokens) ran at a 20.6 GiB
  peak. Adds the image recipe and parity job, and measured calibration rows for both models.

- Remove the baked-in GCP project identifiers: the evaluation image's `BASE_IMAGE` build argument
  and the `CITYPODS_MODEL_BUCKET` variable (probe job and `download_glide_weights.py`) are now
  required, with no project, number or registry defaults.

- Add a manual deferred decision pilot for frozen tag and moment questions. The offline rehearsal
  exercises the GLiDE worker and collection contract. Cloud launch starts disabled and supports
  a three-attempt canary comparing regular and delayed Cloud Run Jobs. The worker uses a separate
  pinned Linux GPU dependency lane with the GLiDE-9B CUDA 13.0 runtime.
- Add an experimental, opt-in authenticated streaming loader for GLiDE with a reusable
  model-neutral safetensors package, bounded range reads and trusted generation-pinned manifests.
  The existing local model path remains the default; one L4 canary passed structural validation,
  and an RTX PRO 6000 canary also passed structural validation; quality qualification remains
  pending.
- Add inference diagnostics to the decision-batch worker: a prompt-length distribution, per-forward
  timings, kernel-version and Triton-cache counters in the completion telemetry, an abort when
  the gated-delta-rule kernels fall back to PyTorch, and an opt-in warm-repeat probe.
- Add a reusable GPU launcher (`citypods/gpu_launch`). A planner picks the cheapest GPU class
  that fits a model and token volume from measured calibrations, and sizes the timeout and the
  ledger reservation from the p90 load time. `plan_and_launch` seals the choice into the manifest
  and starts the fixed Cloud Run job with a per-execution timeout. Committed fla autotune configs
  applied by the worker cut inference from 88 to 37 s on an L4 and from 38 to 10 s on an RTX PRO
  6000. An optional hash-pinned kernel cache archive and `scripts/gpu_launch.py` (plan, launch,
  collect, calibrate) complete it. Calibrations for eight models are recorded with their evidence
  in `evals/gpu-profiles/`.

Agenda text fetching now unwraps Granicus `AgendaViewer.php` redirects to the Google Docs viewer
(fetching the same-origin document it wraps) and recognises a PDF by its `%PDF-` signature when the
content type and URL do not say so, so those agendas are no longer rejected as
placeholder-or-low-quality-html.

Chapter-agenda run logs now print the blocked-episode reasons (no agenda link, document rejected
for a reason, fetch failed, not yet fetched, extraction retries exhausted) in the stage `quality:`
line, instead of only in the run event's `llm_work` snapshot.

Make the manual terminal-failure clearing workflow safe to use on every LLM lane (tag, agenda,
locator, moments). Every run now prints the matching markers grouped by cause;
`--last-error-contains` (workflow input `last_error_contains`) clears only a cause a shipped fix
addresses; each cleared marker is archived under `state/llm_failure_marker_audits/<date>/` first,
under the record lock; and `--apply` refuses more than `--max-clear` (default 300) markers. The
workflow runs on `ubuntu-24.04`.

Chapter locator: when a response puts two agenda items on one transcript unit, keep the anchors
that did not collide instead of failing the whole episode. The colliding items are left out (the
model's confidence is not used to choose between them) and recorded in the boundary artifact's
`diagnostics.unit_conflicts`. If every anchor collides, the episode gets one repair retry with a
hint naming the unit. Previously only same-start collisions were repaired, so duplicate-unit
failures were retried blind until the terminal retry gate refused the recipe.

Chapter agenda: when most items in an extraction fail source verification (quote not in the cited
lines, line range outside the agenda), retry once with a message that names the failure classes
and the real line bounds, then stop (`retry_exhausted`) instead of re-rolling the same request
every run. The retry carries its hint in the recipe, so it is a new lineage and is not blocked by
the failed recipe's terminal-failure marker. The census now counts episodes blocked on agenda text
by reason (`no-agenda-link`, `agenda-rejected-<reason>`, `agenda-fetch-failed`,
`agenda-not-yet-fetched`) so the ~6,100 blocked episodes can be sized. No recipe changes for
episodes that do not fail.

Make the LLM work census agree with the stages it counts. Tags: an episode tagged under a
previous or pooled lane model (including the retired Gemini 3.1 Flash Lite primary) is current, so
~10,800 episodes stop reading `ready` while the stage never visits them (owner decision, GH#2686).
Judge: `ready` now means `judge_episode_dirty`, not "has candidates", and an episode without a
transcript is `blocked`. No jobs are submitted or re-queued by this change.

- **Dispatch v2 Gemini oversize 429 and prohibited content 400 routing.** Classified Gemini 429
  responses with `input_token_count` or `inputtokensperminute` whose scaled input estimate meets
  or exceeds the route ceiling or TPM as `route_input_limit` (`gemini-input-quota-oversize`).
  This populates `routes.input_rejected_min` and excludes the route for that job so sibling routes
  serve it rather than repeatedly retrying.
- **Content policy violation handling.** Classified HTTP 400 responses reporting Generative AI
  Prohibited Use policy violations (`PROHIBITED_CONTENT`) as `content_policy_violation`, excluding
  the failing route for that job and requeuing it without modifying route ceilings or standing
  down the route. When all primary routes are excluded, declared backup models are activated.

Submit collected tag jobs to the dispatch Worker as soon as 100 have gathered or the oldest has
waited 30 seconds, instead of only at the state checkpoint (minutes apart) and the end of the run.
Pin the LLM producer and sweep workflows to `ubuntu-24.04`: long tag and moments runs on runner
image `ubuntu26/20261111.82` repeatedly lost runner communication and their unsent jobs.

Add a guarded manual repair for 123 audited tagger retry markers that counted the same failed
Worker job repeatedly. Originals are archived, and each corrected marker retains the failed job ID.

Add a manual, audited repair for twelve tagger recipes exhausted by input TPM refusals before
quota recovery was deployed. Original markers are archived before being converted to quota fences.

Tagger jobs now rotate among their eligible routes after an input TPM refusal without spending
their normal retry budget. When all routes refuse, the tagger tries at most two smaller
generations and reports a distinct quota block if they cannot proceed. Existing completed work
is not invalidated.

- **`/v2/stats` no longer reports stood-down, deleted or paused routes as live** (review/58
  §12.14).
  `claim.last_empty_diagnostics` (and `claim.last_diagnostics` under `?detail=1`) keeps only the
  scan cursors and per-route diagnostics of models and routes that can be scheduled; a cursor for
  `typesafe/jev-1.13` from 2026-11-11 was stored and reported on every claim because its only
  route is `rpd: 0` and nothing ever clears it. The claim also drops such a cursor from its own
  state, so it is not persisted again. `model_aliases` omits a stood-down route's own names and
  any declared alias whose model has no route left. `routes.all[].rpd_count` is 0 when the
  ledger's day key is not the route's current day, as the pacing code already treats it.

- **Recover tagger work after failed dispatches.** Give each permitted terminal retry a stable new
  idempotency generation, and count a failed Worker job only once. Queue indexes now retain models
  whose context fits even when their static input ceiling does not; live admission remains the
  authority, and a bounded catalog reconciliation revisits existing queued indexes. Oversized
  chapter inputs split before deferral, and new terminal failures retain a safe failure class.
  Existing exhausted markers require a separately verified repair; no completed artifacts are
  invalidated. Tag batch sizing now treats Gemini TPM as input-only instead of charging the output
  reservation against that input limit. A 2026-11-15 Gemini 3.5 Flash Lite probe returned input-TPM
  429s at 400,011 and 230,011 provider-counted tokens, capacity 503s at 200,011 and 150,011, and
  success at 100,011. It did not
  establish an exact usable limit and leaves the configured ceiling unchanged.

- GLM 5.3 Flash on OrcaRouter now runs `judge:adjudicator` at `reasoning_effort: low`. On a
  10-request sample it cut reasoning from a median 27.6k to 1.7k tokens and the call from 411 s
  to 37 s, with 87.5% verdict agreement against the default (production against the default:
  88%). It leans lenient: 16 flips to "supported" against 4 the other way (#2689).
- `chapter-agenda` now runs Nemotron 3 Ultra with reasoning off on all three legs (NVIDIA
  `enable_thinking: false`; Kilo and OpenRouter, which now declare `reasoning_controls.off`,
  `reasoning_effort: "none"`). On the golden set (main + holdout) at 780 s: F1 0.749 / 0.825,
  valid 100% / 100%, 0 of 56 calls timed out, p50 8 s, against reasoning on 0.750 / 0.840 and
  11 of 21 production NVIDIA calls timing out. Not a re-key: reasoning is not in the recipe hash.
  Nemotron 3.5 Super VL (default reasoning) scored 0.708 / 0.860, p50 50 s, and was not adopted.

### Documentation
- review/58 section 12.5, the throughput evidence file and the `evals/chapter-agenda` README
  record the GLM, Ultra and Kilo and OpenRouter results and the golden agenda eval. Results in
  `evals/chapter-agenda/results/2026-11-15-nemotron-reasoning*.json`.

- **`/v2/stats` reports lane reservations in jobs** (review/58 §12.11).
  `ingress.by_purpose[].daily_quota` is now each lane's own reservation in jobs, not the shared
  write-unit ceiling divided by units per job, which made every lane look like most of the day
  and summed to about 40,500 against a plan of 4,494. `percent_used` is the lane's charged write
  units over its reserved units (over 100% means the lane is borrowing). New fields:
  `ceiling_jobs` per lane (the most it can reach by borrowing) and `ingress.reserved_jobs_total`.

- Judging: Perplexity Decider V1.3 (free, OpenRouter decisions endpoint) is now the second
  `judge:anchor` after Gemini Decision 1, at `rpd: 40`, so Google-produced entries get an
  independent anchor (review/58 12.9, #2674).

- **Review/58 §12.5: 780 s ceiling for the slow reasoning routes.** `MAX_RESPONSE_SECONDS` is 780
  with a 45 s finalization reserve and an 870 s lease. Only OrcaRouter GLM 5.3 Flash and the three
  Nemotron 3 Ultra legs use 780 s. Every other route now pins its response timeout (720 or lower),
  and the compile script refuses an unpinned route while the ceiling is above 720. The Worker's B2
  result write is bounded by `RESULT_WRITE_TIMEOUT_SECONDS` (30 s), which settles as a retryable
  `server_error`. Nemotron 3 Ultra's verified reasoning-off switch on NVIDIA is declared but no
  lane uses it (agenda recall fell in the test; follow-ups in #2689). Merging deploys the Worker.

- **LLM lane reservations are split from the daily row cap by ratio (review/58 section 12.11).**
  Each lane in `config/site_config.yml` now states only a `reservation_ratio` (agenda 10, locator
  10, tagger 40, moments 10, anchor 20, sibling 30, adjudicator 10). Live lanes (`live: true`,
  today `remedy:p3`) share a fixed `live_reservation_jobs` pool of 100 jobs by ratio, taken off
  the top. `scripts/compile_llm_lanes.py` and the client's `load_lanes` split the rest of
  `DO_ROWS_ENQUEUE_STOP` (90,000, now declared in `config/dispatch_tuning.yml`) with the
  `llm_lane_budget` row model: 4,494 reserved jobs and 23,046 units (was 670 units). Every lane's
  `daily_write_units` is the reserved total and `max_queued_jobs` two days of its reservation.
  Adding or removing a lane re-splits the reservations with no other edit. The v2 Worker clamps
  its ingress budget to the reserved total, so lanes exceed their share only by borrowing unspent
  reservations later in the UTC day. The compiled `ingress_reservations.json` changes, so merging
  deploys the Worker.

- Perplexity Decider V1.3 wired as a second, non-Google `judge:anchor` for Google-produced
  entries: Worker API shape `openrouter_decisions` (`POST /api/alpha/decisions`), provider
  `openrouter_decisions` via the `custom-openrouter-api` AI Gateway provider, a free route held at
  `rpd: 0`, `DeciderBackend`, family `qwen`. Inactive (eligible only) until the owner registers the
  gateway provider (review/58 12.9).


- The judge anchor is chosen per entry: the first anchor model independent of the entry's
  producers. Siblings and adjudicators exclude that entry's own anchor family.
- Rule subjects no longer balance into the `secondary` sibling slot, which is kept for the
  Nemotron-produced entries only Qwen3.8 may judge; a subject keeps a sibling it already has.
- A later anchor's packets go first in a pass but take at most a quarter of its anchor run cap.

- **The tagger re-plans tag requests the Worker failed as too large (#2671).** On 2026-11-12 the
  Worker's oversize reaper failed about 330 queued jobs, tag batches among them, as `unadmissible`
  (over every live route's learned ceiling). The tagger rebuilt the same deterministic recipes on
  every run, the structural recovery gate refused each one, and the tag stage reported about 204
  errors and queued 0 to 1 jobs a run from 11-13. A refused recipe whose marker says
  `unadmissible` is now split in two under new child recipes (at a chapter boundary, or a single
  chapter's transcript segments halved), recursively; a single segment that is still refused is
  an oversized deferral. Other gate refusals (an exhausted retry budget) still raise.

- Dispatch Worker: Google AI Studio calls now go through the Worker's own fetch handler over a self
  service binding (`PLACED_EGRESS`), and the Worker carries a placement hint (`gcp:us-east4`), so
  they no longer leave from colos Google refuses (HKG: HTTP 400 "User location is not supported").
  The hop needs the ingress bearer token and only forwards to the AI Gateway or Google API hosts.
  `PLACED_EGRESS_PROVIDERS` (wrangler var, default `gemini`) lists the providers; empty turns it
  off. The ingress API also runs at the placed location now (#2682, review/58 12.12).

- **Google location refusals no longer block the judge anchor for six hours (#2672).** Google's
  HTTP 400 "User location is not supported for the API use." on any Gemini route is now
  `upstream_capacity` (`google-location-unsupported`). The attempt is retryable and the route takes
  the seconds-scale Google cooldown. Repeated refusals climb the route health ladder. Before, it
  was a withdrawn Decisions model (`route_unavailable`, a 6 h block on both anchor routes) or a
  failed chat job. Every refusal logged came from the Gateway's HKG colo. A genuine
  model-unavailable 400 still blocks the route.

- **Lane submission caps re-derived (review/58 section 12.4).** Each `llm_lanes` entry now carries
  two numbers with separate jobs. Both replace the 800-meetings planning case.
  - `reserved_write_units` is the steady-state share: jobs per new meeting × 14 meetings a day
    (p90) × a priority headroom (feeders ×4, tagger and moments ×3, judge lanes ×2). The lanes
    together reserve 670 units, down from 16,116.
  - `daily_write_units` / `max_queued_jobs` is the ceiling: the reservation plus a drain allowance
    for the lane's measured backlog (at least 100 jobs a day), bounded by route supply.
  - Ceilings in jobs/day: agenda 110, locator 110, tagger 650, moments 110, judge anchor 120,
    sibling 130, adjudicator 110; remedy is unchanged.
  - Every ceiling filled at once costs about 32,600 rows. That is under every global guard, so each
    lane gets its whole ceiling. `MAX_JOBS_PER_UTC_DAY`, the row stops and the judge
    outstanding-packet limits are unchanged.
  - Three adjacent problems are filed as #2671, #2672 and #2673.

- **Judge sibling roster after Gemma (review/58 12.6).**
  - Gemma 4 31B leaves `judge:sibling`: a Google sibling can never judge beside the Google anchor,
    and 4% of its queued calls succeeded.
  - Nemotron 3.5 Super is slot `primary`. Qwen3.8-27B (Groq, family `qwen`) is slot `secondary`
    and judges the Nemotron-produced entries that previously had no sibling.
  - New `judging.max_outstanding_per_sibling` caps Qwen at 40 outstanding packets.
  - Pending markers for a sibling model the lane no longer lists are dropped
    (`retired_sibling_pending_dropped`). Stored Gemma judgments keep their identity.
  - Everything stays in shadow.
- **DeepSeek V4.1 Flash adjudication moves to BeatAPI (review/58 12.7).** The NVIDIA leg is stood
  down (`rpd: 0`, about 5% success). The two BeatAPI legs carry the model.

- **Review/58 §12.3 locator labels: metadata, not work.** The chapter-locator lane now owns every
  locator key in the shared agenda record (result labels and retry bookkeeping were missing), so
  the chapter-agenda lane no longer writes stale labels over current results. About 1,800
  completed results labelled with an old model and prompt version are restamped with no LLM call,
  only when the stored boundary file, chapters and policy fingerprint prove them current; anything
  unproven is planned as before. Switch: `CITYPODS_LOCATOR_METADATA_REPAIR` (default on). The lane
  prefilter, census and completion marker now agree on "ready"; agendas with zero accepted items
  are no longer counted as ready. Run events and summaries carry repaired, not-provable and
  zero-agenda counts. Replaces the planned capped stale-recipe backfill (WP6).

- **CI: one hardened FFmpeg-library install for every workflow.** The apt step that survived a
  runner unable to resolve Ubuntu's mirrors (PR #2652, ci.yml only) is now
  `scripts/ci/install_ffmpeg_libs.sh`, called from ci.yml and the eleven other workflows that
  installed the libraries with an unbounded inline `apt-get` (audio, asr, asr-bench,
  asr-quality-eval, contracts, dep-bump-smoke, duration-normalize, granicus-probe,
  r7-diarization, remedy-p3-daily, remedy-unexpected-bodies). Each call site has a step timeout.
- **CI: the constraints drift gate fails fast instead of hanging.** On 2026-11-12 the `asr` lane's
  `pip-compile` went silent for 9+ minutes on four PRs (the image pull, DNS and the `prod` lane were
  fine). `scripts/compile_constraints.sh` now bounds pip's network waits, kills a lane after
  240 s, retries a timeout once, prints the verbose resolver log on failure, pulls the image with a
  timeout, and gives the container public DNS only when the host cannot resolve pypi.org. A
  timeout or resolution failure always fails the gate; real drift still fails it as before.

- **Review/58 12.1 producer cadence.** The tag producer now runs every two hours (Worker trigger
  `tag` at :14 on even UTC hours, GitHub fallback `19 */2 * * *`, guard window 90 minutes), up from
  every four. Moments joins the Worker trigger table (`moments` at :23 on odd UTC hours,
  `repository_dispatch`, one `28 1-23/2 * * *` GitHub fallback replacing nine irregular crons, the
  same schedule guard with a 90-minute window); its concurrency group is unchanged. Merging deploys
  the Worker because the compiled trigger table changed.
- **Moments reports no per-pass slot cap.** The moments run summary no longer prints the stale
  `r6-shared-moments-and-judge` slot-cap row (moments sets no per-run cap; the Worker's admission is
  the budget). A row appears only when ingress preflight closes the lane (cap 0), now labelled
  `r6-moments`.
- **Gemini Decision 1 limits.** The `gemini_decision_1_*` rpm/tpm/rpd comment now records them as
  owner-confirmed on 2026-11-13 (values unchanged).

- **Review/58 post-deploy results (docs).** The evidence file records the eleven merges and Worker
  deploys of 2026-11-12/13, the production checks for each package, the first full window
  (slot productivity 60%, idle hold 23%, failed attempts 10%, response timeouts 5%), and the
  owner-approved cancellation of 240 queued JEV anchor jobs. Review/58 and the review/11 row carry
  the current status.

- **Early slot release in the dispatch Worker (review/58 WP4).** A bundle's settled calls are now
  committed through a partial completion (`completePartial`) while slower siblings still run, so a
  fast call frees its in-flight slot and route lease instead of holding them until the bundle's
  slowest call ends. The DO settles a partial exactly as `completeBatch` would and records the
  bundle's settled jobs, so a retried partial or a repeated job settles once. Defaults: one partial
  per bundle after 60 s, at most 3,000 partial rows a day (prorated; above the 2,824 the bundle
  day cap allows, so a hard bound that does not bind today), none while the day's rows are ahead
  of an 85,000/day pace; review/58's 20 s / three commits would pass 85,000 rows at 6,000 results a
  day (measured: one row per partial, two when a packed telemetry shard is shared). A back-loaded
  day at 6,000 results can end near 87,000 rows (under the 90,000 stop); lower
  `EARLY_SLOT_RELEASE_DAILY_ROWS` toward 1,000 if results/day approach 6,000.
  `bundle_completed` adds `partial_flushes`, `commits` and per call `released_by`; `hold_ms` ends
  at the releasing commit. Off switch: `EARLY_SLOT_RELEASE_ENABLED: 0` in
  `config/dispatch_tuning.yml`. Additive column `scheduler.early_release_json`.

- **Worker-cron producer trigger (review/58 WP6 part B).** The dispatch Worker's per-minute cron
  now starts the five LLM producer workflows (deferred sweep, chapter-agenda, chapter-locator, tag,
  judge) through GitHub `repository_dispatch`, because GitHub dropped most of their scheduled
  runs. The schedule is `config/producer_triggers.yml` (compiled to
  `src/producer_triggers.json`, drift-checked on deploy), matched statelessly against the tick's
  `scheduledTime` with no Durable Object access, 3 to 5 minutes before each workflow's GitHub
  cron minute and never on a cleanup minute. One request per due workflow, run one at a time
  under `ctx.waitUntil` with a 5 s timeout and at most 3 per tick, never awaited ahead of the
  claim; one `producer_trigger` log line per attempt (event type, status, duration, ok, and
  GitHub's `message` on failure; never the token). Inert until the owner sets the
  `GITHUB_DISPATCH_TOKEN` secret; `PRODUCER_TRIGGER_ENABLED=0` switches it off. Each workflow
  keeps its `schedule:` as a fallback; a schedule run skips itself (green) when a dispatched or
  manual run of the same workflow on the same branch succeeded and started within 45 min (sweep),
  90 min (agenda, locator, judge) or 180 min (tag) (`scripts/producer_schedule_guard.sh`,
  fail-open).

- **Gemini Decision 1 as the judge anchor (review/58 WP9; canonical in review/49).** BeatAPI
  retired free JEV on 2026-11-05, so `judge:anchor` now names `gemini/gemini-decision-1` in the
  same shadow state (no new switch, no added authority). The dispatch Worker gains a `decisions`
  API shape (`/v1beta/decisions`, `x-goog-api-key`, key mapping to Google's charset, no `criteria`
  on `noul`, body-classified 400s with quota reported as 429) and two routes on the existing Gemini
  keys at a 45,000-token ceiling. `DecisionBackend` packs for that ceiling and records answer
  confidence. Judge independence now covers the anchor: Google-produced or unknown-family entries
  get no anchor, and siblings and adjudicators exclude the anchor's family. Pending JEV anchor
  markers are dropped, and the judge report keys anchor statistics by model so JEV and Gemini
  telemetry are never pooled.

- **Route health ladder in the dispatch coordinator (review/58 WP3b).** A route that fails the same
  way repeatedly, with no success between, is stood down for longer each time instead of being
  re-picked every tick: one response timeout, two upstream-capacity failures or three request
  defects in a row put it on a 60 s / 300 s / 900 s / 3600 s cooldown ladder (its existing
  `blocked_until`), followed by a single half-open probe; the first success resets it. Jobs move
  to sibling routes or stay queued and never fail because of the ladder; a single request defect
  still fails only its own job. State is one sparse map on the scheduler row, written by the
  existing accounting update and read by the existing authority read: no extra rows for healthy
  routes, no new reads, subrequests or alarms. `route_health` log events on every rung change and
  reset, `admissible_calls` in the claim diagnostics and the `scheduled_claim` log, and
  `health_rung` in `/v2/stats?routes=1`. Tunable in `config/dispatch_tuning.yml`;
  `ROUTE_HEALTH_LADDER_ENABLED: 0` switches it off.

- **Per-route response timeout (review/58 WP2).** `config/provider_limits.yml` routes may set
  `response_timeout_seconds` (positive integer, at most `MAX_RESPONSE_SECONDS`, validated by the
  compile script); the dispatch Worker uses the smaller of it and the global 720 s for every call
  on that route, with the same `provider_response_timeout` failure class and unchanged requeue,
  retry and lease handling. Set on AI Studio Gemma 4 31B (240), Gemini Flash Lite (300), Nemotron
  3.5 Super and DeepSeek V4 Flash (420). `bundle_completed` calls now carry `response_timeout_ms`.

- **Review/58 WP8: chapter-locator overflow moves to MiniMax M3.1 Flash.** Locator packets of
  76,001 to 500,000 estimated tokens now route to `minimaxai/minimax-m3.1-flash`
  (`nvidia_minimaxai_minimax_m3_1_flash`) with the unchanged production prompt; the 76,000 split
  and the V4 Flash band are unchanged. The cap is one constant,
  `LOCATOR_OVERFLOW_MAX_INPUT_TOKENS`, set from the WP8a admission probe (admitted up to 941,663
  provider tokens, rejected 709,545 estimated). Larger packets (7 today, GH#2651) are not
  submitted: they are held as deferred, counted as `locator-over-input-cap` in the producer run
  event, and become eligible on their own if the cap is raised. DeepSeek V4.1 Flash left the
  locator lane only (it stays in `judge:adjudicator`). The MiniMax route's `hard_input_ceiling`
  and input context are now 941,663 with a 1.59 input-ratio prior, and the locator's `max_tokens`
  is clamped to the model's largest route output limit (12,800 for MiniMax; V4 Flash keeps
  20,000). Backfill story: no routing-version bump, so V4 Flash recipes and accepted results are
  untouched, and accepted V4.1 results stay reusable. Overflow packets get new recipes because the
  model is in the recipe hash. A still queued V4.1 locator job is cancelled at the Worker and
  re-planned on MiniMax in the same run (within the producer cap); one already in flight finishes
  and is then re-planned; an unsubmitted V4.1 capsule is retired by the deferred sweep. Takes
  effect when the Worker is deployed with the recompiled config.

- **Producer funnel telemetry and an `/admin/status` LLM lane table (review/58 WP1b).** Producer
  `llm_work` run events gain, per purpose and additively (old events stay valid):
  `first_seen_at` and `oldest_eligible_at` (run-local); `queue` (queued work split into waiting
  at the Worker, completed not collected, failed at the Worker, and `unobserved`, from poll
  responses a run actually saw); `admission` (admitted, replayed, deferred, rejected, prior
  pending, cached), which the flush's re-report as `queued` no longer erases; `jobs`; and
  `packets` (judge lanes: outstanding, submitted, run-cap counts; `remedy:p3`: findings,
  submitted, pending, written to the daily report because that workflow persists no run event).
  `/admin/status` shows one row per configured lane with its review/58 section 4 class
  (input-starved, producer-limited, dispatcher-limited, return-path-limited, budget-capped,
  caught up, or not measured) and a summary such as "waiting on agenda text" or "eligible
  backlog N, backlog seen for at least X h". Producers do not poll, so the
  waiting-versus-completed split reads "not measured" until a run observes a poll; slot
  productivity and failed-attempt share are dispatcher-side and also show "not measured". No
  Worker, Durable Object, `/v2/stats` or storage-listing reads were added, no pipeline version
  changed, and no stored artifact is invalidated.

- Chapter-agenda and chapter-locator runs no longer fail when the shared `chapter-record-write`
  lease is held by another live run: they wait up to 10 minutes, then skip the record commit as a
  clean deferral (log line plus `record_write: skipped_lease_busy` on the run event). Lease
  storage or corruption errors still fail the run (review/58 WP6).
- The chapter-locator workflow now uses the same timeouts as chapter-agenda (job 240, step 225
  minutes) so the 204-minute in-process stop budget fires before the step is killed; it was 45 and
  38 minutes.

- The LLM topic-tag producer runs every four hours (`19 */4 * * *`) instead of three times a day.

- **Review/58 WP3a: stand down routes that cannot succeed.**
  `beatapi_jev_1_13_free` (`judge:anchor`: 717 HTTP 400 against 26 successes, 0 of 882 jobs
  recovered) and both BeatAPI GLM 5.3 Flash routes (`judge:adjudicator`: 721 HTTP 524 at
  BeatAPI's ~125 s edge limit) are paused with the existing `rpd: 0` convention. The
  primary-account BeatAPI chat routes no longer `yield_to` the paused JEV route. Queued
  `typesafe/jev-1.13` jobs are held, not failed, until review/58 WP3c restores the route.
  Stale dispatch-tuning comments corrected (comments only, no values changed). Deploy the
  recompiled `dispatch_limits.json` Worker to take effect; no pipeline-version bump and no
  stored artifact is invalidated.

- **Dispatch Worker slot-use logs (review/58 WP1a).** The Worker logs `scheduled_claim` (jobs,
  routes, in-flight calls and active bundles before the claim) on every claimed tick and
  `bundle_completed` (bundle duration; per call route, purpose, outcome, failure class, duration
  and hold) once per bundle, for every route including successful non-Gemma calls. No Durable
  Object reads, rows or subrequests are added. Deploy the Worker to start emitting them.

- **Review/58 WP5: hourly deferred sweep.** `llm-deferred-sweep` now runs every hour (minute :57)
  instead of every six hours, so completed LLM results are collected sooner. The concurrency group
  still never cancels a running sweep, and the sweep has a 45-minute wall-clock budget (script
  budget 32 min, step timeout 41, job timeout 45); hitting the budget exits successfully with the
  remaining work left deferred. Adds about 20 terminal-feed/poll calls a day.

- **Review/58 LLM pipeline throughput balance (docs and evaluation tooling).** Seven days of Worker
  logs, AI Gateway analytics, GitHub run history and B2 state show the dispatcher is bound by how it
  holds slots: 58% of held slot-time waits for a bundle's slowest call and 22% runs to the 720 s
  timeout. The review ranks the bottlenecks, gives per-lane eligibility funnels, a timeout
  recommendation, saturation SLOs and a sequenced work-package list. It also scores six more
  high-context routes for chapter-locator packets above 76,000 estimated tokens and records the
  decision to move that band to MiniMax M3.1 Flash (88.0% on the 12 long meetings). The locator
  evaluation runner gains a `--pause-scope route` option and output limits for the new models. No
  production code or configuration changes.
- **CI: FFmpeg library install no longer hangs when the runner cannot resolve the Ubuntu apt
  mirrors.** The `test` job skips apt when the libraries are already on the runner, otherwise drops
  an unresolvable Azure mirror, bounds apt with retries and timeouts, and prints resolver state on
  failure.

- **Chapter locator no longer errors on agendas with no accepted items.** A completed agenda
  artifact whose items were all rejected used to build a locator job and raise "locator requires at
  least one agenda item" every run. The stage now defers it as `no-accepted-agenda-items` (mapped
  to `blocked` in the backlog trend) before reading the transcript. The chapter-locator workflow
  runner is pinned to `ubuntu-24.04`.
- **Locator duplicate-unit errors name both agenda items.** "duplicate locator unit: uNNNNN" now
  also reports the two agenda item indexes, so a repeated agenda entry can be told apart from the
  model anchoring distinct items to one unit.

- **Chapter locator.** Fixed large requests being rejected because they included retired Kimi K3,
  which had been removed from the dispatcher lane. Large requests now use DeepSeek V4.1 Flash alone.

Bound the judge's in-memory parsed transcript cache and spill older snapshots to private temporary
storage, preserving quote-check read limits and origin-refresh behavior. Report spill and rehydrate
counts to inform later tuning of the per-pass quote-check budget.

- **Replay agreed JEV panels.** Compare JEV + Gemma and JEV + Nemotron against frozen definite
  tag labels, with offline scoring and quote-gated GLM/NVIDIA DeepSeek disagreement analysis.
  Keep raw responses external, preserve gold labels, and change no production admission policy.
  Record the approved automatic-resolution follow-up and operational archive/removal of stale
  chat judgments under a temporary maintenance window. JEV judgments and unrelated state are
  preserved; normal shadow collection can re-plan chat cells. No admission authority changes.

Fix tag judge T2 evidence to retain the T1 passage within its context budget and reject a candidate
timestamp outside its assigned chapter. Preserve reconstruction of older pending T2 replies. Changed
T2 evidence digests create new judgment identities and can trigger gradual re-judging after
deployment; old judgment rows remain stored and must be analyzed separately.

- Judge lane: the per-pass quote-check read budget was a fixed 400 transcripts, so on 2026-11-09 a
  pass deferred 15,390 collected answers and left them counting against the outstanding-packet
  room. It is now `judging.quote_check_reads` in `site_config.yml` (2000).

- Dispatched replies that fail local validation now carry a text-free diagnostic (JSON versus schema
  stage, finish reason, completion tokens, content length, schema-field error locations), saved on
  the terminal-failure marker as `diagnostic`. The old message lumped truncated or unparsable JSON
  under "failed Pydantic validation", so a lane's 3-attempt exhaustions could not be classified.

- **Tag batches are now split to the primary route's tested capacity, and the oversize gate uses
  tested ceilings.** The chapter-batch splitter grew batches until they stopped fitting any route,
  so routes advertising 1M context produced 212k-715k-token batches that no measured route can
  take. It now cuts at 93% of the smallest measured capacity among the primary model's routes
  (about 92k units for Gemini 3.5 Flash Lite: its 218,875-token ceiling and 225k/minute cap, scaled
  by the measured 2.15 token ratio), so every batch fits the lane's best-quota route. A single
  chapter larger than that may still go to a larger route that carries a `hard_input_ceiling`
  (Nemotron 3.5 Super VL, ~249k). Routes with no measured ceiling (OrcaRouter DeepSeek) no longer
  widen what may be sent; if no candidate has a measured ceiling the advertised limits apply.

- **Provider-wide daily request pool.** A provider whose free tier is one account-level daily limit,
  not a per-model one, can now declare `rpd` on the provider in `config/provider_limits.yml`; all
  of its routes then share that pool. OrcaRouter is the first: its free 800/day was modelled as
  800 per route, so DeepSeek, GLM and HY3 could together be planned for 2,400/day against a real
  800 (on 2026-11-09 all three answered the same 429 with the same Retry-After while HY3 had no
  recorded usage). The compiler validates the pool (positive whole number, no route `rpd` above it,
  scaled with `split_cap_multiplier`) and passes it to the Worker and to every Python route. The
  Worker derives the pool's usage by summing the routes' own daily counts (no new stored counter),
  gates dispatch pacing and capacity ranking on it, reports `provider_pools` and pool-capped
  `rpd_remaining` in `/v2/dispatch:pause-status`, and treats a daily-window 429 from a pooled
  provider as the pool being spent, standing every route down until the reset. The Python direct
  ledger keeps the same pool in its provider ledger, with release/settle refunds and rollover.

- **LLM rate probe phase 2 now searches past 250k tokens.** The input-ceiling search was capped
  at a hard-coded 250,000, so 1M-context routes (OrcaRouter DeepSeek and GLM, Nemotron Ultra) could
  never be shown to accept more. The cap is now `--max-search-tokens` (default 1,000,000, still
  bounded by each route's advertised context), probes scale their request timeout with size
  instead of failing at 15s, and `llm-rate-probe.yml` gains `route` and `max_search_tokens`
  inputs. The weekly provider-catalog context scan uses its own search (524,288 tokens per call)
  and is unchanged.
- **Probe workflow inputs can no longer add CLI arguments, and endurance mode honours the cap.**
  `llm-rate-probe.yml` now builds its command as a Bash array (a value such as
  `1000000 --apply` could previously turn a dry run live), validates `max_search_tokens` as a whole
  number, and allows 25 minutes of probing inside the job's 30-minute timeout. `--endurance` now
  passes `--max-search-tokens` to its ceiling phase.

- **Tag lane no longer queues episodes that can never need an LLM tag.** `episode_needs_tagging`
  counted every chapterless episode as "LLM pending" forever (it can never resolve a recipe hash),
  so the lane's global queue held ~19k of ~20.5k candidates that `stage_is_dirty` then skipped as
  `completion-cache` (2026-11-08 run). The pre-filter now mirrors the stage's trigger (an LLM tag
  is pending only when the episode has chapters), so the candidate window and run budget go to
  real work.
- **Fixed the tag oversize gate rejecting batches the splitter had built for uncapped routes.**
  The chapter-batch splitter counted routes with no per-minute token cap (OrcaRouter DeepSeek V4
  Flash, 1M context; the Kilo/OpenRouter Nemotron routes) as able to fit, but the later "exceeds
  every tpm-capped route" gate looked only at capped routes, so 212k-715k-token batches were
  deferred as `tag-llm-oversized` forever (353 of them on 2026-11-08). Both now share one
  `_tag_route_fits` predicate (input context, output context, and a whole per-minute cap when the
  route has one).

Fixed Moments submissions rejected after Kimi was retired. Existing Moments recipe identities
are preserved, so removing the route does not reissue completed work; pending stale policies can
still be retired and replanned by the deferred sweep.

- **Reconcile lane completions with successful completions in /v2/stats.** Distribute
  the coordinator's authoritative `completed_today` count across ingress lanes in
  proportion to lane throughput, ensuring lane completions reflect successful jobs
  rather than raw attempt/retry calls, aligning with the models and providers view
  metrics.

Fixed automatic provider route retirement proposals being blocked by a test that required a
particular route to remain in the catalog.

Fixed provider catalog reconciliation failing workflow validation because of a duplicate
environment variable, and added a check for duplicate keys across GitHub Actions workflows.

- **Aggregate lane completions from packed telemetry in /v2/stats.** Read completed job
  counts per lane from in-memory packed telemetry shards when packed state authority is
  active, falling back to SQLite `attempt_usage` only when packed state is inactive.

- **Deduplicated lane pending jobs and unified model aliases in /v2/stats.**
  Expose deduplicated queued job counts per lane in `ingress.by_purpose[].pending` when
  requested via `?pending=1` or `?lanes=1`. Queries leverage the partial covering index
  `idx_jobs_queued_purpose` with an in-memory 15-second TTL cache, and are skipped completely
  when the global queue count is zero to avoid query overhead during routine cron or producer ticks.
  Also expose unified `model_aliases` and per-lane `completed` job counts to simplify widget
  and dashboard consumers.

Judge quote checks now try the guarded public CDN URL for B2-backed transcripts before reading
from B2, with hash and evidence-digest fallback checks. Run metrics expose edge cache status,
transfer volume and time, B2 fallback volume, and the parsed-text cache's estimated peak size.
The 400-transcript quote-check cap is unchanged until production measurements justify a higher
limit.

The storage adapter exposes this as an explicit immutable-public read; ordinary reads remain direct.

Scheduled GitHub Actions workflows now use staggered, nonzero UTC minute offsets while preserving
their existing cadence. The city-request intake retry cron keeps its 15-minute interval at an offset
from common quarter-hour ticks. This reduces synchronized starts; GitHub may still delay scheduled
triggers during platform load.

- **Terminal failure cleanup resilience and performance.** Optimize `clear_terminal_failures.py`
  with `--days` time cutoff (default 7 days) and 8-worker concurrent downloads via
  `ThreadPoolExecutor`, safe error handling for transient storage exceptions, and real-time progress
  logging with unbuffered workflow output in `.github/workflows/clear-terminal-failures.yml`.

- **Unblock LLM job submission and judging throughput.**
  - **Raise DO active bundle limit:** Increase `MAX_ACTIVE_BUNDLES` from 5 to 12 in dispatch tuning
    so fast worker bundles are not blocked by long-running Gemma/JEV claim bundles.
  - **Rule candidate judging slot load balancing:** Enable Slot B (`non_google`, e.g. Nemotron)
    alongside Slot A (`google`) to evaluate rule-candidate subjects in `sibling_candidates`, and
    raise `max_outstanding_packets.sibling` from 480 to 800 packets.
  - **Terminal failure recovery:** Add `scripts/clear_terminal_failures.py` CLI, storage helper
    `clear_terminal_failure()`, and `.github/workflows/clear-terminal-failures.yml` workflow to
    audit and prune poisoned failure markers for clean lineage retry.

- **Tag structured output array normalization.** Accept bare JSON array responses and single-key
  wrapped lists from structured LLM outputs in `llm_tag_suggestions`, preventing schema validation
  failures when models like `gemini-3.1-flash-lite` return top-level tag lists directly.

- **Tagger models update and NVIDIA Nemotron 3.5 Super VL route wiring.** Updated
  `topic-tags:tagger` lane in `config/site_config.yml` to retire `kilo/stepfun/step-3.7-flash:free`,
  promote `gemini/gemini-3.5-flash-lite` (AA 11.7, 1,000 RPD) to primary recipe model, add
  `openrouter/nvidia/nemotron-3.5-super-vl:free` (AA 13.6, 400 RPD, pooled across Kilo, OpenRouter,
  and NVIDIA) as secondary spill capacity, retain `deepseek/deepseek-v4-flash` (AA 32.6, 1,800 RPD),
  and demote `gemini/gemini-3.1-flash-lite` to last priority so `chapter-agenda` can more fully
  utilize Flash-Lite 3.1 quota. Wired model aliases in `config/provider_limits.yml` for
  `nvidia/nemotron-3.5-super-vl:free`, `nvidia/nemotron-3.5-super-vl`, and
  `openrouter/nvidia/nemotron-3.5-super-vl` to canonical
  `openrouter/nvidia/nemotron-3.5-super-vl:free`, and set `upstream_429_default: upstream_capacity`
  on the direct NVIDIA route. *Backfill story:* Promoting Flash-Lite 3.5 as primary updates
  `tag_input_fingerprint` and `tag_recipe_hash`, gradually re-tagging catalog episodes on routine
  runs within the lane's daily ingress and queue caps.

- **Gated Google 5xx in-window retries on TPM capacity and retained 5xx input accounting.** Prevents
  immediate HTTP 429 rate limit errors on Google AI Studio (`gemma-4-31b-it`) by skipping in-window
  5xx retries when repeating a prompt's input tokens would exceed the route's rolling 60-second
  TPM limit (`(inWindow5xxRetries + 2) * tokens <= routeTpm`). Retains input token window
  accounting on Google 500/503 responses that reached the provider (`actual_start_at != null`)
  in `settleInputWindow`, preventing subsequent jobs from being admitted before Google's 60-second
  arrival token quota has refilled.

- **Prioritize Kilo over OpenRouter for Nemotron routes.** Reordered
  `kilo_nvidia_nemotron_3_ultra_550b_a55b_free` and `kilo_nemotron_3_5_super_vl_free` ahead of their
  OpenRouter siblings in `config/provider_limits.yml` and recompiled route catalogs. Removed the
  artificial 100k TPM rate ceiling on Kilo routes to allow large meeting transcripts up to the
  observed input ceiling.

- **Retired Codestral route.** Removed `mistral_codestral_airforce_primary`
  (`mistral/codestral-2508`) from `config/provider_limits.yml` and recompiled route catalogs.

- **Raised LLM dispatch ingress limits after the packed-state cutover.** The shared daily guard
  moves from 4,000 jobs / 25,600 write units to 6,000 / 38,400, and the tagger and moments lane
  ceilings rise 1.5x (9,600 to 14,400; 4,800 to 7,200), the two lanes whose caps closed ingress on
  2026-10-23. A full packed-state day used 24,269 billed DO rows; the worst case at the new caps is
  about 86k, under the 90k safe stop. Reservations and queue caps are unchanged.
- **Fixed `scripts/llm_capacity_plan.py` crashing** on its default run (`--judging` was passed
  through to `project()`).

- **Optimized Google AI Studio throughput and rate-limit handling.** Anchored Google input-window
  accounting to scheduled start/arrival time rather than response completion time, removed the
  unnecessary 15-second `tpm_window_margin_seconds` buffer on Gemma 4 31B routes, honored exact
  provider 429 `retryDelay` headers (+1s buffer) globally on `own_tpm` instead of forcing a 60s
  cooldown, capped Google transient 5xx route backoff at 5 seconds, and added paced in-window
  retries for transient Google 500/503 errors within the bundle execution deadline.

- **Removed NVIDIA Nemotron 3 Nano Omni and Groq Qwen 3.6 routes.** Retired the unused
  `nvidia_nemotron_3_nano_omni_30b_a3b_reasoning_free` and `groq_qwen_3_6_27b_primary` routes from
  `config/provider_limits.yml` and recompiled route catalogs.

- **An accepted AA match no longer keeps a dropped candidate listed.** Ticking an AA match for a
  model that the match then re-scored below the quality bar left it on the provider-catalog issue
  as a "pending prior selection" indefinitely. The match is a note for the next run, not a
  decision to fulfil, so it no longer counts as one.

- **A size search no longer repeats a size the provider cannot handle.** An input search that
  draws HTTP 500 at its first, very large size (muse-glimmer at 500,000 tokens) now halves the
  size up to four times instead of ending as an outage. An output search with nothing admitted
  yet that is timed out or dropped (minimax at 16,384 tokens) halves too, instead of retrying the
  same size five times. Neither is ever recorded as a refused limit.
- **A one-axis daily session no longer erases the other axes' results.** The output session that
  followed minimax's input session replaced its measured input limit with a blank placeholder,
  so the plan flipped back to input each day. A session now merges into the candidate's stored
  discovery and leaves axes it did not select as they were.

- **Ignored and delisted candidates no longer sit as "WAITING" on the provider-catalog issue.**
  The daily run carried every candidate from the last full run, even ones the maintainer had since
  ignored, so they showed "the next daily run tests it" for a test the loop skips by design. They
  are now dropped when carried, left out of the measurement plan, and a planned model that its
  provider no longer lists says so.

- **Daily provider-catalog run no longer crashes on its 4th measurement session.** The discovery
  evidence artifact still enforced the 3-session manual cap while the time-bound daily run may
  start up to 16; the shared cap is now `MAX_ARTIFACT_SESSIONS`. A failed evidence write no longer
  relabels a finished session as stopped, and no longer loses the run's state and issue update.

- **AA match suggestions.** An unscored provider-catalog candidate lists the three closest
  Artificial Analysis models as checkboxes under **Decisions**. Ticking one makes the next daily
  run score the model from that entry (no PR needed). AA names and separator spellings
  (`m3.1` / `m3-1`) also match automatically when exactly one model answers to them.
- **Why a candidate is unmeasured.** Each provider-catalog candidate the daily run has not
  measured now says why.

- **429 backoff.** A 429 with no `Retry-After` during the size search no longer ends the
  candidate for the day. The provider's other candidates run first, then the search resumes from
  its saved bounds after 30 s, doubling to 10 minutes; a 429 after the 10-minute wait gives up
  until the next run.
- **Fairer daily measurement.** The daily run serves the candidates with the fewest tries first
  and visits every planned candidate per provider. A repeated provider-stated context-limit
  refusal aims 5% lower each time (floor 80%). Carried candidates are re-scored against current
  AA data.

- Provider catalog: the daily run now measures found candidates for up to two hours (across
  providers, several per provider) instead of one session per run. Models AA scores at or below
  our weakest lane model are auto-ignored, and unfinished input searches (outage, stalled) are
  re-queued up to four times.

- Provider catalog: `/apply` `test again` no longer fails when no saved results exist; discovery
  evidence is saved after every session so a crashed run keeps it; repeated connection resets at
  one input size now step the size down.

- **Disable dispatch keep-alive and pin catalog workflows to Ubuntu 24.04.**
  Send `Connection: close` in `DispatchPauseClient` requests to prevent urllib3 connection
  pool socket reuse across multi-minute probe spacing and canary intervals, eliminating
  transient connection resets on Worker reservations. Pin provider catalog reconciliation and
  command workflows to `ubuntu-24.04` to match runner policy and prevent runner-image drift.

- **Renovate runner upgrade suppression.** Pinned GitHub runner environments (`runs-on`) to
  prevent Renovate from proposing automated Ubuntu LTS upgrades across workflow files, preserving
  the ABI alignment required by the self-built static FFmpeg binary (review/22).

- **Review/48 request-cap discovery: typed size limits and slow routes.** A provider's typed
  `context_length` refusal (NVIDIA `details.limit/actual`) now steers the next input probe to 95%
  of the stated limit instead of ending as `inconclusive`; it is a hint, so only an admitted,
  provider-counted request becomes a cap. Input probes that time out, or succeed slower than a
  600 s budget, are no longer retried at the same size or proposed as caps: the search shrinks
  until a size fits the Worker's 720 s ceiling. A transient 5xx is retried twice with backoff
  before an axis is called an outage.
- **Review/48 issue and `/apply` clarity.** The rolling issue opens with a **Next steps** table
  (READY / WAITING / YOUR CALL, tested input and output caps, what to do) and repeats the verdict
  beside each model's checkboxes; probe diagnostics move into collapsible details. Every `/apply`
  deferral now says what to do, and a failed `/apply` names the failing step and test IDs instead
  of "verification or publication command failed". After the output search has run with no
  measurement or published claim, `/apply` uses a flagged provisional 4,096-token output limit
  rather than deferring forever.

- **Provider reconciliation no longer aborts on one failed dispatch reservation.** The reserve call
  retries a transient Worker `ConnectionError` and the health-recheck loop skips only that route
  (no request is sent without a reservation), instead of failing the whole 90-minute run and
  discarding its state.

- **BeatAPI streaming is switched off again.** In production, assembling a BeatAPI stream in the
  Worker used 2,050 ms of CPU over a 400 s call, and the cron invocation was killed
  (`exceededCpu`) along with the other jobs it was running; the Worker's per-invocation CPU budget
  is about 10 ms (review/43). The streaming code stays behind `stream_response`, now `false` for
  both BeatAPI accounts.

- **The dispatch Worker streams BeatAPI replies.** BeatAPI's Cloudflare edge ends a non-streaming
  call at about 125 s with a 524 (3 of 3 long test calls failed; 17 of today's BeatAPI GLM calls
  did), while streamed calls kept data flowing for 7+ minutes and a 415 s reply completed. A
  provider with `stream_response: true` (a route can override it) now gets `stream: true`; the
  Worker rebuilds the single reply (content, reasoning, tool calls, finish reason, usage) so
  nothing downstream changes, fails a stream that goes quiet for 60 s or ends early, and caps the
  text it will hold. Enabled for both BeatAPI accounts. To revert, delete the line from the
  provider block in `config/provider_limits.yml` and run `scripts/compile_llm_limits.py`.

- **Removed the NVIDIA GLM 5.3 Flash route.** NVIDIA's hosted endpoint never answered: a one-token
  prompt returned 504 after 302 s and all 16 production calls on 2026-11-02 hit the Worker's
  720 s timeout, each holding an NVIDIA lease that also kept the catalog run's pause from
  draining. The model stays available through the other GLM 5.3 Flash routes.

- **A provider that cannot drain no longer wastes the daily measurement.** The 2026-11-02 manual
  run chose MiniMax on NVIDIA, but NVIDIA's dispatch pause never drained: its judge calls hang
  until the Worker's 720 s timeout, longer than the 600 s drain wait, so the run recorded a
  misleading "bounded slot unavailable, rechecked next week" and measured nothing. The drain
  wait is now 780 s, the daily plan names one candidate per provider plus two fallback providers
  so a contended provider spends no session and the next one is measured, and the deferral now
  says the pause was contended and that the next daily run retries.

- **Review/48 measures found candidates on the daily run; the quality bar no longer depends on
  named models.** The bar a candidate must clear (for automatic measurement and the "below floor"
  flag) is now the weakest Artificial Analysis-scored model our lanes actually run, recomputed
  from AA's current scores every run, instead of two pinned models AA stopped scoring; the pinned
  pair is only a fallback. The daily incremental run (scheduled, or repeated by hand) now runs one
  size-search session per day on an already-found candidate: an input search first, then an
  output search for a candidate with a measured input and no published output limit; unscored
  models are measured too (a scored model at or below the bar is skipped). `/apply` takes the
  route's output limit from a verified output search, a provider claim or LiteLLM, and defers
  until one exists. The provisional input/output caps for route-only adds are removed: every
  added route now carries measured limits. The daily job timeout is 180 minutes.

- **Review/48 manual daily-incremental run.** The reconciliation workflow's manual dispatch gains
  an `incremental` input that runs exactly what the 08:20 UTC schedule runs (deferred checks, the
  stalest seventh of routes, availability signals and newly listed models), so a failed or
  skipped daily run can be repeated by hand. A manual run does not trigger the automatic
  retirement job, which keys on the scheduled run.

- **Provider catalog: filter duplicate physical routes and move legacy Nemotron aliases.** When
  upgrading routes, legacy model selectors are maintained under `model_aliases` rather than as
  duplicate route entries. Stale health routing and route health checks now deduplicate by physical
  tuple (`provider`, `account_id`, `upstream_model`), preventing duplicate probe reservations for
  uncompiled alias route IDs on the Worker dispatch rate ledger.

- **Review/48 report rework.** The rolling issue no longer carries the bulk reconcile memory
  (provider catalog snapshots, canary memory, structured-output evidence; 340 KB of JSON that
  filled GitHub's body limit and pushed the report out): it is written to a
  `provider-catalog-state-<run id>` artifact and the issue keeps only decision state plus the run
  ID and SHA-256; a missing or mismatching artifact only costs the next run its memory. The
  Artificial Analysis fetch now uses its documented endpoint (`/api/v2/data/llms/models`, no
  pagination), keeps the paginated one as a fallback, reports why
  at the top of the issue when every model is unscored, and matches `minimaxai` and MoE size tags
  (`-1t-a52b`). Candidates get short model-card facts (catalog description, size, release date,
  free-tier expiry, Hugging Face parameters and license, NVIDIA card summary). Decisions are laid
  out one section per model with its providers' rows underneath, every anomaly says what happens
  next, and a `structured_output_invalid` route with a verified alternative gets a tick that
  `/apply` re-verifies and applies. A route-only add with no published context now gets the
  provisional 16k cap.

- **Review/48 daily run: new-model canaries and Worker availability signals.** The Worker records
  a per-status telemetry cell (`route_not_found`, `route_gone`, `route_forbidden`) for each 404,
  410 and 403, alongside the classes that still drive behavior, and serves
  `GET /v2/stats?availability_failures=1` with the day's per-status counters. The daily
  incremental run health-checks any route with two 410/403 or three 404 failures today straight
  away (an older Worker without the endpoint just means no signal), and canaries up to six models
  newly listed since the last catalog snapshot, only for providers that already have a snapshot.
  New models the budget cannot cover stay new for the next run.

- **Review/48 daily incremental reconcile.** The daily run (08:20 UTC) now also health-checks the
  least recently checked seventh of the configured routes (`--incremental`, in addition to
  quota-deferred checks), so every route is checked within a week and a dead or unentitled one is
  found within days instead of at the weekly full run. Automatic route-removal PRs now follow the
  daily run as well as the weekly one, and re-probe only the routes the rolling issue flags as
  `retired`/`not_served` rather than every route. The weekly full run remains the backstop for new
  candidates, canaries and discovery. The daily run is renamed `daily-incremental`.

- **Review/48 `/apply` removals and last-route alias proposals.** A ticked `remove route` on a
  route that became paid is no longer deferred as "requires Slice 3 rescue": with a fresh,
  uncontended, unchanged `not_entitled` proof it removes the route and repairs the affected lanes,
  or is rejected when no free replacement would remain. When the removal leaves a model with no
  route, the PR body lists the lanes that name it, warns that queued jobs naming it fail as
  `route_retired`, and proposes same-family or lane-sharing alias targets with a `model_aliases`
  snippet. The alias itself is still a reviewed edit.

- **Review/48 cleaner `/apply` route assignment.** A candidate whose provider name is only a
  respelling of an existing pool (`z-ai/` vs `zai/`, `:free`/`-free` suffixes, a bare name under a
  namespaced pool) now resolves to that pool instead of deferring as `identity_required`; no new
  identity is ever invented. A route-only addition with a provider-published context size no longer
  needs provider-counted input evidence: it is added with a provisional 16k `hard_input_ceiling`
  and flagged for a later discovery run, and lane placement still requires measured evidence. Every
  addition PR body now carries a route to pool table with lane backups.

- **Remedy P3 is model-bound.** The manual two-model plan now requests a logical model and accepts
  any free direct route of its pool, instead of pinning one physical route. Votes, validators and
  admissions are keyed by model, the serving route and its reported upstream model are recorded as
  provenance, and the production authorization binds the model and its prompt/schema/policy hashes
  rather than a route record. Route changes in a pool no longer invalidate it. See review/51.

- **Modal budget estimates now price the whole bill.** `estimated_dollars_per_runtime_second` for
  Modal was the bare L4 GPU rate (`0.000222`), omitting CPU and memory (~11% of the Oct 2026
  cycle). Raised to an all-in `0.000265` (GPU + CPU/RAM + ~7.5% pad), so reservations and the
  runtime-fallback settlement run conservative. The $30 Modal credit hit its spend limit on
  Oct 30 and failed the Modal deploy.

- **Declared model aliases.** `config/provider_limits.yml` accepts a `model_aliases` section
  (`old/id: {to, reason, decided_on}`) that keeps a retired model ID resolving to a newer model
  with at least one route, so queued and future jobs naming it are served instead of failing as
  `route_retired` when its last route is removed. The compiler rejects an alias whose source still
  has routes or whose target has none. The Worker needed no change: it already canonicalizes
  allowed models through `model_aliases`.

- **Provider catalog route updates (2026-10-31).** Adds BeatAPI GLM 5.3 Flash and MiniMax M3.1
  Flash, a secondary-account BeatAPI Gemini 3.8 Flash, Kilo Nemotron 3.5 Super VL, and NVIDIA
  GLM 5.3 Flash and DiffusionGemma routes, each pooled by model key and not yet assigned to any
  lane. Removes four routes the providers no longer serve on free credit: secondary-account
  BeatAPI DeepSeek V4 Flash, V4 Pro and GPT-6 Astra, and Z.ai GLM 4.5 Flash. Records NVIDIA
  Llama 3.2 90B Vision and the Kilo and OpenRouter Nemotron 3.5 Lightning models as ignored.

- **Provider catalog `/apply` no longer defers on unrelated catalog changes.** Selections were
  compared against a digest of the provider's entire model listing, so any other model appearing or
  disappearing on a busy provider (Kilo, OpenRouter, NVIDIA, BeatAPI) turned every ticked candidate
  into "candidate changed". New evidence carries a digest of the model's own entries instead, and
  the whole-listing digest is no longer compared.

- **Provider catalog issue keeps its marker.** When the machine state filled the issue body, the
  report truncation dropped the leading marker, so `/apply` and the issue lookup silently skipped.
  The marker is now always kept and display-only observations are shed from the state first.

- **LLM dispatch packed scheduler state (dormant).** The v2 coordinator can keep its compact
  queue, provider, route and estimate ledgers, active-lease registry and route-sharded usage and
  failure telemetry in packed form, cutting measured writes per cron tick by about 56% in replay.
  Legacy tables stay authoritative until an operator runs the guarded `POST /v2/packed-state`
  cutover under a drained global pause (rollback rebuilds the legacy tables). The coordinator also
  records recovery sweep statistics (and `RECOVERY_INTERVAL_MINUTES`, 0-1440, to space out
  expired-lease cleanup), at the cost of one scheduler-row write per idle tick. See review/57.

- **Human-reviewed remedy publication.** Select GLM Flash + DeepSeek as the two initial proposers.
  Validated exact agreements may create bounded PRs; disagreements and completed contract failures
  create human-review issue candidates. No automated adjudicators or remedy merging are enabled.
- **Explicit manual authorization.** Record the maintainer's production approval separately from
  general model qualification, binding exact routes, prompt, schema, catalog, policy and profiles.
  Preserve publication budgets, evidence freshness and R2 CAS; automatic alias types remain empty.
  AA scores and independent holdout qualification are not fabricated by this permission.
- **Recoverable request state.** Preserve deferred handles and propagate transport, capacity and
  unknown-request errors without permanent model-failure observations. Persist safe terminal
  contract failures without fabricated identity/votes. Local JSON receipts use atomic exclusive
  creation, preventing partial files and preserving completed requests across restarts.
- **Replay and publication integrity.** Preserve legacy report input hashes and observation IDs.
  Revalidate the trusted role plan, exact returned-model alias, finding and recipe at publication.
  Require an exact SHA256 for isolated report-only plans; keep source and feed validation intact.
- **Repeatable remedy experiments.** Retain Python packet generation, execution, judging, scoring
  and policy replay instructions for additional models. Keep compact irreproducible outputs and
  approvals; generated requests, logs, raw frames and receipts remain local and ignored.
  Historical gold remains unchanged and maintainer exceptions are recorded separately.
- **Runtime challenge evidence.** Complete the approved concise-prompt twelve-case evaluation:
  38 judgments in 39 attempts including one approved rate-limit retry. Remove duplicated judge
  evidence and resolve JEV input-size holds. Matched semantic quality did not improve; the chosen
  two-model replay yields 4 PR candidates (3 correct, 1 shared error) and 8 human issues.
- **Operational provenance.** Preserve primary-only provider coordination and exact returned-model
  evidence, including the maintainer-approved Flash alias. Historical full-GLM measurements retain
  mixed output-profile and provider provenance; they do not authorize a new production route.
  No media pipeline version, episode UID, source record or stored audio backfill changes.
- **Reproducible evidence retention.** Factor expanded judging inputs into original cases,
  blinded proposal references and unique retrieved evidence; rebuild both approved packets with
  identical byte hashes. Normalize actual runtime answers with shared profiles and recompute
  comparisons. Keep dated helpers and generated artifacts locally, excluded from Git. Update
  manual authorization references to equivalent retained evidence without changing its scope.

- Defer a source calendar upload after exhausted transient storage reads instead of aborting
  judge finalization. Preserve both local and remote calendars and continue other sources;
  permission and programming errors still propagate. No artifact invalidation or backfill.

- LLM dispatch: `MAX_BUNDLE_JOBS` 5 -> 6 (and `MAX_JOBS_PER_MODEL_CLAIM` 5 -> 6, which must not
  trail it) to use all six outbound connections a Worker invocation allows;
  `MAX_JOBS_PER_ROUTE_PER_BUNDLE` 3 -> 1. The per-route cap already counts each `route_id`
  separately, so AI Studio's primary and secondary routes each get 1 lease per cron. Daily
  `MAX_LEASES_PER_UTC_DAY` (7,000) is unchanged and stays under 1,400 x 6.
- `PURGE_BATCH_LIMIT` 15 -> 14: the larger bundle (12 dispatch B2 calls) plus cleanup's two deletes
  per job must stay within `validateConfig`'s 40-subrequest budget (28 + 12 = 40). Cleanup drains
  2,016 jobs/day instead of 2,160.
- `MAX_CONCURRENT_ROUTE_LANES` 5 -> 6 so a six-job bundle at one lease per route spans six
  routes (non-Flash-Lite beside Flash-Lite). `validateConfig` now rejects only more than 6. To
  stay within Cloudflare's six simultaneous connections, the same-invocation cleanup now waits
  until dispatch has fewer than six lanes open (the first lane settling) and deletes a job's two
  B2 objects one at a time instead of together. Cleanup on a six-lane tick starts later, never
  concurrently with a sixth connection.
- The Gemma network probe (diagnostics) shares that one slot: on a six-lane bundle it starts only
  after the first lane settles. It is never run on a cleanup tick, so the two do not overlap.

- **Google Gemma availability recovery.** recognized INTERNAL 500s now use the bounded upstream
  retry budget. Google 500/503 availability failures get three early cron retry opportunities and
  a five-minute cooldown cap, honoring provider Retry-After. Other routes and all quota/concurrency
  limits remain unchanged. Existing persisted cooldowns require operational reconciliation after
  deployment. No pipeline version bump or stored artifact invalidation occurs.
- **Google Gemma network diagnostics.** Attempts log the account alias, Gateway Ray/colo and fixed
  provider-error signature. A bounded diagnostic set compares Cloudflare trace facts with an
  AWS-observed public IP and IP.SB country/ASN lookup of that exact address. Synthetic Worker IPs
  are labeled; observations remain distinct from Google's incoming connection. Cleanup ticks skip
  probes and all three requests fit the Free subrequest budget. No R2/DO writes, credentials,
  prompts or output text are added to logs.

- **Preserve LLM request policy through deferred sweeps.** Retain backup models and thresholds,
  route pins, priority, remaining policy flags, explicit timeout, and output mode across durable
  storage and reconstruction. Version incomplete legacy moments capsules as needing producer
  replanning; hold them in the sweep and rebuild matching unsubmitted work from current inputs
  within normal producer caps. Keep submitted jobs, newer records, and valid results intact.
  No pipeline-version bump, quota increase, catalog-wide invalidation, or bulk backfill occurs;
  recovery is gradual and remains subject to existing ingress and provider budgets.

- **Recover moments from invalid cached LLM answers.** Preserve response schemas across batch
  quota refusals, restore the known moments contract on legacy handles, and include missing
  schemas in corrective requests. Moments rejects and conditionally evicts invalid completed
  answers after durable failure accounting, using the existing three-failure recipe limit.
  Exhausted recipes do not consume producer slots. Storage interruptions remain recoverable.
  No pipeline-version bump or catalog-wide backfill occurs; affected recipes retry gradually
  within normal producer and provider budgets.

- **Fill bounded LLM dispatch windows more effectively.** Match the stale four-job per-model
  allowance to the existing five-job bundle cap so one healthy model can fill every slot.
  Partially filled model heads can use their existing bounded queue extension, and coordinator
  restarts resume from scan frontiers checkpointed in existing claim accounting. Empty diagnostics
  include their event time. The 32-row lookahead, provider quotas, producer ceilings, concurrency,
  and free-tier row guards stay unchanged; idle-write coalescing still applies. No pipeline-version
  bump or backfill is needed.

- **H16 availability review: operator-overridden candidates now ingest.** The weekly digest
  publishes a candidate's *effective* verdict (`operator_override or state`), but `ingest` compared
  the issue marker against the raw `state` field. Every child whose recording had already been
  confirmed in an earlier review was therefore rejected as a stale candidate: the decision was not
  stored, the child never closed, and the batch stayed open with no visible error (#2315). Ingest
  now validates against the same effective verdict the digest rendered, while still rejecting a
  changed source fingerprint, detector version, or verdict.

- **Typed judge answers and live contract evaluation.** New chat packets require per-kind
  answer fields, including a choose letter; legacy replies remain readable. Add a direct frozen
  evaluation harness that records raw responses, schema/parser coverage and quote support by route.
  Chat request revision 3 changes newly planned sibling/adjudicator packet identities only.
  Stored judgments and pending pointers are left as-is; there is no automatic catalog backfill,
  JEV re-ask, question prompt-version bump or production-state cleanup.

- **Sibling quote policy.** Count parsed sibling decisions independently of quote quality,
  including stored rows; preserve quote failure metrics and the adjudicator evidence gate.
  Stored sibling judgments are not invalidated.
  Newly usable stored votes may expose additional disagreements for normal adjudication.

- **Groq Qwen output limit.** Correct the route maximum to the provider-enforced 16,384 tokens
  and regenerate the Python and v2 Worker catalogs. Existing stored artifacts remain unchanged.

- **Labeled judge-pair analysis.** Compare saved first responses against frozen gold with
  two-positive acceptance, false-accept counts, review coverage and uncertainty; preserve
  invalid-packet outcomes and distinguish authorized provider/account substitutions.

- **Ingress reservations are released as the UTC day ends, and a spent lane stops staging.**
  `enqueueBatch`, `schemaRetry` and `ingressStatus` all admit a job against the global write budget
  minus every *other* lane's unspent `reserved_write_units`. Measured live on 2026-10-22 21:40 UTC,
  that held the tagger at exactly zero headroom (`13,240` units used plus `12,360` reserved for
  idle lanes equals the `25,600` budget) while it was the lane with work to submit —
  `ingress_write_budget_reserved` refused 2,500-4,300 jobs per six-hour sweep for that reason. A
  reserve now decays on a schedule (`_reservationBorrowFraction`): nothing while more than 12 hours
  remain, half of it from 12 hours, all of it in the last 6. An unspent reservation that late can no
  longer be used by the lane it protects, so withholding it only refuses work the rest of the day
  had budget for; the reserve still holds through the productive part of the day. On the client,
  `purpose_write_budget_exceeded` and `ingress_write_budget_reserved` now close *that purpose*
  (`_ingest_closed_purposes`) instead of leaving it open: later batches for it return retryable
  deferred handles without staging a payload or making a request. The hourly-drain sweep was
  staging ~1,000 B2 payloads (~85 s) per chunk for jobs the Worker had already refused, every six
  hours. Other purposes in the same process — one `build` runs several lanes' stages through one
  backend — keep submitting, which is why the closure is purpose-scoped rather than global.

- **Deferred records a lane-registry change made unadmissible are retired instead of retried
  forever.** `1ce2091a` dropped `gemini/gemini-3.1-flash-lite` from the `r6-moments` lane, but the
  800 deferred moment handles written before it carry their original model in an immutable policy
  capsule, so every sweep re-submitted the same 800 first, got `model_not_in_lane` for each, and
  exited non-zero — no run since 2026-10-21 16:29 UTC was green, and the records never drained.
  `enqueue_batch` now reports such rejections (`model_not_in_lane`, `purpose_not_registered`,
  `route_id_not_in_model_pool`, `backup_after_attempts_below_lane_minimum`) as the typed
  `LLMDispatchRejectedError` (still an `LLMBackendError`), and the sweep retires the record through
  the existing bounded failure marker, so the producer's next plan (a new recipe, under the lane as
  configured now) can run the work. Retirements are reported as `retired_unadmissible` and do *not*
  count as `submit_failed`, which stays reserved for a submission that queued nothing at all.

- **The moments output reservation is sized to measured use** (`citypods/moments.py`
  `MOMENTS_OUTPUT_TOKEN_BUDGET`, 16,384 → 36,864). Jobs are sent with
  `max_tokens_mode: route_max`, so this number is only the scheduling reservation — but the
  reservation can never exceed it
  (`outputReserveFor` takes `min(this, the route's calibrated forecast)`), and it is what TPM
  admission is charged for. At 16,384 it was below real use: 12 of 19 calls on OrcaRouter's GLM 5.3
  Flash wrote more than their reservation (p90 35,313) and 8 of 16 on its DeepSeek V4 Flash (p90
  25,016), so those calls under-counted the token bucket by up to 2x (the token-budget monitor's
  `reservation_too_small`, 2026-10-22). 36,864 covers the higher p90. The budget is not in the
  moments recipe hash and `route_max` still means the provider receives the route's own limit, so
  nothing re-extracts and no answer changes; the two 16,384-output BeatAPI DeepSeek routes are now
  statically ineligible for moments jobs (`routeFitsContext`), which fails them over to OrcaRouter
  instead of letting them truncate the answer, and every model in the lane keeps a capable route.

- **Restore FFmpeg runtime package installation.** Pin the remaining host FFmpeg jobs and
  the FFmpeg source-build job to Ubuntu 24.04, matching the existing bundle's codec/TLS ABI.
  GitHub's `ubuntu-latest` migration to Ubuntu 26.04 caused `libvpx9` installation failures.
  CI's test job was already pinned separately. Workflow tests prevent build/consumer drift.
  FFmpeg bytes, pipeline versions and stored artifacts are unchanged; no backfill is triggered.

- **Uncap LLM dispatch runner submissions and optimize R6 moments routing.** Removed
  client-side `max_dispatches_per_run` throttling across all LLM lanes to rely exclusively on
  Cloudflare Dispatch v2 daily write unit budgets and ceilings. Sized R6 moments extraction
  with size-aware routing: small packets (<= 45,000 tokens) use Gemini 3.5 Flash Lite with
  high-capacity routes in backup; large packets (> 45,000 tokens) prioritize GLM 5.3 Flash,
  DeepSeek V4 Flash, and Kimi K3 with remaining models in backup, dropping ingress write units
  from 12 to 6 per job. Removed `gemini/gemini-3.1-flash-lite` from moments to eliminate
  contention with `chapter-agenda`.

- **LLM worker dispatch concurrency tuning.** Raised `MAX_ACTIVE_BUNDLES` from 3 to 5 and
  `MAX_IN_FLIGHT_LLM_CALLS` from 12 to 20 in `config/dispatch_tuning.yml` to reduce empty claim
  ticks and relieve in-flight concurrency bottlenecks when slow provider calls overlap.

- **Google Gemma-31B Gateway retries.** Send `cf-aig-max-attempts: 1` on both Google
  Gemma-31B project routes so the dispatch worker owns paced retries and sees provider failures.
  Spaced replay tests found quota refusals with default Gateway handling but none directly or
  with an explicit one-attempt header. Add validated route-level catalog overrides and retain
  provider defaults for other routes. Quotas, pacing, packing, request bodies, deadlines, and
  worker retry budgets remain unchanged. No pipeline version bump or artifact backfill.
- **CI FFmpeg compatibility.** Pin the test job to Ubuntu 24.04 so the checksum-pinned FFmpeg
  build can install its required `libvpx9` runtime during GitHub's `ubuntu-latest` migration.
  Production runner images and the FFmpeg binary/checksum remain unchanged.

- **Correlated Gemma packing feedback.** Size chat judge packets using complete serialized
  requests, including prompts, item framing, and structured contracts. Add bounded downward Gemma
  packing feedback from Google TPM-refused packets that later succeed on NVIDIA above 16k combined
  input/output tokens, scoped by model and prompt family. Preserve full input and output
  separately; this empirical rule does not reclassify Google's input-token quota or prove 95%
  acceptance. New normal producer cycles adopt the target; existing queued payloads, stored
  artifacts, provider quotas, deadlines and concurrency remain unchanged. No pipeline version bump
  or automatic backfill is introduced. Add an offline identity-checked correlation report and
  retain existing same-model quota/timeout recovery. Twenty-sample gates, bounded cuts,
  and a safety floor protect against output outliers; indivisible Gemma items remain intact for
  larger-route dispatch.

- **Recover confirmed provider response timeouts.** Distinguish the executor's own deadline from
  unclassified transport failures; count explicit HTTP 504/524 timeouts too. After two deadlines
  on a physical route, try fitting permitted
  siblings, waiting for their capacity when necessary. Persist per-job counts without spending
  the 5xx allowance; preserve Google quota exclusions and charge unknown upstream consumption.
  A nullable coordinator field needs no payload rewrite. No deadline, request-shaping, quota,
  pipeline-version, or stored-artifact change; already-failed jobs are not revived.

- **Recover Gemma packets after Google TPM refusals.** Keep per-packet Google route exclusions
  separate from size evidence and preserve the transient retry allowance for remaining routes
  of the same model. Wait for temporarily unavailable overflow capacity; report exhausted route
  recovery explicitly. Existing pins, free/paid permissions, quotas, and dispatch limits still
  apply. Add a nullable coordinator field without rewriting payloads or invalidating stored
  artifacts. No pipeline-version bump or automatic revival of already-failed jobs.

- **Gemma acceptance measurement.** Add an offline report for saved Worker events with deployment
  and time cutoffs, a response-maturity allowance, attempt deduplication, and separate model/route
  counts. Retries do not repair first-attempt refusal rates; cached input is not packet size.
  Record the #2509 deployment and initial passive quota evidence. Production behavior, queued
  payloads, artifact versions, and provider quotas are unchanged.

- **Gemma quota diagnostics.** Correlate request timing, input estimates, observed usage,
  full/cached/uncached input, response validity, gateway configuration, and bounded quota details.
  This distinguishes
  per-minute exhaustion from confirmed size refusals without logging prompts or full errors.
  Document the investigation and plan for roughly 95% AI Studio packet coverage with larger
  same-model routes handling size overflow. Packing and retry behavior are unchanged; no stored
  artifacts are invalidated or queued payloads rewritten.

- Google Gemini/Gemma dispatch now honors token-quota retry deadlines even after job retry
  exhaustion, and an in-flight success preserves an active provider cooldown. Explicit oversized
  HTTP 429 requests use sibling-route/repacking recovery instead of repeated quota waits.
- Pending Google input reservations remain charged through their lease and settle to actual input
  at response end before their token window expires. This conservatively reduces throughput on
  slow responses while preventing scheduled-start delays from releasing quota early. No schema
  migration, pipeline-version bump, stored-artifact invalidation, or catalog backfill is required.

- **Worker-side quota and per-job queue depth throttling.** Replaced client-side
  `max_dispatches_per_run` throttling with Cloudflare Worker coordinator `daily_write_units`
  and `max_queued_jobs` enforcement. Sized lane `max_queued_jobs` to approximately 4x daily
  capacity for an 800 episodes/day throughput baseline. Added cached per-batch queued count checks
  in the coordinator to prevent ingress queue flooding. A queued-only purpose index bounds
  SQLite reads to the requested lane.
- **Tags stage completion self-healing for historical LLM backfill.**
  Updated `stage_output_pointer` and `stage_is_dirty` to detect episodes with chapters lacking
  `tags_llm_recipe_hash` when tag LLM is enabled, unblocking the rate-limited historical backfill
  of 16,144 chaptered episodes while preserving completion markers for chapterless episodes.
- **Moments lane rollout expansion and source-level filtering.**
  Expanded `rollout_meeting_families` to include Planning and Zoning feeds alongside City Council.
  Pre-filtered non-rollout meeting families at the source level before archive deserialization in
  `SourcePipeline.enrich` and the global queue, eliminating 45 minutes of archive loading overhead
  across 70+ non-participating feeds. Prioritized Council and P&Z feeds first in the moments queue.

- **PR #2508 review fixes.** Preserve backlog ordering within each moments family and report
  feed-view episode counts correctly. Account conservatively for queued-purpose index writes in
  ingress, lease and cleanup row reservations. Existing artifacts remain unchanged.

- **Repair scheduled evaluations and audits.** Deduplicate H15 samples across shared sources,
  score generated transcripts from local files, bound each sample to a ten-minute POSIX signal
  budget, and save completed evidence incrementally. Native inference can delay signal delivery;
  the workflow timeout remains the outer bound. No pipeline versions change or catalog backfill
  is triggered. Judge-audit sync now uses relative paths while preserving file ownership.
- **Expose safe retirement-control diagnostics.** Report dispatch operation, HTTP status or
  transport exception category without response bodies or credentials. Retry pause, resume, and
  pause-status transport failures once; quota reservation and admission remain single-attempt.
  Retirement still fails closed when exclusive dispatch control cannot be verified.

- **Chat judge items now name the one field to answer and list the choose letters.** Each
  item carries `answer_with` (verdict, level or choice) and, for choose, its `options`; the
  sibling and adjudicator prompts say to fill only that field and to quote the deciding words
  even when nothing is flagged. In the first sibling runs Gemma put the option letter inside
  `reason` and left `choice` empty on all 265 choose items, so no choose answer was recorded.
  A chat packet's identity now includes a request revision, so a packet of the same items is
  asked again instead of being answered from an older recorded result; JEV's hashes are unchanged.

- Google AI Studio Gemma 31B routes no longer retry a saturated token minute exactly 60s after the
  last scheduled start. A new per-route `tpm_window_margin_seconds` (15 on `gemma_4_31b_primary`
  and `gemma_4_31b_secondary`) ages reservations out of the trailing-minute ledger, and out of the
  `own_tpm` cooldown, a little later, so arrival jitter cannot put two ~11k-token packets less than
  a minute apart at Google. Absent or 0 leaves every other route unchanged.
- The Worker now logs an `own_tpm_observed` event (reservation, ledger window tokens, entry ages)
  on each Google `own_tpm` 429, with no Durable Object rows, to size the margin from real data.

- **The remedy P3 chat jobs now reserve the evaluated 16,384 output tokens.** `_chat_job` sent
  8,192, which would have cut off the longest scored answers (13,455 completion tokens on
  DeepSeek). The cap is now part of each job's recipe hash; no P3 job existed yet, so no handle
  or observation is orphaned. review/51 records the runtime profile that will actually run
  (720-second Worker response limit; the slowest scored call took 162 seconds).
  `config/remedy.yml` is unchanged: admissions stay empty and `publication_mode` stays
  `report_only`.

- **The R5 pre-labelers and calibration matrix are retired (review/53 PR11b).**
  `llm_evaluation.py`, `llm_tag_review.py`, the `llm-evaluation` command, the `r5` issue handler,
  the `llm-tag-review` workflow, the pre-labeler batching/prompt in `tags.py`, its stage code,
  per-run caps and telemetry, the `topic-tags:prelabeler` and `-shadow` lanes (reservations now 8
  lanes), `tagging.evaluation` and `tagging.prelabeler` config, and the reconcile script's
  pre-labeler lane are removed. Display is unchanged: an LLM tag stays hidden and a rule tag
  shown (`tags.apply_admission`), checked against the old code on all 172,526 stored candidates
  with 0 differences in display, admission and `candidate_id`. `TAG_ADMISSION_POLICY` freezes the
  old matrix digest so no episode's tag fingerprint changes and nothing is re-opened.

- **The tag tournament and R5 benchmark are retired (review/53 PR11a).** `citypods/tournament.py`,
  `tournament_backfill.py`, `r5_benchmark.py`, `scripts/tournament_route_proposal.py`, their five
  workflows (`llm-tournament`, `r5-benchmark`, `tournament-tag-backfill`,
  `tournament-ticket-approve`, `tournament-route-merged`), the `tournament` config block, and the
  `tournament:tag`, `tournament:tag-judge`, `r5-benchmark:tag` and `r5-benchmark:judge` lanes are
  removed; `ingress_reservations.json` is now 10 lanes. The pre-labeler and R5 evaluation matrix
  are PR11b.

- **The R6 human-calibration path is retired (review/53 PR10b).** `moment_evaluation.py` (review
  ledger, 30-day warm-up, precision policy, judge observations), `moment_review.py`, the
  `r6-review` command and its issue handler, and the `moments.evaluation` and `moments.mode`
  config are removed. `MomentAdmissionStage` now applies only an explicit `manual_status`; every
  other quote stays a hidden shadow, as before. `quote_safety_gate` and `technical_video_gate`
  are unchanged.

- **The R6 judge panel is retired (review/53 PR10a).** `MomentJudgeStage`,
  `citypods/moment_judging.py`, the `moment-judge` task and prompt, the `r6-judge` lane (its
  daily write units are released; `ingress_reservations.json` is now 14 lanes), the
  `r6-moment-review` workflow and the `moments.judges` config block are removed. Display is
  unchanged (`scripts/check_retirement_display.py`: 0 differences over 172,526 tag candidates).
  The 5,075 queued R6 judge jobs were cancelled first; their stale deferred handles must be
  archived and deleted, or the next `llm-deferred-sweep` would resubmit them. The
  human-calibrated admission policy path in `citypods/moment_evaluation.py` stays for PR10b.

- **The R5 pre-labeler and R6 judge panel are switched off.** `tagging.prelabeler.enabled` and
  `moments.judges.enabled` are `false`, and the weekly R5/R6 review workflows (`llm-tag-review`,
  `llm-tournament`, `tournament-tag-backfill`, `r6-moment-review`) no longer run on a schedule
  (manual dispatch remains until review/53 PR10 and PR11 delete them). Display is unchanged:
  none of the 115 R5 calibration rows has ever qualified and the R6 policy has never admitted a
  moment, checked by `scripts/check_retirement_display.py` over all 172,526 stored tag candidates.
  Queued R6 jobs (4,835) are cancelled with PR10.

- **Correct ingress quotas in v2 stats.** Read the normalized purpose reservation map directly
  instead of unwrapping it again, restoring configured job-equivalent quotas and utilization.
  Legacy overrides without a per-job estimate use admission's four-unit minimum. Fresh ingress
  counts remain unchanged: new ledger rows since midnight UTC, excluding replays and retries.
  No extra DO reads or writes, admission changes, pipeline-version bump, or artifact backfill.

- **Clarify the three job metrics.** Actions snapshots highlight new DO job admissions,
  Worker requeues of existing jobs, and completed jobs for runner validation. New job admissions
  no longer increment `retried_today`. Existing retry totals may include pre-deploy admissions
  until UTC rollover; no historical counts are reset or guessed. No new DO counters or writes.

- **A reply cut off at its output limit now records the cap it carried.** For
  `output_budget_exhausted`, `route_failures` keeps the `max_tokens` the request was sent with
  (`last_max_tokens_sent`), the tokens the reply held (`last_output_tokens`) and the day's largest
  such reply (`max_output_tokens`), shown in `/v2/stats?detail=1`. Nemotron Ultra chapter-agenda
  calls were cut off on 2026-10-18 (40 of 51 on NVIDIA) although agenda jobs ask for the route's
  full 65,536-token limit; this says whether the model really ran to that limit or a lower one
  applied.

- **NVIDIA Gemma 4 31B goes back to one concurrency slot, and the prelabeler shadow evaluator is
  off.** With two slots the share of the route's calls that hit the 720 s limit rose from 3%
  (2026-10-17 morning) to 28% by the end of 2026-10-18, each hung call holding half the route for
  12 minutes while normal calls run under a minute. `tagging.prelabeler.shadow_enabled` is now
  `false`: the `topic-tags:prelabeler-shadow` lane (Gemma 4 26B, retired by review/53 PR11)
  produced about 160 `output_budget_exhausted` failures and empty replies on 2026-10-18.

- **Judges must give a reason, and the quote check accepts any presentation of real evidence.** New
  packets ask for `judge-answers-v2`, where `reason` is required (it was optional and 53% of the
  first 1,844 sibling answers left it empty, so there was nothing to check); `judge-answers-v1`
  still parses every reply, including those of packets already in flight. The quote check
  (`quotes.py`) now ignores case, punctuation and quotation style: a passage of at least three
  words in double, curly, guillemet, single or backtick quotes counts, as do five consecutive copied
  words with no quotes. A double-quoted passage that is not in the evidence still sinks the reason.

- **Bound idle ASR lease reads.** `max_scan` now counts every attempted claim, including
  denied reads of held or same-recipe terminal leases; `scanned` reports actual attempts instead
  of total candidates. Internal workers default to 256 probes independently of their unlimited
  claim count, with CLI > environment > backend-policy precedence for overrides. Invalid or
  negative scan limits fail clearly; explicit zero disables probing. Matrix slots
  inspect adjacent windows that advance with the Actions run number, preserving eventual coverage
  of a stable queue when each window is consumed. External owner-based rotation is unchanged.
  Exhausted scans log candidate and attempt counts; unvisited work remains queued for later runs.
  Internal shutdown flushes partial transcript batches before closing the inference process.
  No pipeline-version bump, artifact invalidation, lease-schema change, or catalog backfill.

- **LLM pending-handle reconciliation.** Fix LLM pending/submission accounting across producer
  lanes. Register both judge response contracts in the deferred sweep and preserve handles on
  local result-read/setup failures instead of treating those errors as provider failures.
  Complement terminal-feed consumption with a rotating 1,000-recipe pending audit; weekly full
  maintenance refreshes advisory pointers it has already read. Explicit missing-id proofs come
  from existing batch primary-key reads with zero additional DO row writes; only matching client
  handles are cleared, without spending provider retries. Completed results and concurrent
  replacement handles remain protected. Add a bounded manual catch-up input.

- **Producer reservation accounting.** Return temporary producer reservations without
  permanently latching exhaustion. Batched tagger and prelabeler allowances count newly prepared
  work, shadow failures/caches release their slots, and agenda checks its current recipe before
  reserving new-work allowance. Show sibling outstanding counts and room per model without
  adding persistent counters.

- **Payload-free accounting telemetry.** Retain payload-free accounting in Actions JSONL
  artifacts and job summaries: producer cap usage, unsettled reservations, closures below cap,
  per-model judge room, per-task poll outcomes, bounded audit coverage, missing-handle recovery,
  and unresolved reads. Existing lightweight snapshots now show UTC-day ingress quotas and DO
  row-budget gates. Repeated poll observations and stage no-op reuse are explicitly
  distinguished from fresh admissions and successful model outputs.

- **Release and admission invariants.** No pipeline-version bump, recipe change, blanket
  backfill, or automatic artifact invalidation. Existing admission ceilings and real
  queued/leased work are preserved. Existing exhausted failure markers are not reset; a
  confirmed missing handle becomes eligible under normal producer limits.

- **Fix October 18 workflow failures.** Remedy feedback installs its policy-model dependencies
  in both feedback jobs and the disposition/reopen commands. Stuck-job reconciliation accepts
  zero as an explicit no-minimum-age threshold, retaining lane, in-flight lease, and write-budget
  guards. Internal and external ASR workers requeue transient object-read outages as deferred
  instead of marking the claim failed. No pipeline-version changes, artifact invalidation, or
  catalog backfill.

- **The claim's route-eligibility filter now applies the same learned size gate as pacing.** Both
  call one function (`inputSizeRefusal`): the admission ratio against the larger of the configured
  ceiling and the largest size the route has accepted. The filter had kept the catalog's 1.4 ratio,
  so packets over about 10,285 estimated tokens never reached the AI Studio Gemma routes, whose
  calibrated limit was 13,605 (review/55). Enqueue-time indexing and the structural checks still
  use catalog values.

- **A claim now reads past a stuck head of the queue.** When the oldest few queued jobs for a model
  (`MAX_JOBS_PER_MODEL_CLAIM`, 4) are ones no free route can take this tick, the claim reads on
  from a per-model frontier that advances each tick, up to `MAX_CANDIDATE_LOOKAHEAD` rows in all,
  and wraps at the end of the queue. The head is still read first, so oldest-first order is
  unchanged. On 2026-10-18 the four oldest Gemma packets were over Google's static size filter
  while NVIDIA, SambaNova and OpenRouter were busy, capped or blocked, so the Google routes idled
  with about 775 packets they could run queued behind. `diagnostics.extended_scans` counts the
  extra reads.

- **`/v2/stats` says why an empty claim dispatched nothing.** `claim.last_empty_diagnostics` now
  holds the last empty claim's rejection counts and, for each route that refused on capacity, which
  limit did it (input ceiling, trailing-minute input window, requests per minute or day, token
  bucket, penalty buffer, route block) and `max_wait_ms`, how long after the claim its safe start
  is. Added after Google's idle Gemma routes took almost none of the queued packets they could run
  (2026-10-18) and the existing counters could not say why. Diagnostics only; no admission change.

- **Remedy publication, live stage (review/51 P4).** With `publication_mode: live` in
  `config/remedy.yml` (default `report_only`), the P3 publisher executes its plan: one isolated
  worktree and PR per unit of at most five decisions, manifest-limited staging, the repository
  gate on the exact tree, and stable decision markers and bindings in every body.
  `remedy-feedback.yml` turns a human merge, close or reopen into a P2 decision event (a
  rejected PR gets one refinement issue and is never regenerated on the same evidence), a daily
  reconciliation recovers missed events, and `/remedy reopen <decision_id>` lets a maintainer
  ask for reconsideration. The switch is excluded from the config fingerprint, so flipping it
  re-asks no model.

- **Judge stack PR6: probe set and weekly blind audit (data only).** Human-verified probes
  (`evals/judge/<task>/gold.json`, empty at first) are mixed invisibly into each judge's live
  packets and scored per judge, non-gating until a task has 20. A weekly audit
  (`judge-audit.yml`) puts at most 12 binary claims, chosen by expected information (adjudicator
  or judge disagreement, items near the threshold, the noisiest or newest judge, plus two
  random), to a person as child issues with every verdict hidden; Supported, Not supported and
  Uncertain answers are imported by the judge lane as one-vote `audit` judgments that queue
  adjudication and flip nothing. More than 30% Uncertain discards a task's batch, halves its
  next one and files a ticket; repeated audit-versus-adjudicator disagreement files a ticket;
  `judge-audit-promote.yml` turns a clear-cut answer into a probe PR.

- **Remedy publication planner, report-only (review/51 P4, first stage).**
  `citypods/remedy_queue.py` plans what the P3 publisher would open, update, reopen or leave
  queued within `config/remedy.yml`'s limits: at most five decisions of one city and feed per
  PR, eight PRs opened or reopened in a rolling week and eight open at once counting every
  marked PR whoever opened it, twelve directional issues, oldest-first round-robin by city,
  stable `<!-- citypods:remedy:v1:<decision_id> -->` markers and
  `fix/remedy-<city>-<family>-<hash>` branches, and no regeneration of a rejected or settled
  decision. The publication report carries it as `publication_plan` (`mode: report_only`);
  nothing is written from it yet and the publisher's behaviour is unchanged.

- **PR4 evidence gate accepted with exceptions.** Accepted on 2026-10-18 before the three-day
  observation ended; `replanned` is still high and the display comparison is owed. See
  `review/evidence/2026-10-18-judge-pr4-acceptance.md`.

- **Judge stack PR5: adjudication, quote check, calibration sample and stability probes (data
  only).** The third judge (`judge:adjudicator`, reservation 920 units, per-run cap 33 packets)
  now answers the questions the anchor and sibling contest, plus a 3% sample of those they agree
  on, at the largest context tier and from a family independent of the producer and the sibling.
  A chat judge's or adjudicator's reason must quote the evidence verbatim: the quote is checked
  mechanically and the row stored with `quote_valid` (false rows are kept, ignored as votes). 2%
  of subjects are asked again, worded differently, so the report can count each judge's flips.
  Nothing reads these judgments to decide; the calibration report (PR7) is their first consumer.

Fix chapter-locator producer accounting: check the current recipe's deferred record before
reserving a new-work slot, so cached completions and already-submitted handles do not exhaust
the per-run allowance or get blocked behind it when episode metadata is stale. Client-only
requests that have not reached the Worker still require a slot. Worker-side admission limits
remain authoritative; Worker-only replays without a client record still count conservatively.
No pipeline-version bump, recipe change, automatic invalidation, or backfill is introduced.

`/v2/stats` exposes purpose-level ingress usage and the latest 24 hourly queue/throughput
snapshots. Purpose usage reads the small `(utc_day, purpose)` primary-key ledger; hourly points
live in the scheduler singleton and are written only by hourly maintenance. Completion, failure,
and retry totals are maintained in existing scheduler writes, without scanning job history.

Consumer contract: burndown starts empty and fills at hourly maintenance. Timestamps are UTC epoch
milliseconds. Queue depth is point-in-time; ingested, completed, failed, and retried are cumulative
for the current UTC day. Outcome counters start at deployment, with no historical backfill.

- **A route whose provider keeps saying its pool is full now backs off to one call a day.** After
  an `upstream_capacity` failure the route's cooldown doubles from 60 s up to 24 hours (it was
  15 s up to 5 minutes, about 288 probes a day). On 2026-10-17 the OpenRouter free Gemma routes
  returned 116 such failures and no successes. The first success resets the ladder; gateway limits
  and unusable replies keep the 5 minute ceiling (`UPSTREAM_CAPACITY_SATURATED_*` in
  `config/dispatch_tuning.yml`).

- **NVIDIA Nemotron 3.5 Super VL routes and Nemotron 3 aliases.** Configured direct NVIDIA and
  OpenRouter routes for `nvidia/nemotron-3.5-super-vl-120b-a12b` and
  `openrouter/nvidia/nemotron-3.5-super-vl:free`, pooling under the canonical 3.5 Super key with
  inherited limits. Aliased legacy Nemotron 3 Super selectors to the 3.5 pool, upgraded the
  `judge:sibling` lane slot to 3.5 Super VL, and updated the AI Gateway probe route.

- **Gemma 4 26B is removed from the judge sibling lane.** On 2026-10-17 fewer than 40% of its
  AI Studio judge replies were usable: it falls into a repetition loop on mixed-kind packets and
  runs to the 32,768-token limit (a direct replay reproduced it in 2 of 2 replies, and a capped
  4,096-token reply still failed to parse), holding a key slot up to 12 minutes. It stays eligible
  (not dispatched) and the Google slot is Gemma 4 31B alone. Packets already queued for 26B
  still run.

- **More concurrent bundles and a second NVIDIA slot for Gemma.** `MAX_ACTIVE_BUNDLES` goes from
  3 to 5 (the `active_bundle_limit` claim counter rose from 8 to 42 in four hours while slow NVIDIA
  and overflow calls held every slot), NVIDIA's provider concurrency from 3 to 4, and the NVIDIA
  Gemma 4 31B route from 1 to 2, which leaves two shared slots for Ultra, V4.1 and overflow. Three
  overlapping NVIDIA calls all returned 200 in a 2026-10-17 test; a fourth was not testable.

- **Input-ratio estimator pooled across routes, with a longer window and no prior floor.**
  Observations are pooled per (tokenizer family, prompt family) so every route serving a model
  shares one ring of 128 samples, not 32 per route. Percentiles are used from 64 samples; from 16
  to 63 they are blended with the route prior, and from 64 the prior is a seed, not a floor
  (reservation = max(p95 x headroom, p99); admission p75; packing p95). Output reserve gets the
  same treatment. Review/55 piece 1.

- **Admission and packing use different percentiles.** The size gates (configured ceiling, learned
  bounds, Gemini minute quota, structural check) now use an admission ratio, p75 x 1.05 and no
  longer floored by the route prior; reservation and TPM accounting keep the conservative ratio.
  `GET /v2/calibration?model=` publishes the largest packet the smallest route of a model will
  admit (p95 packing ratio) and the judge sizes sibling packets to it. Review/55 piece 2.

- **Routes learn their real input limits from traffic.** Each route now keeps the largest input
  it accepted (from `usage.prompt_tokens`) and the smallest it refused for size, in provider
  tokens, expiring after 7 days. Admission skips a route for jobs at or above its refusal point
  (the drain pass re-tests it) and no longer lets a conservative configured ceiling reject a
  size the route has already served. Both show in `/v2/stats?routes=1`. Review/55 piece 3.

- **Size rejections overflow per job, not per route.** A provider "input too long" answer (or one
  request larger than the whole minute quota) now records the rejecting route on the job
  (`size_excluded_routes`) and requeues it onto a sibling route of the same model without spending
  the 5xx retry or standing the route down for other jobs. If every route rejects it, it fails
  with `input_too_large` for the producer to re-pack. Review/55 piece 4.

- **Judge no longer spends its first 12 minutes re-parsing the site config.** The dirtiness check
  asked `load_families()` for the family map once per candidate episode and each call re-parsed
  the 60 KB site config (25,283 episodes, about 0.06 s each locally, ten-plus minutes on the
  runner) before any judging began. It is now cached per path like `load_lanes()`.

- **Judge reads pending-packet records in parallel, with a bounded wait.** Collecting about 2,800
  pending records one at a time took 14 minutes on a healthy store (0.3 s each) and stalled for
  hours when runner reads to storage hung (2026-10-17). Records are now fetched by 8 workers within
  a 10-minute budget (unread ones stay pending for a later pass), each read gets a 30 s deadline so
  a stalled connection fails fast instead of waiting out 60 s socket timeouts and retries, and the
  pass logs progress and failed or timed-out reads.

- **Judge waits out a storage blip.** After three unreadable pending-packet records in a row, the
  judge pass now probes the same record every 30 seconds (at most 300 seconds per pass) instead of
  skipping every remaining record. Run 38984100770 lost a whole pass of collection (2,449 of
  2,452 markers skipped, 27 judgments) to a blip of about five minutes. If storage is still down
  after the budget, the rest keep their markers and the pass goes on.

- **Judge survives a storage read outage.** A `StorageReadUnavailable` while reading a pending
  packet's record no longer aborts the judge lane (run 38971148564 failed 29 minutes in this way,
  before it could plan or submit). The marker stays, the packet counts as outstanding, and a later
  pass collects it; after three unreadable records in one pass the rest are not tried.

- **Judge sibling Gemma capacity.** Gemma sibling packets shrink from 10,000 to 8,500 estimated
  tokens so the Worker's reservation (ratio 1.4 plus forecast output) fits AI Studio's 14,400-token
  minute budget; 10,000 never fit and stranded about 2,600 queued packets on idle keys. New
  subjects now go to the less-loaded of Gemma 31B and 26B (packets waiting, route capacity from the
  Worker's cheap `?routes=1`) and keep the judge that answered them. The sibling outstanding-packet
  limit now applies per judge model, so one model's backlog no longer blocks the others. NVIDIA's
  Gemma 31B route moves
  from 20 to 800 requests a day, held to one of its three shared concurrency slots.

- **Chapter locator overflow.** Packets above 76,000 estimated tokens now list DeepSeek V4.1 Flash
  first with Kimi K3 as its companion, so the Worker routes around Kimi's retired NVIDIA route
  (end of life 2026-10-15) instead of stalling large packets. Large requests cost five ingress
  units (daily budget 7,200); small packets are unchanged.

- **Second BeatAPI account.** Add `BEATAPI_API_KEY_SECONDARY` as the `beatapi_secondary`
  provider with the five chat routes at the primary's limits (1 call/min, single-flight, no
  top-up), doubling the BeatAPI free-chat capacity that the DeepSeek V4/V4.1/V4 Pro and GPT-6
  pools share. JEV stays on the primary account, which chat load no longer competes with.
  Requires the Worker secret.

- **Chapter locator capacity.** Raise the per-run dispatch cap from 67 to 134 and the daily
  ingress budget to 1,600 jobs, and reserve 20,000 output tokens per packet (was 16,384) so long
  chapter lists fit.

- **The judge lane's wall-clock window is its cron interval (120 minutes), not 90.** On
  2026-10-16 a catch-up pass spent its whole 76.5-minute window collecting 11,688 answers and
  stopped planning before it submitted anything. The window is now 120 minutes x 0.85 = 102,
  leaving about 18 minutes of the two-hour cadence for setup and the persistence tail. The
  run-history record used a 240-minute fallback for this lane; both now read the same value.

- **Judge packets are sized as the Worker measures them, and the judge stops outrunning the queue.**
  JEV packets were sized by each item's text, so about 45 of 110 anchor packets a run exceeded the
  route's input ceiling once the serialized request was counted, were failed by the Worker and
  returned to the planner (the 43 to 52 `LLMBackendError` and about 1,500 re-planned items a run).
  Packets are now sized from the serialized questions and the Worker's learned input ratio. A pass
  also submits only into the room under `judging.max_outstanding_packets` (anchor 240, sibling 480),
  so its share of the Worker queue (8,485 jobs on 2026-10-15) cannot keep growing. The judge lanes
  join the ingress preflight, so a Worker that is down or refusing ingress costs no planning pass.
  Records the first PR4 acceptance pass in review/53.

- **The detailed stats snapshot is metered, and route capacity has a cheap view.** On 2026-10-13 a
  review/51 evaluation polling `/v2/stats?detail=1` before every request (about 80,000 rows read
  a call, 4.65 million in three hours) exhausted the Durable Object's 5,000,000 daily row-read
  allowance, so the dispatch Worker refused every call, including the judge lane's enqueue, until
  the 00:00 UTC reset. `/v2/stats?routes=1` now returns the route inventory at a cost that does not
  grow with retained jobs, the evaluation uses it, and `detail=1` serves a cached copy for 5 minutes
  and computes at most 24 fresh snapshots a UTC day (then the last copy, or HTTP 429).

- **CivicPlus protocol-relative embed and HLS resolution.** Support protocol-relative URLs (`//...`)
  and normalize insecure or schemeless embed and stream URLs to HTTPS in `CivicPlusProvider`,
  resolving media extraction failures across CivicPlus cities (fixes #2296).

- **Document P3 route admission evidence.** Record the four selected physical routes, evaluated
  chat settings, identity and serving-family holds, and the gap between evaluation budgets and the
  current Worker caller. Runtime remains shadowed pending verified Worker evidence and admission.

- **Provider-default remedy reasoning.** Remedy admissions can now explicitly record
  `provider-default` reasoning, meaning the request omits a reasoning override and hashes only
  the route's compiled request parameters. This supports the evaluated P3 configuration without
  guessing a named provider effort; runtime routing remains shadowed until the exact routes are
  admitted.

- **P3 evaluated model parameters.** Record the settings used for Sol, GLM Flash, and DeepSeek:
  provider-default reasoning, a 900-second request timeout, a 950-second case deadline, a
  16,384-token output cap, and no temperature override. The admission schema needs to represent
  the evaluated default, and JEV needs equivalent Worker parameter provenance. P3 stays shadowed
  until exact route admission and a monitored end-to-end cycle complete; production settings remain
  unchanged.

- **Provider catalog commands: scheduled rate/removal jobs no longer reject their own trigger.**
  The `workflow_run` gate compared `workflow_run.name` to the workflow name, but scheduled
  reconciliation runs carry their `run-name` (e.g. `... (daily-due-only)`), so the first scheduled
  run failed with no explanation. The gate now matches the reconcile workflow file path, and the
  automatic jobs print the result comment before exiting non-zero.

- **P3 GitHub handoff.** Publish validated consensus proposals as human-review PRs and other
  findings as reconciled issues with per-feed include/exclude choices and a finding-level evidence
  hold. The existing issue-comment permission and P2 ledger plumbing record typed feed choices via
  `/body-disposition`. Exact route admission and reasoning gates remain required; the shadow
  configuration publishes nothing. Human review and merge remain required for feed changes.

- **P3 publication boundary.** Record the maintainer's P1 evidence acceptance and remove redundant
  evaluation and review/49 league gates from P3. Recompute consensus from admitted route-bound
  votes, rebind candidates to exact source evidence, and rerun the existing feed mutation
  validator. The daily workflow now publishes bounded proposal PRs and P2 human-disposition issues;
  production configuration remains shadowed pending exact route admission and monitored operation.

- **P3 daily Worker caller (in progress).** Adds stable-hash reconciliation for the Sol/GLM Flash
  initial pair and one DeepSeek/JEV adjudication round, with route-pinned queue-only requests and
  a separate append-only observation log. A daily GitHub Actions workflow emits report artifacts.
  Shadow mode and missing route/effort admissions keep it closed; proposal/issue publication and
  the P2 human-disposition connection remain unfinished. No production calls or feed changes were
  made by this implementation.

- **P3 report-only replay.** Added a strict local replay tool for recorded unexpected-body votes.
  It emits a new decision report and fails closed with the repository's empty route admissions;
  it makes no model calls or GitHub, storage, feed, or production-routing changes. P3 dispatch
  integration remains gated separately.
- **P3 dispatch cadence.** Recorded the maintainer's decision for a dedicated daily Worker caller,
  a shared adjudicator interface with the existing JEV wire adapter, and a physical BeatAPI route
  constraint for DeepSeek. The scheduled caller remains gated on durable P2 state and admission.
- **Worker route pinning.** Queue-only dispatch can now narrow a logical model pool to explicit
  physical route IDs. Pins cannot widen the model policy, and unavailable pinned routes do not
  fall back to another provider.
- **P3 observation storage.** Completed model responses now have a strict append-only record
  separate from P2 human dispositions. It binds the Worker recipe, request/evidence/config/policy
  hashes, route/model provenance, response and collection time; writes use the remedy lease and
  verify read-back. Pending jobs remain in the existing deferred-request registry. The daily P3
  caller and schedule are still pending.

- **Review/48 evidence-gated route removals.** After a successful weekly full catalog run, the
  managed writer rechecks exact provider/account retirement evidence and prepares a review PR for
  safe removals. It does not merge or deploy route configuration.

Connect authenticated new-route input-discovery evidence to reviewed route additions. `/apply`
proposes the largest provider-counted admitted input as `hard_input_ceiling` and raises the
operational `input_context_limit` to cover the published claim or the admitted input plus actual
generated output, while preserving the original claim and source in YAML comments and the PR.
Missing output-context claims defer for maintainer input; estimated refusals never become caps.
One successful authenticated discovery run can support the reviewed cap offer; new-route onboarding
does not require a second weekly probe.

- **P3 consensus decision engine.** Adds an offline engine for the approved Sol/GLM Flash
  initial score and single DeepSeek/JEV adjudication. It binds votes to evidence and policy
  hashes, fails closed when routes are not admitted, and renders per-feed manual-disposition
  checkboxes. It does not enable production routing, call providers, create GitHub issues or
  PRs, mutate feeds, or change stored meeting records.

- **Review/48 automatic input discovery.** The weekly catalog workflow now searches input capacity
  for newly found free routes after reachability and structured-output checks, when their AA score
  is strictly above GPT-OSS-120B. Provider parsing, v2 pause and finite quotas remain required;
  measured values are reported but never written to config. Each of up to three route sessions has
  a 96-call, 90-minute bound; routes deferred by the run limit are rechecked in later weeks. The
  weekly workflow has a five-hour ceiling.

- **Record unexpected-body consensus policy.** Document the maintainer-selected Sol + GLM Flash
  initial score and one DeepSeek V4.1 Flash + JEV adjudication round, with deterministic validation,
  explicit manual-disposition issues, and human review for every resulting pull request. Preserve
  the prompt-comparison and disagreement-diagnostic scripts, observations, reports, and separate
  maintainer feed labels under `evals/remedy/`. This records policy and evaluation evidence only;
  production routing and feed behavior are unchanged.

- **Input-first route discovery.** Normal discovery prioritizes input refinement and uses bounded
  output/combined examples rather than treating early output stopping as a maximum. Reports
  separate confirmed provider counts from estimated rejected sizes and recheck old input-size
  hints. Estimates do not create numerical refused caps or update production configuration.

- **Discovery output elicitation.** Use varied numbered rows instead of repeated identical lines
  to reduce voluntary early stops. Fence previous output/combined fixture history while retaining
  input history and budget charges. Capacity proof still uses valid provider counts and a length
  finish; prompt conformity is irrelevant. Negative-budget errors remain smaller-input guidance,
  never numerical refused caps. No production caps or configured-job behavior change.

- **Discovery generation-prompt floor.** Output and combined recovery preserve enough charged
  input for the probe prompt when shrinking output. Small reservations safely omit optional
  padding that cannot fit, and fixed-input refusals stop at the floor. Access errors defer
  without repeated probes. Typed free-tier prompt-size errors guide smaller input without
  inventing a numerical cap. No production caps or runtime-job margins change.
  Combined probes accept length replies generating at least the requested output, preserving
  actual counts separately without inferring a maximum from overfilled responses.

- **Discovery starting hints and recovery.** New-route size searches use exact provider-qualified
  LiteLLM input/output metadata as starting hints after provider API claims, reporting the package
  version and missing matches separately from measured bounds. Computed negative output budgets
  guide smaller input; natural output stops get bounded smaller-output retries. Only fresh valid
  capacity evidence establishes a lower bound, and neither case invents a refused upper.

- **Discovery token-capacity proof and convergence.** Output discovery uses consistent provider
  completion counts and a length finish independently of prescribed text. Combined proof still
  requires the full requested output. Approximate size errors guide smaller requests without
  fabricating upper bounds; clipping is rechecked and remains a lower bound. Daily/monthly
  exhaustion defers, selected axes share session time, and the five-no-response escape spans axes.
  No production limits or configured-route calibration policies change.

- **Discovery selection evidence.** Retain terminal skip reasons for explicit manual candidates,
  including absent or unverified-free routes, without bypassing eligibility or making size calls.
- **Reachability diagnostics.** Log request phase, received status and bounded transport-cause
  classes for failed new-route canaries without exposing exception text or credentials.

- Give the older unexpected-body evaluation two of three contested call slots until it
  finishes, borrowing unused slots during cooldowns and retaining retry/deadline limits.
  Persist allocation across resumes and expose scheduling reasons in evaluation status.

- Add an explicit default-off coordination bypass for the existing review/51 evaluations
  during the Worker database-read outage. Preserve local quota accounting, original
  deadlines, retry limits and one shared call lock; hold Qwen without verified capacity.
  Retain the loss of production-usage visibility in immutable attempt provenance.

- Retain a reproducible seven-model pair-agreement audit and a separate fourteen-call
  feed-context diagnostic comparing explicit membership policy with retrieved existing
  meeting titles. Preserve frozen evidence/gold, original study pauses, exact routes and
  shared call accounting. No production settings, feed rules, records or audio changes.

- Add evaluation-only GPT-OSS 120B high and Qwen 3.8 27B high to the same frozen
  60-recording body-selection comparison. Preserve existing answers, retry limits,
  original deadline and older-run priority; retain daily-token production headroom.

- Add an explicitly approved, evaluation-only Groq mode that continues GPT-OSS and Qwen
  without local daily-token gates until each route's first new provider HTTP429 or completion.
  Saved pauses survive restarts; request/minute limits, retry bounds and actual result usage
  remain. Production routes, quotas, records and audio are unchanged.

- Give patient models900 seconds per request in both local review/51 evaluations,
  with950-second case deadlines and covering pause leases. Retain Flash-Lite limits,
  original run horizons, retry allowances, all saved observations and production settings.

- Add a durable general-prompt comparison for Sol, GLM Flash and DeepSeek V4.1 Flash
  over the frozen sixty-recording set, with bounded retries and remote observation
  checkpoints. Report shared wrong agreements, extra/missing feeds and disagreements
  separately. Production models, quotas, feeds, records and audio are unchanged.

- Remove the maintainer-released Qwen outage hold from the active review/51 evaluation.
  Apply the same local token checks as GPT-OSS, preserve retries and the original horizon,
  and clear only the obsolete hold wait on resume. Production limits remain unchanged.

- Add the approved answer-free 60-recording body-selection comparison across six models.
  Frozen official evidence, masked identifiers and multi-feed answers replace suggested
  assignments. Separate feed-choice, publication-policy and insufficient-proof metrics.
  Bounded three-round retries, immutable intents/results, shared evaluator locking and
  existing quota/headroom controls preserve production settings and prior evaluation history.

- The approved varied P1 comparison now includes six models (678 questions). Gemini 3.7/3.8
  calls are discontinued because of low daily quotas; their observations and Astra history
  remain immutable. The controller and scorer exclude these models. Existing daily attempt
  caps, production headroom, timeouts and production route settings remain unchanged.
- Evaluation scoring retains hashed provenance for results outside the executing checkout.
- A separately approved one-off allowance permits five immediate additional attempts on
  exactly two full GLM and three Sol questions, capped at 25 total. Immutable manifest/pair
  binding and restart hash checks prevent broader retry expansion or refill after reset.

- **General new-route discovery.** Interpret shared chat usage and explicit size errors before
  optional provider extensions; attempt all axes without route-specific parser registration.
  Unknown response formats remain inconclusive and histories use a new parser identity.

- **Combined request discovery.** Test NVIDIA input-heavy and output-heavy context reservations
  using generated-output fixtures, exact summed refusals and explicit clipping diagnostics.
  Timeouts, early stopping and clipping alone do not establish a numerical upper cap.

- **Discovery deadline.** Align new-route discovery calls with the v2 Worker’s 720-second default
  deadline, retaining the one-hour session and token/call budgets. Clarify the manual all-axis
  input/output/combined search option; timeout failures remain inconclusive for model size caps.

- **Discovery recovery.** Preserve resumed token calibration, handle additional exact refusal
  advice and retain bounded error tails. Retry transient pause-control transport failure once
  without retrying provider submissions or quota admissions.

- **Discovery pause diagnostics.** Retain bounded control-operation and failure-category details
  when pause renewal stops a request-cap search, without response text or credentials.

- **Normalize category headings in changelog compilation.** Fragment files containing
  standard Keep a Changelog subheadings (`### Added`, `### Fixed`, etc.) are now accepted
  and automatically normalized into list items under `## Unreleased`.

- **Allow longer bounded new-route discovery.** Candidate searches can run for one hour,
  retaining original checkpoint elapsed time. Manually enabled discovery gets a three-hour
  workflow wrapper for evidence and cleanup; ordinary reconciliation keeps two hours. Per-call
  600-second deadlines and all call/token/retry ceilings remain unchanged.

- **Make resumed output discovery progress on slow routes.** Recheck an admitted lower once
  and re-test a genuine refused upper instead of duplicating the lower baseline. Recent time
  failures guide smaller retry sizes without becoming token-limit evidence. A timing estimate
  defers probes that cannot fit the remaining session. Existing budgets, input/combined rules,
  dispatch and production limits remain unchanged.

- **Preserve discovery diagnostics on hard cancellation.** Streamed discovery transports report
  throttled, payload-free progress to the local parent. Timeout results retain the last request
  phase, structural stream state and bounded counters; progress never supplies capacity proof
  or extends deadlines. Configured-job paths, provider requests and budgets remain unchanged.

- **Explain incomplete discovery output streams.** Failed streamed output probes retain a
  bounded structural preview identifying HTTP EOF, DONE, finish/usage presence and pending
  frame size. Provider error explanations take priority. Generated/reasoning text and successful
  output remain excluded; incomplete streams never establish token limits. Budgets, timeouts
  and production dispatch are unchanged.

- **Bounded streaming for new-route output discovery.** The verified NVIDIA-hosted Lightning
  route requests streamed final usage so longer generations can send data before completion.
  Incremental parsing caps stream data at 64 MiB and assembled responses at 4 MiB, requires
  complete terminal evidence, and reports bounded stream metrics. Other models/hosts, configured
  calibration, production dispatch and token/time budgets remain unchanged. Partial and error
  streams never establish size refusals; verified output retains no response preview.
  Provider stream errors retain bounded/redacted error previews and distinct failure reasons;
  long discovery failures remain journalable without changing configured-context timing bounds.

- **Review/51 P1 comparison evidence.** Retain the approved varied 60-recording challenge and
  candidate-specific pilot reports under `evals/remedy/`. The first pilot batches expose one
  repeated Dallas multi-feed miss and an unresolved GLM Flash response-name hold. These are
  regression results only: no blind-owner admission truth, feed changes or model activation.

- **Recover stalled P1 evaluation backfill (#2409).** Evaluation-only scheduling retries failed
  questions independently, waits for actual quota resets, and applies bounded route cooldowns.
  Saved diagnostics preserve original provider errors. Persistent controller status and attempt
  intents prevent duplicate successes and blind retries after interrupted calls. Gemini keys
  share one model score; Astra remains retained outside the 904-answer comparison.
  No production routes, quotas, timeouts, feeds or pipeline versions change.

- **Route-scoped output discovery controls.** Add a documented minimum-generation capability for
  the verified NVIDIA-hosted Nemotron Lightning deployment, keeping other models/hosts and
  production dispatch unchanged. Discovery requests record and enforce comparable control
  identities, keep the charged output cap, and still require actual counts and length-terminated
  verified repeated-line output. Natural early stops get explicit diagnostics and redacted
  beginning/ending previews within the existing bound. Old output fixtures remain diagnostic
  history only.

- **New-route probes separate API capacity from retrieval quality.** Successful ordinary chat
  completions with positive, consistent provider-reported input/output/total usage can establish
  admitted input sizes even when sentinel retrieval fails. Sentinel accuracy remains separately
  visible in artifacts and issues; malformed usage, refusals and errors do not establish capacity.
  Manual discovery adds an all/input/output selector so output can resume in its own bounded
  session. Existing histories remain readable, and configured-route calibration, production
  dispatch, budgets, provider pauses and activation gates are unchanged.

- **Changelog fragments and automated compiler workflow.** PRs now add isolated fragment
  files in `changelog.d/<slug>.md` instead of editing `CHANGELOG.md` directly, eliminating
  merge and rebase conflicts on GitHub when multiple PRs land in sequence. A GitHub Action
  compiles fragments into `CHANGELOG.md` under `## Unreleased` and removes them upon merge
  to `main`.

     
- **New-route size searches retain token calibration at the hard ceiling.** The input planner
  now preserves its provider-count mapping at the 1,000,000-token target instead of forcing a
  1,000,000-token local reservation, which overshot NVIDIA's actual count by about 29%. The shared
  parser accepts the recorded exact "messages resulted in" token-size refusal, including its
  narrow message-only envelope. Discovery output probes request an explicit long numeric sequence
  under the unchanged output cap; output control v2 excludes old-prompt boundary history. Existing
  input evidence stays compatible, and configured-route calibration/production dispatch are unchanged.

- **H15 eval builds provider-align sections like production, and skips ineligible samples.** The
  weekly ASR Quality Eval had produced no results since the WhisperX swap (2026-08-13): runs hung
  until the job timeout (shown as "cancelled"), then failed with `alignment section is too long`.
  For VTT/SRT the eval joined cue text and dropped every timestamp, so the whole transcript became
  one section. It now keeps per-cue windows (remapped to the served timeline) as the production
  provider-align path does. A candidate with no usable time markers is reported as skipped
  (production marks it align-ineligible and re-transcribes) instead of failing the run, and the
  sampler leaves out episodes production already marked ineligible. Audio downloads get a 15-minute
  wall-clock deadline, and the evaluate step a 100-minute timeout so a stall reports as a failure.
  
- **torch 2.8 advisories recorded as accepted risk (#2318).** WhisperX pins `torch~=2.8.0`, so
  Renovate's torch security PR (#2298) can't resolve. review/22 records why the advisories don't
  reach our code paths and when to revisit (re-review by 2027-01-12); replacing WhisperX alignment
  with the MMS_FA aligner is parked in the review/11 §6 deferred backlog.
  
- **Shared request-cap discovery parsing now includes NVIDIA chat endpoints.** New-route input
  and output searches reuse the strict chat usage parser, including NVIDIA's documented completion
  reasoning counts. Exact chat/vLLM input-size refusals and typed output-field upper bounds can
  establish refused sizes; quota errors, character estimates, lower-bound counts and conflicting
  numbers remain inconclusive. Groq/OpenRouter discovery parser versions advance for the shared
  refusal contract. Combined-token semantics remain deferred. No configured-route calibration,
  provider quota, production route, request-budget or automatic publishing settings change.

- **Provider discovery frames SSE bytes before decoding UTF-8.** Structured canaries no longer
  let Requests' inferred response charset and Unicode line splitting split a valid JSON event
  inside reasoning text. Diagnostics record library/runtime versions, whether the failed event
  had its blank-line terminator, legacy Unicode splitting hazards, and a bounded, secret-redacted
  base64 byte excerpt for malformed JSON or invalid UTF-8. Request budgets and deadlines are unchanged.

- **Provider discovery malformed-SSE diagnostics.** Structured canaries now record response
  content type and encoding, SSE data-line counts, a bounded escaped preview around the parser
  failure, and JSON parser location. They also report whether a diagnostic UTF-8 re-decode would
  parse the event, without changing the existing parser verdict. Full bodies and credentials remain
  excluded.

- **Renovate can install Python for pip-compile again.** #2301 set Renovate's pip-compile
  `constraints.python` to a bare `3.12` so its requires_python filter would work. The same value
  picks the Python the hosted app installs, and a bare `3.12` names a build that doesn't exist, so
  every lock update since failed (`install-tool python 3.12`, then `spawn pip-compile ENOENT`).
  #2298/#2299 ended up as empty commits. It is now a full patch version (`3.12.15`), which both uses
  accept; Renovate keeps the patch current (automerged), and `python_lanes.py` checks its
  `major.minor` against the ASR version file.

- **Renovate's pyproject.toml exclusion survives GitHub security alerts.** The file-level
  `enabled: false` rule from the previous fix did not hold for GitHub-advisory PRs: Renovate appends
  its alert rules after ours with `force`, which re-enabled the pep621/poetry deps, so #2298/#2299
  kept raising `pyproject.toml` floors. The pep621 and poetry managers are now disabled outright,
  so `pyproject.toml` is never extracted; the generated `constraints/*.in` remain the only path.

- **Renovate leaves pyproject.toml to the lane inputs.** The first hosted run after per-lane
  locks showed the pep621 and poetry managers also reading `pyproject.toml` and raising its floors
  on security fixes (`torch>=2.0` -> `>=2.13.0`), which would leave `constraints/*.in` stale and
  fail every such PR. Renovate now ignores `pyproject.toml` (the `.in` files carry it). The
  pip-tools and Python constraints moved into a pip-compile-only rule, because as globals they
  reached the npm deps (an "invalid constraint" warning). Python is now given as a bare `3.12`,
  the only form Renovate's requires_python filter matches. `python_lanes.py` checks that pin
  against the ASR version file.

- **Renovate tracks every Python lock, one lane at a time.** Each `constraints/<lane>.txt` now
  compiles from a generated `constraints/<lane>.in` (`scripts/lane_inputs.py`, from
  `pyproject.toml`), because Renovate's pip-compile manager reads current versions from only the
  first lock that shares a source file, which was `asr.txt`, so litellm never got a PR. Renovate
  now manages the four locks: the LLM stack (litellm, instructor, pydantic, openai, tiktoken) is
  lock-bumped as soon as a release is 3 days old and automerged on green CI; releases whose
  `requires_python` excludes the lock's Python are skipped; security fixes (GitHub and OSV
  advisories) open at once; and Python bumps and the monthly full lock refresh wait for
  Dependency Dashboard approval.

- **Review/48 new-route discovery timeout.** Increase the hard deadline for an individual
  new-route size-discovery call from 120 to 600 seconds so slow large-input requests can return
  provider-counted usage or a typed size refusal. Timeouts remain inconclusive. The 20-minute
  session and other request, response and provider-pause bounds remain in force; incomplete
  no-response retries are preserved as uncertain evidence. Configured-route calibration remains
  at 120 seconds.

- **Python versions live in two files, with a compatibility gate.** Every workflow's
  `actions/setup-python` now reads `.python-version` (3.14) or, for the ASR stack,
  `.github/python/asr/.python-version` (3.12) instead of 65 literals. `scripts/python_lanes.py` maps
  each version file to the constraints its jobs install and fails on literal pins, on `asr.txt`
  installed off the ASR Python, and on Modal/Beam/audio-runner/lock-compile Pythons that disagree
  with the ASR file. `python-compat.yml` dry-run installs every lane on its own interpreter, wheels
  only, so a Python or dependency bump that cannot install fails on the PR.

- **Review/48 size probes reserve room for reasoning.** With no compatible history, output probes
  now start at 16,384 tokens, and combined probes at 18,432 total tokens (2,048 input plus 16,384
  output). Input probes retain their 16,384-token output counterpart. This lets reasoning models
  complete output and combined verification instead of repeatedly ending at a 256-token ceiling.
  Typed counterpart refusals still reduce that fixed size and create a separate control history;
  aggregate output budgets are unchanged.

- **Constraint headers Renovate can parse.** `scripts/compile_constraints.sh` now pins
  `pip-tools==7.6.2` (was 7.4.1). Older pip-tools under click 8.3+ wrote bogus options
  (`--cert=None`, `--no-index`, `--pip-args=None`, ...) into each `constraints/*.txt` header, and
  Renovate's pip-compile manager rejects unknown header options, so the locks could not be tracked.
  The recompile changes only the four header lines; every pinned version is unchanged.

- **Review/48 structured SSE framing.** Structured-output checks now parse complete server-sent events
  and join repeated `data:` fields according to the SSE format before decoding JSON. The existing
  128 KiB cumulative event-data bound accommodates complete reasoning-heavy responses while keeping
  streamed evidence bounded; multiline gateway responses no longer appear malformed because one
  event spans several data fields.

- **Review/48 high-first request-size search.** New input searches begin at 500,000 tokens, halve
  after a typed size refusal down to a 2,000-token floor, then grow by 50% to the 1,000,000-token
  hard ceiling. Once both admitted and refused bounds exist, the planner bisects them to the existing
  0.5% goal. The per-candidate input allowance is 8,388,608 tokens and the maintenance-run cap is
  16,777,216; a ceiling pass remains a lower bound. Output authority is unchanged.

- **Review/48 first live new-route discovery gate (#2223).** A maintainer can manually select one
  exact new `provider/model` candidate for bounded request-cap discovery after free eligibility and
  reachability checks. The workflow requires the existing v2 provider-wide pause; authenticated
  `/apply` retries remain supported. Broad weekly discovery stays disabled pending review of the
  first route's evidence. Unknown quota scope remains labeled unknown; the bounded canary makes no
  quota inference or automatic configuration change.

- **Review/48 structured-probe diagnostics.** New-route JSON-mode checks retain bounded HTTP error
  and failed-completion previews, provider request IDs, stream and content sizes, usage counts,
  finish reasons, and diagnostic codes. Discovery attempts also report response-shape states and
  preserve valid provider-reported token counts when malformed content prevents admission. Failed
  attempts include a 128-character escaped provider error or model-text excerpt when available,
  after prompt and credential redaction. Probe requests go directly from GitHub Actions to provider
  APIs, so they are not expected in Cloudflare AI Gateway logs. Successful model text and complete
  response bodies are not retained.

- **Route-removal confirmation.** Before a retirement proposal, the workflow now makes a second
  independent request to the exact route/account after the initial definitive retired/not-served
  signal. Only a repeated verdict qualifies; a reachable, rate-limited, timed-out or ambiguous
  confirmation defers that route. The proposal records the confirming account, HTTP result and UTC
  timestamp. Removal publication remains behind its separate recovery-canary activation gate.

- **Single-model output-limit retry ceiling (review/49 dispatch requirement 1).** A Worker job
  pinned to one model with no backups (every `per_model` judge lane) now gets one retry, set by
  `MAX_SINGLE_MODEL_OUTPUT_BUDGET_RETRIES`, when its reply stops at the output limit. It previously
  drew on the 8-retry upstream budget, and the same cut-off recurred on the same model. The job then
  fails to its producer, which re-plans it. Jobs that can move to another model keep the upstream
  budget.

- **New-route discovery foundation.** Adds an offline-tested input/output/combined-cap planner
  with strict 0.5% admitted/refused brackets, actual-count mapping, finite escape budgets, charged
  checkpoints and authenticated partial-run evidence. A separate typed discovery transport
  preserves existing Worker context admission. Provider callbacks fail closed on unsupported
  refusal/combined semantics. Shipped in #2273 without workflow integration, live probes or runtime
  limit changes.

- **New-route discovery reporting and retry integration (review/48 §8.13).** Connects bounded
  input/output/combined searches to newly reachable candidates, reports API claims and empirical
  brackets in the rolling issue, and lets an authorized `/apply` queue an authenticated next-day
  retry that resumes compatible evidence. The retry command makes no provider call. If one size
  probe gets no usable transport response, it can make up to five total same-size sends, each with
  a fresh charged attempt. Five unanswered sends report uncertainty without claiming a cap; reports
  include per-attempt diagnostics when multiple sends were needed. Workflow activation remains
  disabled pending #2223; configured-route recurring maintenance and automatic cap publication
  remain out of scope.

- **Fix Groq TPM rejection parsing.** The typed parser now accepts the provider's explanatory
  comma after the requested-token count while still rejecting malformed grouped numbers. A
  regression fixture matches the full live response shape.

- **Provider catalog scope clarification.** New-route discovery retains an admitted/refused
  input/output/combined request-cap search with strict 0.5% refinement and resumable maintainer
  `test again` decisions. Periodic quota/burst/refill characterization and automatic runtime
  ceiling publication are Deferred under review/54; existing dispatch adaptations remain intact.
  The new discovery contract is L2, not yet integrated into the live workflow.

- **Provider context canary diagnostics.** Context evidence now records a bounded reason code,
  HTTP/provider error classes, admission/request/first-byte timing, response media type and byte
  count, pause/drain state, and parsed Groq request/token-rate/Retry-After headers. Scheduled runs
  remain body-free; manual artifacts retain a sanitized HTTP error-body excerpt capped at 4 KiB,
  with the active credential and generated prompt redacted. Successful bodies, prompts, completions,
  credentials and arbitrary headers remain excluded. Unknown results still cannot change context
  bounds or dispatch behavior.

- **Context probes use a provider-neutral bidirectional search.** Typed size rejections downshift
  before a passing sample and then refine against provider-counted success; typed rate rejections
  remain separate and honor the matching quota reset. Manual untyped 429s get one same-size retry
  after cooldown; a repeat defers without creating a size bound. Groq is the first adapter with a
  numeric TPM rejection parser. Unknown provider errors remain inconclusive, and probes cannot
  change configured TPM or Worker authority.

- **Prepared reusable manual context canaries (#2221).** Main-only manual dispatch selects approved
  routes/dimensions and bounded call/token ceilings. A separate durable weekly allowance preserves
  charges across reruns and outages; provider quota and existing activation remain binding.
  Failed manual runs retain diagnostic artifacts and preserve the original error if cleanup
  also fails. Manual evidence cannot enter scheduled cap-offer history. No automatic cap changes or backfill.

- **Prepared manual Groq input stretch.** A separate server-owned manual ceiling of
  16,384 provider input tokens enables bounded probes above the current 6,986-token success.
  Scheduled probes remain capped at 8,192 and ordinary jobs at 7,125. The PR does not dispatch
  provider calls or deploy the Worker.
  
- **Fix: recovery test injection stays synchronous (#2258 follow-up).** The isolated harness
  computes its catalog digest before installing its fault wrapper, preventing other requests
  from encountering that wrapper across an async yield. Production coordinator behavior and
  recorded sequential recovery evidence are unchanged; no backfill.

- **Prepared reviewed input calibration pilot (#2221).** Enables one verified free Groq route
  through normal scheduled deployment, with at most six weekly input calls, 8,192 input and
  256 output tokens per call. Output and broader rotation remain disabled pending separate
  evidence review. Existing quota/pause admission applies; no cap changes or backfill.

- **Verified isolated rescue recovery (#2220).** The unchanged production coordinator repaired
  legacy indexes, rolled back an injected mutation failure and resumed across a real Cloudflare
  instance reset with retry counters preserved. Temporary resources were deleted. Combined with
  ordinary-run audit evidence, this records the approved recovery acceptance; removal activation
  remains separately reviewed. No production behavior change or backfill.

- **Prepared independent remedy reviewer candidate (#2253).** The existing free NVIDIA Kimi K3
  route exposes explicit maximum-reasoning controls for evaluation. Production defaults, routing,
  quotas and admissions are unchanged; qualification remains evidence-gated. No backfill.

- **Prepared resumable local remedy evaluations (#2251).** Publishes immutable per-job
  checkpoints, explicitly resumes completed observations, and preflights physical-route daily
  capacity with retry headroom. Local timeout controls preserve existing defaults; production
  limits, admissions, feeds, records and audio are unchanged. No backfill.

- **Prepared review/51 P1 capability prerequisite (#2247).** Allows explicit high/max compiler
  levels and Gemini 3.7/3.8 high-effort controls without changing default requests or route choices.
  Adds ten grounded, maintainer-reviewed Denton holdout cases. No model is admitted; local live
  evaluation uses the existing `citypods-spike` quota ledger. Native Gemini thinking controls
  replace the rejected OpenAI-only field; model qualification remains pending. No catalog/audio
  backfill.
  
- **Fix: judge planning is bounded by the run caps (review/53 PR4 dry run).** A pass planned
  every candidate episode, reading each transcript, before submitting anything; on the cold
  backlog the dry run overran the lane window. Planning now stops (recent first) once the run
  caps' worth of items is planned (packets left times the fullest packet) or the stop signal
  fires; episodes it did not reach stay dirty and are never counted complete. A dry run now spends
  the run caps like a real pass. A moment meeting too large for one judge packet is split by
  candidate (both `choose` items together) instead of skipped: the dry run skipped 481 such units,
  every meeting over 7 candidates for the Gemma sibling and over 19 for JEV. The judge lane now
  runs one pass across every source (newest dirty episodes anywhere first) instead of one per
  source, which let the alphabetically first sources spend the whole run's caps.

- **Prepared remembered-decision report (review/51 P2c3a).** Adds an explicit local comparison
  mode for saved histories and reviewed case projections. Unchanged watch cases recommend quiet;
  newly related recordings stay pending in the same case. Material proof changes, missing evidence,
  conflicting history and changed config remain visible. Local report publication is atomic,
  preserving the prior complete report if replacement fails. No scheduled alerts or feeds change.
  
- **State restore path confinement and scoped tombstone hardening (#1972).** Hardens
  `citypods.statesync` to strictly confine state file downloads, replacements, and tombstone
  deletions within `state_dir`. Validates that all remote and local manifest object keys and
  tombstones are normalized, non-escaping relative paths with approved JSON/JSONL suffixes,
  rejecting invalid manifests during sync. Enforces resolved filesystem containment and blocks
  symlink traversal so existing symlinks cannot be used to escape or modify files outside
  `state_dir`. Restricts tombstones during scoped restores (`only_paths` / `only_prefixes`) to
  exact requested scopes, and introduces an `apply_tombstones: bool = True` parameter to support
  clean download-only contracts for read-only reporting consumers.

- **LLM dispatch: quarantine routes on authentication and credential failures (#2027).** Classifies
  HTTP 401 Unauthorized, HTTP 403 Forbidden, and invalid API token bodies as `route_unavailable`
  with account scope in `workers/llm-dispatch-v2`. Rather than falsely blaming queued jobs as
  request defects and permanently failing them, the coordinator refunds reserved capacity, requeues
  the jobs under the upstream capacity retry budget, and stands down all sibling routes sharing
  the provider and account for six hours so healthy providers drain the queue while the credential
  is investigated.

- **Prepared trusted decision actions (review/51 P2c2b).** Validates the dedicated approval
  command against trusted author/permission snapshots, fresh evidence and current history.
  Interrupted delivery retries reuse the stored event; conflicting commands/history fail closed.
  No production runner, workflow activation, feed changes or alert suppression.


- **Fix: `enrich --lane judge` rejected as an unknown lane (review/53 PR4 dry run).** `build()`
  kept a hand-written lane allowlist beside `LANE_STAGES` and missed `judge` (the same bug `tag`
  once hit); it now validates against `LANE_STAGES`. The judge lane is also marked scoped, so it
  takes the foreign-block-preserving merged push and skips the full-run reconcile, and gets the
  mid-run checkpoint push like `tag`.
  A transcript whose read exhausts the storage retries now skips that episode for the pass
  (counted as `texts_unavailable`, kept incomplete) instead of aborting the lane.

- **Judge stack shadow on (review/53 PR4).** `judging.enabled: true`: the two-hourly judge lane
  now judges tag and moment candidates with JEV and one independent sibling and records judgments
  only (no display, admission or publication change). Reserves 920 ingress units for
  `judge:anchor` and 2,400 for `judge:sibling` (total 16,506 of 25,600); the adjudicator's
  reservation follows with PR5.

- **Search index HTTPS enforcement, origin-relative shards, and client pacing (#2205).**
  Enforces HTTPS for the production custom domain `www.citymeetings.fyi` while preserving
  HTTP for local development. Emits origin-relative shard URLs (`/data/search/{city}.json`)
  in `manifest.json` and decouples search checkpoint hashes from hosting scheme and hostname,
  allowing full checkpoint reuse across base URL protocol transitions without re-extracting
  sidecars. Sanitizes feed and committee labels in search dropdowns and records by stripping
  selector wildcard syntax (`*`, `on *`) and city name prefixes. Paces client-side search shard
  downloads to 4 concurrent workers, debounces result rendering with `requestAnimationFrame`,
  and dynamically scopes the body filter dropdown to bodies present in the selected city.

- **Guarded decision persistence (review/51 P2c2a, #2237).** Adds source-scoped append and
  reconstruction helpers using existing storage APIs. A held remedy maintenance lease is required
  for writes; existing events and uploaded content are verified. Corrupt history fails closed,
  identical retries avoid repeated uploads, and temporary files are cleaned. No production caller,
  workflow activation, scan suppression, feed/audio change or historical decision import.

- **Renovate customManager schema normalization (#1279).** Migrates `managerFilePatterns` to
  canonical `fileMatch` in `.github/renovate.json5` custom managers, resolving Renovate
  configuration errors and unblocking the Dependency Dashboard.

- **Agenda PDF character map and corrupted glyph recovery (#2061).** Adds structural detection
  for corrupted PDF native text extractions caused by missing or damaged ToUnicode font encodings
  (e.g. literal glyph-name sequences like `/i255`, repeated replacement characters `\ufffd`/`ÿ`,
  and low alpha-word ratios). Corrupted native extractions are flagged suspicious, bypass
  false-positive short notice acceptance, trigger OCR fallback, and reject with durable diagnostic
  `corrupted-native-text` if OCR is unavailable. Strips stray bullet glyphs (such as corrupted `Å`
  prefixes) from candidate titles while preserving genuine Unicode names. Pipeline version
  remains stable (`AGENDA_TEXT_QUALITY_VERSION = "3"`).

- **Judge stack: shadow judging package, stage and workflow (review/53 PR3).** New
  `citypods/judging/` (task-spec registry with `tag` and `moment` tasks, evidence tiers T0-T2,
  per-entry family independence, JEV systemone and sibling chat backends with one
  `judge-answers-v1` contract, deterministic packing, an append-only judgment ledger in a new
  `judging` record block owned only by the `judge` lane, with pending recipe pointers so packets
  span a source's episodes, a runner with T2 escalation and a 5%
  all-tier sample, and a report), `JudgeStage` in a new `judge` lane, and
  `.github/workflows/judge.yml` (every two hours, with a submit-nothing dry run). JEV jobs carry
  `inputs.systemone` through the Python dispatch path. The capacity calculator gains
  `--judging`. Nothing runs until `judging.enabled` (PR4); shadow mode changes no display,
  admission or publication field.

- **Decision memory foundation (review/51 P2c1, #2231).** Adds strict immutable, source-local
  decision events and offline causal reconstruction. Repeated deliveries deduplicate; missing
  parents and conflicting histories remain blocked. Keep-watching stays pending and preserves
  recording references. No storage writes, scan suppression, model admission, feed changes or
  artifact invalidation; unchanged-watch suppression is reserved for later audit integration.

- **Judge stack configuration (review/53 PR2).** Adds JEV as a dispatch route
  (`beatapi_jev_1_13_free`, `api_shape: systemone`, `/systemone` under `custom-beatapi`, 58,000-token
  ceiling) and makes the five BeatAPI chat routes yield to it. Registers lanes `judge:anchor`,
  `judge:sibling` (Gemma slot, Nemotron 3 Super slot with Qwen3.8 eligible but not dispatched) and
  `judge:adjudicator` (GLM 5.3 Flash, DeepSeek V4.1 Flash), all `per_model`, with daily caps for
  800 meetings a day and zero reservation until judging is enabled (PR4). New `llm_families` map
  (every lane model must have a family), `judging` switches (disabled), lane `eligible_models` and
  `slots`. Chat-only tooling (catalog health canary, context scan, rate probe, live gateway probe)
  now skips non-chat routes so it never sends JEV a chat completion.

- **Coverage verification counting correction.** Post-merge retained replay uses actual CLI
  defaults: 28,594 placements and 1,189 unassigned entries, rather than the old helper’s
  29,384 / 411. Global bid/purchasing exclusions were missing from that helper. No production
  rules, records, identity, stage version or backfill changed.

- **Historical evidence closeout.** All six carried Fort Worth/Dallas cases have explicit
  maintainer-approved limited-evidence dispositions. Raw records, audio and feed assignments
  are unchanged; missing independent proof remains documented and new evidence can reopen them.

- **Batch feed lifecycle dispositions for 50 inactive and historical feeds.** Marks 33 concluded
  temporary committees, task forces, and restructured bodies as `retired` and 17 inactive
  standing boards or intermittent series as `dormant` in `config/feeds/*.yml` per review/37 and
  review/51, resolving feed-health stale incidents across cohorts #1599 and #2148.

- **Complete source body-coverage report (#2216; PR #2215).** Opt-in audit JSON includes retained
  recordings and current observations, exact source-local identities, selector matches, policy
  proof, conflicts and unknown completeness. Report mode skips canonical state synchronization,
  timeline/audio diagnostics and GitHub reconciliation. Existing alerts and feeds are unchanged;
  persistent reviewed dispositions and activation follow separately. No stage versions changed.

- **Provider catalog Slice 5 adaptive context calibration (#2209; PR #2218).** Adds offline-tested
  provider-count search, bounded weekly orchestration, authenticated 90-day histories and exact
  reviewed `/apply` input/output cap choices. Groq input and OpenRouter input/output chat parsers
  opt in; every configured free route has support or an explicit unsupported case. Native Gemini
  and BeatAPI JEV counts cannot become chat capacity proof. Prompt correction uses actual counts;
  refinement is exactly 0.5% or 128 tokens, with no added blanket cap margin. A cancellable
  subprocess bounds one admitted call to 120 seconds/four MiB without retries. Failed or ambiguous
  attempts retain quota charges, and ordinary reconciliation allowances still bound experiments.
  Experiment ceilings cannot lower existing larger caps. Cap publishing reauthenticates fresh-main
  evidence, requires explicit choices and preserves unrelated YAML and production guards.
  Server route activation remains empty and output disabled; no live probes, production config
  changes, deployment, pipeline-version bump or completed-artifact backfill. Input/output canaries,
  recurring activation and removal recovery acceptance remain separate gates.

- **LLM dispatch: `systemone` API shape, `request_path` and `yields_to` (review/53 PR1).** Routes
  may declare `api_shape: systemone` (BeatAPI's JEV judge endpoint) with a per-route
  `request_path`; a new `api_shapes.js` builds requests and checks replies per shape, and the chat
  shape is the existing code unchanged. JEV's oversize `503 processing_failed` (at least 85% of the
  route ceiling) now fails the job instead of retrying it. `yields_to` lets a route step aside while
  a named route has queued work, without ever failing the held job as unroutable. Non-chat routes
  are Worker-only in the Python catalog. No route uses these yet; PR2 adds the JEV route.

- **Provider catalog Slice 5 quota-admission prerequisite (#2209; PR #2214).** The existing authenticated
  reservation API supports bounded weekly context sessions and single-use token/request admission;
  opt-in pause status exposes advisory allowance and verified quota scope. Admission atomically
  charges route and weekly ledgers before permission, denies replay and leaves ambiguous attempts
  charged across outages/recreation. Clustered weekly storage bounds reads and cleanup, with
  optional row-budget fencing and an increasing run-id watermark. Typed Python methods reject
  malformed permissions and never retry. The route allowlist is empty and output is disabled;
  adaptive calibration, live canaries and recurring activation follow separately. Ordinary
  request-only reservations and measured-cap policy retain their behavior. No production config,
  pipeline-version bump or completed-artifact backfill.

- **Keep paused-route sizing coverage independent of production config.** The prelabeler regression
  uses explicit paused/live fixtures after Gemma's approved reopening, and verifies both rejection
  of a paused route and no sizing route when every leg is paused. Runtime policy is unchanged.

- **Reopen three Gemma routes at 20 RPD (maintainer decision, 2026-10-09).** OpenRouter's free
  Gemma 4 31B and 26B routes and NVIDIA's Gemma 4 31B route resume ordinary dispatch eligibility
  for limited health observation and eventual context calibration. The earlier 429 and shared
  concurrency concerns remain monitoring targets; recovery is not yet proven. The existing
  scarce-quota health cadence and quota guards apply. No lane, token-bound or concurrency change,
  live probes, manual deployment, pipeline-version bump or completed-artifact backfill.

- **Provider catalog Slice 4: bounded rate maintenance (#2200; PR #2201).** Authenticated successful
  scheduled artifacts retain scoped positive evidence for 90 days, with six independent runs
  per metric. Only attempted scopes affect consecutive-run evidence; unrelated and manual scans
  preserve pending offers. Daily early checks use bounded current-day counter reads through
  `/v2/stats?rate_failures=1`, with no job scans or storage writes. Opposite-direction proposals
  wait while either is open; retained merged bot branches do not block later maintenance. Proven tightening prepares a reviewed PR; increases require an exact `/apply`
  selection. Unknown scope, missing artifacts and account mismatches defer. Existing numeric
  rate scalars are the only editable fields; greater-than-50% tightening is flagged. Optional
  sampling shares the three-request/900-second allowance with existing verification and preserves
  pause, quota reservation and final cooldown. Today's UTC failure bucket can schedule one early
  observation per route/day. No context, concurrency, paid policy, lane, pipeline-version or
  completed-artifact changes; removal activation still requires its recovery canary.

- **Recovery-canary telemetry prerequisite (#2198).** Existing Worker stats expose committed
  catalog-rescue progress from the scheduler row; opt-in Python telemetry correlates persisted
  structural audits and submission decisions using recipe fingerprints. Audits report preserved
  retry/schema state without prompts, model output or payload keys. Existing telemetry artifacts
  carry evidence through normal runs; missing observations cannot authorize removal activation.
  No additional queue scans, storage writes, admission changes, pipeline bump or artifact backfill.

- **Provider catalog apply rebuilds use current lane settings (#2196; PR #2197).** Additions/paid preparation
  parses its freshly read site-config snapshot rather than the process-level lane cache, so a
  changed-main retry honors the current free-primary pool and backup opt-out. Existing permission,
  evidence, quota and managed-publication gates are unchanged. No pipeline bump or artifact backfill.

- **Provider catalog Slice 3b: dormant removals and lane repair (#2192; PR #2193).** Fresh complete-catalog
  absence and exact unchanged-route retirement proof must agree across serving accounts. Preserve
  surviving pools; promote only existing free, unpaused backups, and hold back removals without a
  safe replacement. Narrow YAML edits clean dependent backup thresholds and reasoning fields while
  preserving unrelated settings/comments. Managed removal proposals rebuild from main and flag
  primary changes. Live preparation/publication remain disabled pending recovery-canary acceptance
  and a separate reviewed activation change. No queued-job policy rewrite, pipeline bump or
  completed-artifact invalidation.

- **Provider catalog Slice 3a structural rescue (#2190; PR #2191).**
  Dispatch failed-job poll/feed responses carry nullable structural reason/catalog fields;
  legacy failures remain generic. Python preserves recognized metadata, and deferred terminal
  cleanup fences the responding handle against the snapshot's backend/ref and current stored
  record. Bounded queued-job rescue unlocks declared backups when primaries cannot structurally
  run; temporary pauses/quotas do not trigger failure. Structural recovery audits before deleting
  a matching handle, preserves retry/schema-correction counts and gates repeat submissions on a
  new fitting route generation. Prelabeler work rebatches retained subjects against current bounds;
  even a singleton must fit the combined reservation before dispatch. Batch preparation reuses
  recovery context/marker reads; immutable catalog digests are cached before serialization.
  Rescue reuses the existing queue index and persists bounded progress atomically, including
  across quota outages and DO recreation. Coordinated client/Worker activation remains a gate;
  removal automation stays gated on deployment and recovery canary.
  No pipeline version bump or successful-artifact invalidation.

- **Provider catalog Slice 2b: explicit keep-paid PR preparation (#2187; PR #2189).** `/apply` rechecks
  selected physical routes under existing pauses/quotas and requires unchanged route evidence plus
  fresh `not_entitled` proof. Narrow edits set `free: false` and acknowledge the exact upstream;
  guards preserve free primary pools across a batch and defer acknowledgements that would hide
  another free account route. Paid selections survive outages until fulfilled on main; fulfilled
  choices are no-ops. Removal remains gated on deployed rescue, and legacy shadow promotion is
  superseded by review/53 graduation (maintainer decision 2026-10-08). No live calls, runtime config
  edits, deployment, pipeline bumps or stored-artifact invalidation in this implementation PR.

- **Provider catalog Slice 2b preparation: disabled shadow lane can be retired (#2187).**
  Builds resolve the prelabeler shadow lane and its dispatch cap only when shadow execution is
  enabled; disabled shadow work is excluded from ingress preflight. Removing that lane after
  promotion no longer breaks builds. An enabled missing lane still fails loudly. Paid decisions
  and shadow promotion remain pending implementation; no lane/config changes, live calls,
  pipeline version bumps or stored-artifact invalidation occur in this preparation.

- **Provider catalog Slice 2a: authorized additions/ignore PR preparation (#2179).** `/apply` reads
  current rolling issue selections, rechecks selected candidates under provider pauses and budgets,
  and prepares one managed PR with narrow YAML edits, both compilers and in-job contract tests.
  V3 issue state binds catalog/route evidence to logical identity and lanes; legacy proofs remain
  advisory. Missing identity, compiler-required context bounds, stale proofs or quota defer only
  the affected addition. Paid/shadow choices remain gated for Slice 2b. Shared account capacity is
  not copied into independent route limits; paused BeatAPI routes and backup tiers are preserved.
  No route changes in this PR, live probes, pipeline/recipe version bumps or artifact backfill.

- **review/53: judge stack build spec for tags and moments.** One development-ready PR series
  (review/49 P1 to P5 and P7): a `systemone` Worker transport for JEV, `yields_to` for BeatAPI chat
  routes, judge lanes (anchor, sibling, adjudicator) reserved for 800 meetings a day, shadow judging
  of both tags and moments, adjudication with a calibration sample and quote check, the weekly blind
  audit, a calibration report, per-task graduation PRs, and retirement of the R5 pre-labeler,
  packet, benchmark and tournament flows and the R6 judge, human calibration and review workflow,
  and league-governed lane repair extending review/48 §8.6 (bench promotion with invariants and a
  trial period instead of first-backup promotion). It also aligns the series with review/48 Slice 3a:
  yield and backup terms stay out of the structural fit, judge lanes declare no backups, judge
  packets recover by rebatching, and retirements cancel queued work before removing routes.
  review/49 records the approved judge and adjudicator split. Design only.

- **Provider catalog adaptive context calibration design (review/48 §8.10).** Accepts separately
  reviewed conservative output caps and sequences calibration after bounded rate maintenance.
  Records provider-reported token-count feedback, 50% exploration, bracket refinement and 10%
  boundary revalidation, with trusted bounded history and explicit config review. Slice 5 remains
  L2 pending exact budgets and implementation contracts. Design only: no live probes, runtime caps,
  deployments, pipeline versions or stored artifacts change.

- **Allow static search indexing 120 minutes per run**, with a 150-minute search job timeout.
  Preserve record checkpoints and the four-hour cadence; expose completion/deferred progress
  in Actions logs as well as the job summary. No audio or stored-artifact invalidation.

- **BeatAPI chat routes back on, through `custom-beatapi`.** The maintainer registered a
  `custom-beatapi` AI Gateway provider (base `https://api.beatapi.io/v1`); the `beatapi` provider
  now sets `ai_gateway_slug: custom-beatapi` and `ai_gateway_chat_path: /chat/completions`, and the
  five chat routes are unpaused (still `tier: backup`). Verified live: `/models` and a chat
  completion return 200 through the slug. BeatAPI joins the weekly live gateway contract probe and
  the recorded custom-provider registrations.

- **BeatAPI chat routes paused (`rpd: 0`).** The Worker reaches providers through Cloudflare AI
  Gateway, and `beatapi` had no registered gateway provider: every BeatAPI call returned
  `400 Invalid provider` (gateway code 2008), which the Worker classifies `request_defect`, failing
  the job. Live status showed one used and one in-flight request when found. The routes stay in
  their pools, paused, until a `custom-beatapi` gateway provider is registered and wired.

- **Provider catalog remaining-slice contract proposal (review/48 §8).** Records the maintainer’s
  additions-first sequence, initial additions/ignore command scope and automatic proven tightening
  PRs with material-change flags. Proposes evidence/identity and config-write contracts, bounded
  structural job recovery, removal gates and scoped limit histories, including BeatAPI’s shared
  JEV window. Corrects #2169 verification to shipped; remaining slices await contract acceptance
  and implementation issues. Design only; no route, deployment, recipe or artifact changes.

- **LLM dispatch: backup-tier routes; BeatAPI chat legs demoted to backup.** A route may declare
  `tier: backup` in `config/provider_limits.yml` (validated at compile, carried into the Worker
  catalog). The Worker ranks backup routes after every primary route in a job's pool, after the
  existing free-before-paid term and ahead of capacity, so an idle backup no longer outranks a
  partly used primary. The five BeatAPI free chat routes are backups: they stay in the unified
  DeepSeek and GPT pools as spill capacity without taking work while OrcaRouter or NVIDIA can.
  Their output limit is unchanged, because tag and moments jobs reserve 12-16k output tokens and
  a lower limit would remove the routes from those lanes. Yield-to-JEV ships with the JEV route
  (review/49 P1).

- **review/49: judge and adjudicator routes (section 4c).** With the locator verdict in, JEV stays
  the anchor; Gemma 4 31B/26B is the bulk sibling judge, with Nemotron 3 Super or Qwen3.8 for
  Gemini-produced entries; GLM 5.3 Flash and DeepSeek V4.1 Flash (NVIDIA) are the adjudicators.
  Independence is chosen per entry against its producer and sibling judge, so it covers moments and
  future verbs. Qualification uses the section 4 probes and audit agreement plus a deterministic
  quote check, not a separate benchmark. BeatAPI chat routes become backups: a route backup tier,
  yield-to-JEV at claim time, and a short output cap. Design only.

- **Provider catalog verifies structured-output support (review/48 R10).** Availability pings no
  longer qualify a candidate alone: four schema-bound checks validate completed visible JSON,
  record method/latency evidence, and show the preferred method on the rolling issue. A configured
  method returning empty/invalid JSON is reported with its lane's remaining pooled routes.   BeatAPI
  (#2167) regression coverage includes reasoning-only responses, 65-second spacing across   probes
  and before dispatch resumes, JEV exclusion and DeepSeek pool fallback. Each route-method   request
  is charged separately; scarce routes defer when quota is unavailable or exhausted. Evidence
  reporting uses   the same planner. Deferred method checks retain prior evidence, merging partial
  results instead   of discarding unchecked methods and their latency. Existing candidate proofs
  without method evidence are rechecked. No production   route, recipe, pipeline version or episode
  artifact changes; no episode catalog backfill.

- **Bounded search resumes within a source (#2173).** Private working checkpoints retain
  converted records with policy/input hashes; new or changed records do not discard unrelated
  progress. Deferred summaries identify source/record progress and distinguish no public index
  from a retained complete index. Public search remains atomically published. The 20-minute
  budget and four-hour deployment schedule remain unchanged. No stage-version bump, audio
  invalidation or catalog backfill; old complete search caches remain reusable.

- **Restore four approved Dallas bond Streets recordings to Transportation and Infrastructure**
  while retaining their dedicated bond feed (#2170). Raw records, UIDs and audio are unchanged;
  no stage invalidation or backfill. Independent official-evidence cases remain open.

- **BeatAPI registered: free chat models routed, JEV catalogued (#1967).** `config/provider_limits.yml`
  gains a `beatapi` provider (`BEATAPI_API_KEY`) and five free chat routes (`deepseek-v4-flash-0731`,
  `deepseek-v4.1-flash`, `deepseek-v4-pro`, `gpt-6-astra`, `gpt-6.1-sol`). The DeepSeek routes pool
  into the existing logical models (`deepseek/deepseek-v4-flash` with OrcaRouter,
  `deepseek/deepseek-v4.1-flash` with NVIDIA); V4 Pro is a new pool. All free BeatAPI traffic,
  including `jev-1.13-free`, shares one account-wide limit of 1 successful request a minute
  (measured live in both directions), configured at the provider. A catalog plugin treats the
  `-free` suffix as free evidence and keeps JEV (a `/v1/systemone` task plugin) out of the chat
  candidates; the key is passed to the reconcile and rate-probe workflows. JEV's own route stays
  with the review/49 P1 breakout. Chat context limits are unmeasured placeholders pending
  `llm-rate-probe.yml` phase 2.

- **Triaged the five unexpected-feed rows.** Arlington’s verified Council recording gets an exact
  source-ID addition; Dallas’s South Dallas/Fair Park special-called title gets a reusable board
  rule. Addison’s school dedication and Fort Worth’s unreadable provider label get no meeting-feed
  rule. Denton’s standing Animal Shelter Advisory Committee has three recorded entries in the
  cached catalog but no configured feed; keep them out of feeds for this P0 pass and revisit if
  more recordings enter the catalog. `review/51` records four proposed unmatched-item outcomes for
  later maintainer review. Original source records and media are retained.

- **LLM dispatch: bundles and claim bookkeeping ride on one scheduler write (#1844).** The
  `bundles` table is gone. The few active bundles live in `scheduler.active_bundles_json`, and every
  scheduler change in a transaction (the claim outcome and counters, bundles, a completion's requeue
  counter) is written by its one accounting UPDATE. Per bundle this removes the insert and its index
  entry, the separate claim-outcome row and the delete. Expired bundles leave the map when the
  next claim reaps their leases, so `BUNDLE_RETENTION_DAYS` and `MAX_BUNDLE_PRUNE_PER_TICK` are
  retired. Measured: 16.40 → 15.40 billed rows per one-model job (20.07 → 19.27 at three models);
  idle tick 0.2 → 0.1 rows; `ROWS_PER_BUNDLE` 8 → 4 and `ROWS_PER_LEASE_WORST` 21 → 20. Across
  this series a first-try job fell from 22.6 to 15.4 billed rows including retention.

- **LLM dispatch: per-day attempt usage instead of a row per attempt (#1844 P4, part 2).** The
  coordinator no longer journals each provider attempt in `attempts` (two billed rows at
  completion, one more when retention deleted it). Each `completeBatch` folds its calls into one
  `attempt_usage` row per UTC day, lane and route, which `usage_today` reads. Counts are exact, and
  percentiles are exact over each cell's first 2,000 calls of the day. A non-success attempt is
  logged as an `attempt_outcome` Workers Logs event instead. `resolve-unknown-batch` now reports
  every id `not_found` (no job ever enters `unknown_attempt`). The old table is dropped at
  migration, which bills no rows. Measured: 18.62 → 16.40 billed rows per one-model job including
  retention (22.22 → 20.07 at three models); `ROWS_PER_LEASE_WORST` 23 → 21.

- **LLM dispatch: no Durable Object call before each provider call (#1844 P4, part 1).** The
  executor no longer calls `attemptStarted`, which inserted a `started` attempt row and bumped
  `jobs.attempts` before every provider call (four billed rows with accounting). The claim counts
  the attempt in the UPDATE that already leases the job, a granted 429 retry counts its own, and
  completion gives the count back for a result that never reached a provider. The executor fences
  each call locally on the lease deadline the claim returns; the dispatch window, response
  ceiling and lease duration already guarantee it. Measured: 20.58 → 17.58 billed rows per
  one-model job (24.18 → 21.18 at three models); `ROWS_PER_LEASE_WORST` 28 → 23. Attempts that
  received a 429 and were retried in the same lease no longer leave an outcome-less attempt row;
  the 429 is still counted in `route_failures`. `attemptStarted` stays as a write-free check for
  an executor mid-bundle during the deploy.

- **LLM dispatch: idle cron ticks stop rewriting an unchanged claim outcome (#1844 P5).** An empty
  claim with the same reason as the stored last outcome is persisted at most every ten minutes.
  Skipped ticks are counted in memory, folded into the next write, and included by `/v2/stats`.
  An idle queue costs about 290 billed rows a day instead of 2,880. A claimed tick, a reaped
  lease or a changed reason is still written at once. `claim.last_*` in the persisted row can lag
  by up to ten minutes while idle; a hibernation loses only the skipped ticks' diagnostic counts.

- **LLM dispatch: one billed row per model index instead of two (#1844).** `job_models` drops its
  unique `(job_id, model)` index. A queued job records its index keys in `jobs.queue_models`, and
  every unindex is a primary-key delete. Measured with `bench/rows-written`, a first-try job falls
  from 21.58 to 20.58 billed rows with one model and from 27.18 to 24.18 with three. The bench
  now also runs multi-model lifecycles and the deferred retention prune. Production keeps the
  old index until no pre-change job is queued; the hourly recount then drops it. Until then each
  model-index insert still writes that index's entry, so enqueue reserves 2 rows per ingress unit,
  falling to 1.25 (`ROWS_PER_INGRESS_WRITE_UNIT`) once the index is gone.

- **Bound the pinned FFmpeg setup in pull-request CI.** Runtime-library setup and checksum-pinned
  archive installation now have separate step timeouts, so a stalled package mirror or a slow
  trickle during download fails visibly instead of leaving PR checks running indefinitely. The
  FFmpeg version, checksum, and production audio behavior are unchanged.

- **Fort Worth #3814 consecutive-proceedings note deployed and verified.** The exact UID/GUID-bound
  annotation appears on both Council and CCPD pages, and CCPD RSS contains both whole-recording
  UIDs/audio. Council RSS omits these 2020 items because its current 500-item window starts in
  December 2020; the permanent Council pages remain available. The maintainer accepted this as the
  expected RSS/archive behavior and the two P0 publication checks are closed. No source or audio
  changed.

- **P0 historical feed rules and Dallas CBTF follow-up.** The baseline rules merged in PR #2112 and
  passed deployment run #37643318454. The updated worksheet covers 680 title patterns: 518 patterns (1,667 source/UID listings) are
  assigned to feeds, one is archive-only, and 161 are not pursued. The current local replay has
  1,975 added placements across 1,952 source/UID pairs, 30 removed wrong Fort Worth Council
  placements, and 411 source/UID entries without a feed (405 not pursued and six archive-only). PR
  #2154 removes the contradictory CBTF exclusion from Dallas Bond Program policy. The maintainer later
  directed GUID 272574 to Bond Program only; this correction removes its exact Public Info entry.
  October 3 is verified Bond-only. September 26 stays open until the corrected output is deployed and
  checked.
  The P0 report records the replay and remaining checks. This does not mark P0 complete.

- **Dallas bond Town Hall routing decision updated.** PR #2116 briefly added the September 26,
  2023 recording to Public Info as well as Bond Program. The maintainer later directed Bond Program
  only; a follow-up removes that exact Public Info entry. The original UID/audio stays unchanged.
  Live RSS verification of the final routing remains required before closing its evidence case.

- **Certified October 2026 Coverage Feed Implementations.** Reconciled and certified status for
  October 2026 coverage batches across Addison UDC (PR #1992), Arlington HFC and ZBA (commit
  5ffabb6), Pflugerville BOA (PR #1993), and Dallas/Fort Worth TIF aggregates (PR #1973). Updated
  review documents (, ,
  , ,
  ) and  roadmap to record active production
  feeds and passing regression test suites.

- **Prepared #2097 Dallas May25 CBTF subscription.** Exact GUID admission preserves original
  UID/audio. Two Streets cases close after original chapter and deployed RSS proof reconciliation.

- **Prepared #2098 Fort Worth Gas Drilling Task Force participant.** Exact official opening
  slates establish125/127 as Council/Task Force joint workshops. Both original UIDs/audio and
  Council eligibility remain; two full aliases admit recurrence. Deployment closure pending.

- **Prepared #2094 Dallas bond Critical Facilities feed.** Exact institution label retains
  original UID/audio and automatically admits future matching GUIDs; prior feeds unchanged.
  Deployment evidence remains required before case closure.

- **Guard dispatch quota schema upgrades before job writes (PR #2057).** Detect all four quota columns added
  by PR #2028, add only missing columns on otherwise-current objects, and verify readiness before
  serving RPCs. Current-schema startups remain write-free. Mutation preflight prepares a zero-row
  quota query before lease reaping or queue writes; an incomplete schema blocks repeated RPCs until
  recreation, while transient read errors can retry. Partial upgrades retain completed columns.
  No quota or recipe changes, pipeline-version bump, artifact invalidation, or catalog backfill.
  Live rollout deployed code `5b3b9f6` as Worker version
  `266f6645-51c9-41f8-85f3-c7c4e4f4cee9`. Detailed stats now succeed. A conservative same-day
  reconciliation based on the maintainer-reported 90,000-row account warning raised the local
  counter from 31,780 to 90,002; the four-column migration added five writes (90,007 total).
  Admission is closed until UTC reset. This floor is not an exact billing reconstruction.


- Correct eight Denton TIRZ board subscriptions from Council into separate Zone1/Zone2 feeds,
  preserving UID/audio/raw records. No stage invalidation or backfill.

- Correct two standalone Denton Library subscriptions and add Library to its verified Council
  joint, preserving UID/audio/raw records. No stage invalidation or backfill.

- Separate four verified Denton Health & Building Standards Commission recordings from Council;
  retain original UID/audio/raw records. No stage invalidation or automatic backfill.

- Give four verified Arlington Community and Neighborhood Development committee recordings
  their own exact-label feed; remove Council leakage and preserve All Meetings, UID/audio and
  archives. No stage invalidation or audio backfill.

- Correct dispatch quota accounting: reserve and settle Qwen 3.8's 200k daily token allowance;
  classify OrcaRouter prompt-cap errors by metadata, reroute rejected jobs and retain a learned
  size bound while keeping shorter jobs eligible. Google uses trailing-minute input-only TPM,
  schema-inclusive queue estimates, and preserves the configured size safety margin. No stage
  version bump, artifact invalidation or automatic backfill. SambaNova token incident: #2027.
- Remove the verified January 22, 2022 Dallas Redistricting Commission recording from Council;
  retain its dedicated Commission feed, UID/audio and archives. No stage invalidation or backfill.

- Restore exact raw archive routing for the approved Addison luncheon; retain archive-only
  feed/search/browse exclusion, original UID/audio, and unchanged processing stages.

- Prepare the verified September 19, 2016 Addison Council/P&Z joint subscription (#2025).
  Add Council alongside P&Z with the same UID/audio; existing canonical search attribution
  becomes Council. No record changes, stage invalidation or audio backfill.

- Prepare source-scoped Archive-only visibility (#2023) for six approved Addison historical
  recordings. Remove public feed/search/browse discovery while preserving raw records, direct
  meeting pages, stable UIDs and audio. Policy changes rebuild only derived render/search outputs;
  no audio/stage invalidation or backfill. Verify and close 56 deployed assignment corrections;
  eight historical evidence/visibility cases remain tracked.

- **Addison body-policy stack merged (#2010, #2012, #2014, #2019–#2021).** Ship Public Input,
  Briefings and BZA/Appeals presentation, proven joint subscriptions, exact Council ownership,
  Bond/TIF feeds and the read-only historical unresolved sweep. Preserve raw records, UIDs,
  audio and source namespaces. No stage-version bump, artifact invalidation or forced backfill.
  Remaining historical proof cases stay visible; search/browse redesign follows in #2018.

- Prepare an offline unresolved-recording sweep (#2013): inspect all cached raw recordings,
  preserve known historical/false-inclusion obligations in a durable case register, report
  changed assignments and missing registered records. No network, legacy remedy dispatch,
  canonical state writes, audio invalidation or backfill. Notifications remain a separate gate.

- Prepare Addison's approved Public Input migration (#2009): preserve the Town Meetings URL
  and historical Citizen Advisory UID/audio, move the verified homelessness seminar to Public
  Briefings, and remove five explicit ceremony/event inclusions while preserving raw records.
  Display the formally combined board as Zoning Adjustment & Appeals without changing its URL.
  Older ambiguous recordings remain actively tracked. No audio/stage invalidation or backfill.

- **Prepare a dedicated Addison Community Partnership Committee feed.** Five recordings publish from six retained observations,
  using the approved July 9 UID while preserving the July 10 record and all old pages. Exact identity
  guards preserve the committee identity for future classification. Render/search caches rebuild for the configured proof;
  audio keys and stage versions remain unchanged, with no forced backfill.

- **Durable Object write accounting survives hibernation (PR #2008).** Persist billed row counts in the
  same synchronous transaction as each mutation, including the accounting row; roll back both
  on failure. Read-only calls and replays remain write-free. Add a bounded authenticated,
  monotone current-day repair endpoint with audit logs. Increase projection constants for the
  measured accounting overhead, including legacy idle-tick seeding; remove a redundant
  braked-claim accounting write. Quotas and safe stops stay unchanged. Correct the workerd
  benchmark and cover recreation, rollback, midnight, and operator repair. Existing undercounts
  need an explicit platform-derived repair; future days start cleanly. No pipeline-version bump,
  artifact invalidation, schema migration, model/recipe change, or catalog backfill.
  Maintainer-authorized live repair raised October 4's estimate from 4,681 to 67,865:
  66,861 platform rows through 17:30 UTC, a 1,000-row gap reserve, and four repair/resume rows.

- **GitHub Actions major updates (PR #1497).** Refresh full-SHA action pins across current
  workflows, preserve retired LLM workflows and the dispatch-tuning drift gate, and cover
  workflows added since the original Renovate branch. Validate upstream action inputs and
  hosted-runner compatibility. Add credential-free Worker packaging smoke checks and verify
  nonpublishing audio-image build/load plus runtime checks. No Python/Worker dependency, image,
  model, pipeline-version or
  artifact changes; stored artifacts stay valid and no backfill is triggered.

- **Purpose-bound LLM telemetry (GH#2001, PR #2004, review/52; merged 2026-10-04).** Require producer, accounting unit,
  completion and coverage contracts in every LLM lane registration. Shared work handles count
  eligibility before caps, deduplicate episode/batch replay, record submission outcomes, and count
  validated producer consumption separately from backend responses or cached reuse. Production
  stages and research traversals emit aggregate purpose snapshots through existing append-only run
  events. Reports automatically discover new/retired purposes, retain legacy events, and require
  complete catalog/shard coverage for capacity recommendations. Research sample units stay explicit.
  Blocked research pairs retain both order-swapped assessment identities when retried.
  Cached tag census initializes taxonomy/evaluation inputs before classifying retained work;
  malformed shard scopes and episodes without identities are skipped safely.
  No model, recipe, pipeline-version, quota, Worker, dependency or artifact changes; stored artifacts
  remain valid and no backfill is triggered. Telemetry begins with new runs.

- Prepare Foundation's approved existing-UID publication selection: three historical recordings
  appear once in dedicated/combined public views, with raw records and pages retained. Correct
  retirement inferred from old clips using current official board activity. Configured proof changes
  rebuild render/search outputs only; no audio/stage version bump or artifact backfill.

- Add inactive publication-selection v1 machinery for #1997: strict reviewed proof declarations,
  existing UID projection and pre-write feed/search holds preserve raw records and meeting pages.
  Valid selections also rewrite an empty audio channel when the preferred record is unavailable,
  removing stale alternate RSS items without promoting another UID.
  No city groups are activated. Configured selection enters render/search cache fingerprints;
  unconfigured views retain existing hashes. No pipeline-version bump or audio backfill occurs.

- **Daily per-verb LLM backlog report (GH#1969, review/50 PR2).**
  Add the read-only 00:20 UTC/manual workflow over durable `run_events/`, using only the nine
  storage secrets. Publish the six-verb Markdown summary and retain the JSON report for 30 days;
  report unknown tokens without failing the schedule; preserve reports after report-step failures.
  No producer, queue, model-call, quota, pipeline-version, or durable-state changes.
  Read append-only event keys directly: the snapshot manifest excludes them and previously
  caused every selected file to be skipped. Bound concurrent downloads and count missing or
  transiently unreadable files; propagate access-denied errors. PR #1983 merged and its first manual
  Actions acceptance passed on 2026-10-04 (run 37179726987, zero skipped files/unknown tokens). Discover registry purposes and LLM
  stage snapshots automatically, identify retired/unregistered/unmeasured rows, and suppress
  recommendations when attribution is incomplete. Shared-stage purposes without distinct telemetry
  are listed with null backlog. Strict unknown-token checking remains an opt-in CLI diagnostic.

- Remedy evaluations report only applied reasoning controls and reject physical-route allowlists
  on deferred inference paths; immediate evaluation routing remains supported.

- Move the 800-meeting LLM capacity analysis into dated supporting evidence under
  `review/evidence/`, update its references, and identify review/49 as the development-plan owner.
  Clarify the documentation map so supporting calculations cannot be mistaken for a rollout plan.

- Capacity calculator review fixes: use committed Worker row-budget defaults and the same
  idle-cron/operational allowances in both current and proposed scenarios. The current stress
  projection now includes the previously omitted 1,000 operational rows (513,160 total/day).
  Show per-episode lifecycle rows and reproduction commands alongside packed consensus totals.

- Chapter locator review fixes: scope repair exhaustion to saved policy and input fingerprints;
  changed inputs/policy (including legacy exhaustion without fingerprints) receive a fresh repair
  budget on their next eligible pass. Existing valid artifacts retain their current reuse policy.
  Fresh locator recipes consume producer slots even when an older pending recipe has completed.
  Evaluation cohort preparation now follows the active checkout, and duplicate-start retries
  recognize the typed validation error.

_Work in progress toward 1.0 — see [ROADMAP.md](ROADMAP.md) Phase H (Hardening & Efficiency) and
Phase R (Research-Tool Surface)._

### Changed

- **Pflugerville Board of Adjustment coverage.** Adds a named-body feed with exact reviewed
  ownership and fifteen traceable regression cases. Full current/persisted replay selects ten
  independently identified historical recordings while preserving their UIDs and source namespace.
  Identity coverage is separate from media availability: older unavailable provider links remain
  documented, with no media recovery promise or archived-record deletion. No pipeline bump,
  artifact invalidation or forced backfill. Evidence: `review/pflugerville-boa-coverage-2026-10.md`.

- **Unexpected-body evaluation harness.** Adds schema-v2 freeze/run/report/rescore,
  direct physical-route allowlists, validated effort controls and synchronous result provenance.
  Production remedy models and Worker routes are unchanged; shadow config admits no models.
  Seeds are regression evidence, not admission results. Missing CAS coordination is a visible
  preflight hold; explicit live runs use shared quota bookkeeping but cannot write feeds/audio.
  Hidden reviewed owner truth, opaque-ID blind-owner comparisons and claim-support comparisons
  have separate scores and prompt hashes. Frozen candidate input hashes are mandatory. Safe
  provider failures retain the exception class without potentially sensitive exception text.
  Explicit effort is rejected before deferred/dispatch side effects. Bounded evaluation calls
  interleave configurations under one total logical-case cap; timeouts hold their configuration.
  Evaluation cases permit two client provider invocations across all retries, with SDK retries
  disabled and attempt counts reported separately. Production retry defaults remain unchanged.
  AA effort checks reject partial words and explicitly non-reasoning variants.
  Git and frozen-version metadata are collected before live attempts.
  Publication selection is specified at L2; the duplicate-identity feeds remain held.
  Clarifies future shared policy templates and cross-city evaluations for the same onboarding/
  maintenance resolver; local identities stay scoped and runtime template activation is still gated.
  No pipeline-version change, stored-artifact invalidation or historical backfill is introduced.

- **Addison UDC historical committee coverage.** Adds one Unified Development Code Advisory
  Committee subscription using exact reviewed labels, covering three official committee recordings
  without selecting its Open House. All provider/stored observations replayed and the three stored
  UIDs preserved. CPC duplicate identities and public-input migration remain separate holds.
  No source, record, author, UID algorithm or audio change; no pipeline bump, invalidation or forced
  backfill. Evidence: `review/addison-udc-coverage-2026-10.md`.

- **Exact feed-body selector rules.** Optional `source.body_exact` matches complete normalized
  labels and provider-duplicated copies, separating bare committee names from Open House/topic
  suffixes. It unions with existing selectors/inclusions; remedy retains exact-selector evidence
  and does not append a broad alias for an already covered exact label. Search accepts individual
  exact selectors and refreshes cached destinations when an exact rule changes; unconfigured
  views retain their previous cache hashes. Source transport/hash,
  author, episode UIDs, records and audio are unchanged. No pipeline bump, artifact invalidation
  or backfill; no existing feed configuration changes in this prerequisite.

- **Arlington historical named-body coverage.** Adds Housing Finance Corporation and Zoning Board
  of Adjustment subscriptions with reviewed identity policies. Full provider and persisted-state
  replay selects one retained recording per feed and preserves its UID. Existing source URL,
  author, records and audio keys remain unchanged; normal publication requires no forced backfill
  or artifact invalidation. Foundation duplicate UID aliases and the unidentified Empty clip remain
  held, as documented in `review/arlington-coverage-2026-10.md`.

- **Approved historical feed policy guards.** Remedy policies now protect city PID, bond, charter,
  redistricting, public-input and public-briefings aggregates, and exact reviewed named bodies.
  Unverified identities defer; district/program feed recreation and wrong-owner assignments are
  blocked locally. Exact reviewed owners override another policy's ambiguous holding clues; joint
  exact owners remain required. Known topic-bearing TIF labels need reviewed identity rather than marker inference.
  The remedy recipe changes to `direct-v6-approved-family-policy`; remedy bypasses result caches,
  so there is no stored-artifact invalidation, audio change or forced historical backfill.

- **Chapter locator baseline routing and evaluation.** Production now uses the baseline prompt, routes
  packets up to 76,000 internal estimated input tokens to DeepSeek V4 Flash, and sends larger packets
  to Kimi K3. GLM 5.3 Flash and DeepSeek V4.1 Flash are documented optional capacity and are not
  wired into the lane. The locator ingress budget is 800 jobs/day. Schema corrections now require
  answer JSON in assistant content; exact duplicate-start validation gets one persisted, focused
  locator repair, with no invented timestamp offsets. Bumping the locator prompt/routing recipe
  invalidates old generated locator outputs for gradual reprocessing; provider chapters and audio
  bytes remain unchanged. The 39-meeting two-prompt evaluation packet, answer key, scorer, golden
  labels, and matched-cohort results are in `evals/chapter-locator/`.

- **LLM capacity accounting corrected.** Lane ceilings now size an explicit 800-eligible-meeting
  planning scenario: two tagger batches, three production and shadow prelabel batches, and five
  quotes evaluated by three judges per meeting. Judges are correctly charged as pinned jobs;
  the shared R6 producer cap includes extraction and panel fan-out. A reproducible offline
  calculator and capacity analysis separate demand from the unchanged 4,000-job shared cap,
  25,600 enqueue units, full lifecycle DO rows and provider quotas. The full scenario needs
  20,800 jobs before retries and exceeds Workers Free and the forty-call Gemini judge pool;
  these ceilings do not promise 800 completed meetings/day. No model/prompt recipes, platform
  billing tier, route pauses or stored-artifact invalidation changed.

- **Locator CI reuse fixtures.** Current artifacts now include the routing policy version in
  tests, with coverage for both production models and stale or missing routing metadata. The
  subprocess kill/restart test uses the production spawn path instead of forking from a thread.
  No production behavior or stored-artifact invalidation changed.

- **Unexpected-body remedy specification (review/51).** Approved phase contracts make P1
  evaluation/physical-route admission development-ready; P2–P5 are predecessor-gated. Narrow
  alias-type qualification replaces the statistical gate; incomplete archives require reviewed
  coverage exceptions, and city TIF aggregates are the future-city default. Remedy/onboarding
  stay outside route leagues. Complete-archive city onboarding,
  traceable evaluation seeds, independent reasoning review and persistent rejection/exclusion
  decisions are specified before implementation. Routine review targets 5–8 small PRs weekly
  and about twelve active directional issues. No model admission or auto-merge is enabled.

- **Dallas and Fort Worth TIF aggregates (proposed).** Nine district feeds migrate through
  aliases to one TIF subscription per city; boundary selectors cover historical variants without
  matching multifamily/Beautiful. Archive records, episode UIDs and pipeline versions are unchanged.
  Broader eligibility may schedule historical work under existing budgets; no forced backfill.

- **CI Renovate validator pinned to 44.125.1.** The unversioned npm install began resolving
  Renovate 44.132.1, whose `@yarnpkg/core@4.9.2` dependency publishes an npm-incompatible Yarn
  `patch:` URL. The verified pin restores configuration validation on Node 24; Renovate tracks
  reviewed hygiene upgrades, and failed installs print npm debug logs from a dedicated cache.
  Dependency guards remain enabled. No pipeline version changes or stored-artifact invalidation.

- **Per-verb LLM backlog trends (GH#1968, review/50 PR1).**
  `python -m citypods.ops.backlog_trend` reads scoped `run_events` locally or restores selected
  recent event keys from storage. Six verbs report working backlog, daily trend, throughput,
  drain time, cause classes and capacity/ingress recommendations in JSON and Markdown.
  Upstream blocks, policy holds and errors are reported separately; unknown reasons remain
  visible and can fail the report with `--fail-on-unclassified`. Interrupted runs are ignored.
  A growing historical trend with zero latest backlog retains its trend classification but
  emits no action, so cleared unreliable verbs cannot crash recommendation calculations.
  Optional `llm_backlog` settings control the window and thresholds. This is a read-only
  consumer: no producer, Worker, durable schema, pipeline recipe or stored artifact changes.
  The scheduled workflow remains review/50 PR2 (GH#1969).
- Migrated provider-catalog quality scoring to Artificial Analysis's supported Free V2 language
  models endpoint ahead of the November 4, 2026 legacy retirement. Fetches all pages, matches
  creator names from the new schema, and leaves all candidates unscored if any page fails.
  Existing API keys and issue attribution remain in use; no Pro subscription is needed. An
  independent weekly endpoint-contract job now checks the live quality catalog and both reference
  models, failing visibly on missing credentials or an unusable response.

- **A judge evaluation lane (`evals/judge/`, `scripts/eval_judge.py`).** The pilot harness for the review/49
  judge stack, in the `evals/chapter-agenda` layout: a frozen `manifest.json` (inputs) and `gold.json` (truth),
  dated `results/`, and one script with `freeze`, `run` and `report`. Four experiments: `bundling` (evidence in each
  question versus in the shared state), `question-types` (validate, grade and choose on real pull quotes, JEV and
  Qwen), `context-ladder` (matched span, window, whole chapter on real rule-matched tag candidates with planted
  wrong-tag controls, including the projected backfill cost of each tier) and `adjudicator`. The harness enforces
  the limits found while building it: JEV's 64k total and 32k state-plus-largest-question ceilings, its
  one-call-a-minute pacing, never retrying the misleading `503 processing_failed` near a ceiling, Groq Qwen's
  6k input and 1,000-output-tokens-a-minute limits, whitespace-stripped keys, and inconclusive runs above 10%
  unanswered. `tests/test_eval_judge.py` covers it with no network.

- **The v2 Worker's numeric tunables moved out of Cloudflare variables, and native Mistral was
  removed.** The 36 non-secret tunables (window sizes, retry budgets, retention, daily caps, the ingress
  budget) now live in `config/dispatch_tuning.yml`, compiled to `workers/llm-dispatch-v2/src/dispatch_tuning.json`
  by `scripts/compile_dispatch_tuning.py` (drift-checked in `llm-dispatch-v2-worker-deploy.yml`) and applied
  by `src/tuning.js` at the `fetch`/`scheduled` entry points and in the Durable Object constructor. A
  Cloudflare variable or secret of the same name still overrides a compiled value, so an incident override
  is unchanged. The Worker's only declared variable is now `AI_GATEWAY_ID`; the dead
  `UNKNOWN_ATTEMPT_POLICY` and the empty `AI_GATEWAY_BASE_URL` were dropped, taking the deployed Worker
  from 39 variables to 1 (Workers Free caps variables plus secrets at 64). `scripts/compile_llm_lanes.py`
  now reads the ingress budget from the tuning YAML. The native Mistral provider and its two Codestral
  routes (account-tier restricted, monthly metered, used by no lane) were removed from
  `config/provider_limits.yml` and the compiled catalogs, and the `MISTRAL_*` secrets were dropped from the
  workflows that passed them. The `mistral/codestral-latest` route served by Airforce is unchanged.
  Deploy removes the old dashboard variables automatically; the Mistral, `DISPATCH_AUTH_TOKEN` and other
  orphan Worker *secrets* must be deleted by hand (`wrangler secret delete`). See review/49.

- **The v2 Durable Object skips startup schema writes once its schema is current**
  (`workers/llm-dispatch-v2/src/coordinator.js`). A read-only catalog check now verifies the
  required tables, compatibility columns, one-time model migration, clustered tables, and active
  indexes/triggers before running initialization. A current DO avoids replaying startup DDL and
  data migration work on cold starts; incomplete schemas still take the existing initializer,
  which now logs the failing initialization phase.
- **The v2 row-write brake reserves account and in-flight drain headroom**
  (`workers/llm-dispatch-v2/src/coordinator.js`, `workers/llm-dispatch-v2/src/write_budget.js`,
  `citypods/compute/llm.py`). Production logs show Cloudflare's free-tier row-limit exception
  during Durable Object initialization, preventing all RPC methods for about 70 minutes before
  service recovered. Enqueue still reserves billed-row headroom per job and supersede inside each
  transaction. The coordinator now preserves 10,000 account rows and dynamically reserves
  worst-case completion/retry rows for active leases and the next bundle before admitting another
  claim. Out-of-band route probes stop writing their optional reservation ledger at the same safe
  stop. Per-RPC Worker logs report row-write deltas and the running counter for attribution. A
  rate-limited `do_row_budget_stop` event identifies which soft gate deferred work and reports
  tracked headroom plus the claim projection. A configured status preflight error closes only that
  producer lane; builds and completed-result
  reconciliation continue. The weekly tournament and manual R5 benchmark preflight their
  registered lanes. No pipeline recipe or stored artifact changes.

- **The v2 Worker self-heals its own `__unroutable__` jobs instead of leaving them stuck forever**
  (`workers/llm-dispatch-v2/src/coordinator.js`, `scripts/llm_budget_monitor.py`). Like a job
  pinned to a retired model (see the reconciler entry below), a job too large for every route
  configured for its model, even at the catalog's loose static ratio, is indexed under the
  `__unroutable__` sentinel at enqueue time and never revisited — not a key in `model_routes_map`,
  so the claim loop's per-model scan never reads it, however long it waits (found live: 60 such
  jobs alongside the retired-model ones during the 2026-09-25/26 stall).
  - `_reconcileUnroutableJobs` now re-checks a small bounded batch of these every claim tick
    against the *current* catalog, reusing the exact same check enqueue used. One that now fits (a
    route was added or widened since enqueue) is reindexed under its real model and dispatches
    normally; one that still doesn't is failed, so it stops holding the sweep's row budget, and
    recorded per candidate route as `job_unroutable` for the budget monitor.
  - `MAX_UNROUTABLE_RECONCILE_PER_TICK` (default 20) bounds the per-tick cost; 0 pauses it.

- **The stuck-job reconciler can classify every lane, not just chapter-agenda/prelabeler**
  (`scripts/reconcile_stuck_chapter_agenda.py`, `.github/workflows/reconcile-stuck-chapter-agenda.yml`).
  On 2026-09-26, 10 r6-judge handles pinned to `meta-llama/llama-4-maverick` (retired from that
  panel for `qwen3.8-27b`) were found permanently invisible to every v2 claim — `claimDispatchWindow`
  only ever iterates models present in the compiled catalog's `model_routes_map`, so a model with
  zero configured routes is never even read, no matter how long its jobs wait. The existing
  reconciler couldn't reach them: its two lanes are hardcoded to `agenda-item-extract`/prelabeler
  task shapes and never look at r6-judge (`moment-judge`) or any other lane.
  - `--lane any` drops all task/purpose scoping and classifies every handle in the registry by one
    signal: its model has no route in the current compiled catalog (`current_catalog_models()`,
    aliases resolved on both sides). It deliberately never applies the age threshold — unlike the
    two scoped lanes, "any" has no narrow, validated population to apply that heuristic to, and
    applying it unscoped would just as readily flag a lane's legitimate backlog (the very kind of
    jobs #1864 fixed) as something actually dead.
  - Does not reach the Worker's own `__unroutable__` bucket (a model *with* routes, but oversized
    for all of them even at the catalog's loose static ratio) — that needs Worker-side sizing
    state the client registry doesn't carry, so a Worker-side maintenance pass would be the fix
    there, not this script.

- **Oversized queued jobs fail instead of blocking the v2 claim lookahead**
  (`workers/llm-dispatch-v2/src/coordinator.js`, `scripts/llm_budget_monitor.py`). On 2026-09-26
  the drain pass sent the 12 near-miss Gemma batches and then stopped: the oldest 32 batches, sized
  at the catalog's 1.4 ratio before producers used the learned one, were over the 14,400 ceiling
  even with the 10% tolerance, and they filled the claim's 32-row lookahead on every tick, so the
  fitting batches queued behind them were never read.
  - A claim now fails a queued job that is over every ceilinged route's `hard_input_ceiling` plus
    tolerance at the learned ratio, when each uncapped route that could take it has spent its daily
    quota. A cooling or blocked uncapped route still counts as able to take it.
  - The failure is counted per route as `input_over_route_ceiling` and reported by the budget
    monitor. The producer sees a terminal failure and re-plans the work into batches that fit.

- **The v1 LLM dispatch Worker is removed; v2 is the only dispatch transport**
  (`workers/llm-dispatch-proxy/` deleted, `citypods/compute/{llm,llm_policy,llm_scheduler,llm_deferred}.py`,
  `scripts/compile_llm_limits.py`, `.github/workflows/`). Nothing had reached v1 since the lanes
  moved to `queue_only` v2 admission, and the deferred sweep reported no v1 handles left.
  - Deleted the Worker and its deploy, queue-report, reindex, orphan-reconcile and recovery-import
    workflows, and the R2-queue scripts they ran (`reconcile_v1_llm_jobs`,
    `recover_v1_llm_dispatch_results`, `reindex_llm_dispatch_queue`, `requeue_failed_llm_dispatch`,
    `report_pending_dispatch_queue`, `retire_legacy_prelabeler_dispatch`) with their tests.
    `reclaim-transcript.yml` keeps only `reclaim-transcript` and `requeue-failed-work-leases`.
  - `LLM_DISPATCH_URL`/`LLM_DISPATCH_AUTH_TOKEN` are gone from `LLMBackendConfig` and every
    workflow; `LLM_MODE=dispatch` now requires `LLM_DISPATCH_V2_URL`, and dispatch-mode calls
    without `require_direct` enqueue to v2 instead of posting to v1. Routes compile with the
    `direct` transport only, and the compiler no longer writes the v1 catalog.
  - A leftover v1 handle reconciles as a terminal failure, so any stale snapshot fails and re-plans
    rather than polling a Worker that no longer exists.

- **Gemma prelabeler batches no longer strand in the v2 queue**
  (`workers/llm-dispatch-v2/src/{calibration,pacing,routes,coordinator,index}.js`,
  `citypods/{tags,compute/llm}.py`, `config/provider_limits.yml`, `scripts/compile_llm_limits.py`).
  On 2026-09-25 the Worker claimed nothing for hours with 340 jobs queued: producers sized prelabeler
  batches at the catalog's 1.4 ratio, the Worker checked the 14,400 ceiling at its learned ratio
  (up to 1.2 × p95), and once SambaNova's 20/day were spent the 32 oldest Gemma 31B batches were
  refused on both AI Studio routes every minute, filling the claim lookahead.
  - A route may declare `hard_input_ceiling_tolerance` (0 to 0.5). The claim stays strict, but a
    job refused only for being within `ceiling × (1 + tolerance)` is set aside, and tried when the
    claim finds nothing else to dispatch, one per route per claim (`drained_jobs` in the claim
    diagnostics). The four Gemma AI Studio routes set 0.1 (15,840, under Google's 16,000/minute).
    Other routes are unchanged: a provider input-limit rejection stands the whole route down.
  - New read-only `GET /v2/calibration?route_id=&prompt_family=` returns the ratio the claim
    applies (one estimates row read). Prelabeler sizing uses it with a 5% margin, cached once per
    process, and falls back to the catalog prior when no v2 Worker answers.

- **Output budgets sent per route; per-lane reasoning levels; token-budget monitor**
  (`workers/llm-dispatch-v2/src/{gateway,index,coordinator}.js`, `citypods/compute/{llm,llm_policy,
  llm_lanes}.py`, `scripts/compile_llm_{limits,lanes}.py`, `scripts/llm_budget_monitor.py`,
  `.github/workflows/llm-budget-monitor.yml`).
  - `max_tokens` only truncates, so agenda, locator, moments and tagger jobs are sent the chosen
    route's own output limit (bounded by its input room, capped at 65,536). Their `max_tokens`
    becomes the scheduling reservation, lowered to observed needs (agenda and moments 16,384, tagger
    12,288, locator 16,384), which keeps small-TPM routes schedulable. The input room is measured
    on the messages actually sent (a schema added to the prompt, a corrective retry) in the
    route's own tokenizer units, so input plus output always fits the window.
    Deferred-dispatch capsules keep `max_tokens_mode`, so a rebuilt job still sends the route's
    limit.
  - Lanes can set a reasoning level per model (`llm_lanes[...].reasoning: {model: off|low}`); routes
    say how their provider expresses it (`reasoning_controls`). NVIDIA DeepSeek v4.1's thinking
    switch moves from a route-wide `request_params` override to `reasoning_controls.off`, so it
    thinks by default again and a lane can turn thinking off for one job type only.
  - A reply that stops at its output limit (`finish_reason: length`) is `output_budget_exhausted`:
    never stored, retried on the upstream budget without cooling the route (the budget, not the
    route, is at fault), and counted in `route_failures`. Because it was served, the route's token
    bucket is settled to the measured usage, as a success is.
  - A daily workflow reads those counts and keeps one rolling issue listing output-budget
    cut-offs, empty/invalid structured replies, own-rate 429s and oversized inputs, each with the
    lanes involved and the config key that would correct it. It never edits config.
  - `/v2/stats?detail=1` adds `usage_today` per lane and route (calls, output p50/p90/max, mean
    reservation, calls over their reservation, calls >= 600 s), computed at read time from the
    `attempts` and `jobs` rows the executor already writes -- no added row writes. Attempts now
    carry their lane and reservation (two columns on the row already written), so usage survives
    the job row being retired; calls that returned no usage are counted but kept out of the
    percentiles. The monitor flags reservations that are too small or far too large and calls near
    the 720 s ceiling, and asks `/v2/stats` only for the failure classes it acts on
    (`failure_class=`), so unrelated high-count rows cannot push them past the row limit.

- **Moments and tagger output budgets raised to 32,768 tokens** (moments from 4,096,
  `citypods/moments.py` `MOMENTS_OUTPUT_TOKEN_BUDGET`; tagger from 1,024, `citypods/tags.py`
  `TAG_OUTPUT_TOKEN_BUDGET`, used for the request, batch fitting and the context/TPM gates). The
  tagger case is the same failure: Kilo step-3.7-flash spent all 1,024 tokens reasoning over a
  35k-token transcript and returned empty content (`finish_reason: length`). Reasoning models spent the whole 4,096 on
  thinking and returned empty content: every GLM 5.3 Flash moments call on 2026-09-25 ended with
  `finish_reason: length`, 4,096 reasoning tokens and no answer (AI Gateway logs), and kimi-k3 hit
  the same limit on 3 of 8 calls. 32,768 matches the agenda lane; reasoning models wrote 12-22k
  output tokens on these transcripts, so 16k would still truncate. The v2 Worker's new structured-output check caught these as
  `structured_output_empty` and retried them elsewhere, so no bad result was stored. Every
  r6-moments route allows at least 65,536 output tokens; the budget is not in the moments recipe
  hash, so nothing re-extracts. `config/provider_limits.yml` also records OrcaRouter's published
  free-tier limits and that `rpm: 10` / `concurrency: 2` are deliberate choices below them.

- **Agenda extraction keeps grounded agendas instead of discarding them over one item**
  (`citypods/chapter_titles.py`, `citypods/chapter_jobs.py`; evidence in `evals/chapter-agenda`).
  A composed outline reference the agenda confirms (`3.a` under `3.`) is kept, and a contradicted
  one falls back to the source's own label; quote marks no longer decide whether a quote is
  grounded; a repeated item is dropped; other unverifiable items are dropped while they are at most
  10% of a response (above that it still fails and is retried). Diagnostics record the counts. On
  identical replies no previously valid episode changed, and chapters found per answered agenda
  rose for every model on both the main set and a new holdout (e.g. Nemotron 0.52 -> 0.66 main,
  0.55 -> 0.69 holdout). No pipeline version change: responses that failed before succeed on retry.
- **Chapter-agenda eval: holdout split, stored replies, offline `--rescore`, and reference
  matching** (`evals/chapter-agenda/holdout/`, `scripts/eval_chapter_agenda.py`). 24 more episodes
  disjoint by meeting; position-only provider chapters ("Item 3A", 11% of all provider chapters,
  all Swagit) are now matched by the item's reference instead of never matching.

- **Structured output is shaped per route by the v2 Worker** (review/48 PR C;
  `config/provider_limits.yml`, `scripts/compile_llm_limits.py`, `citypods/compute/structured_shaping.py`,
  `citypods/compute/llm.py`, `workers/llm-dispatch-v2/src/structured_output.js`, `gateway.js`,
  `index.js`, `coordinator.js`). Producers no longer choose how to ask for JSON: a queued job stores
  only its response schema, and the Worker shapes the request for the route it actually dispatches
  to. Before, the format was chosen at enqueue time for the pool's first model and forwarded
  unchanged, so a pooled job could reach a route with the wrong shape -- NVIDIA's
  `deepseek-v4.1-flash` answered every `response_format` with empty content, and Gemini backups of
  Nemotron-primary lanes received the full, unsimplified schema.
  - Four methods (`json_schema`, `json_schema_relaxed`, `json_object`, `prompt_only`) replace the
    three profiles. A route's own verified method (`structured_output_verified_on`) wins, then one
    verified for the same model elsewhere, then the provider's. Every provider now declares its
    method explicitly (unchanged from before); NVIDIA v4.1 is `prompt_only`, OrcaRouter v4 and hy3
    `json_object`, all verified live 2026-09-24.
  - An empty or non-JSON 200 on a structured request is a retryable `structured_output_empty` /
    `structured_output_invalid` failure: the job retries, the route cools down, and the class shows
    in `route_failures`. It is never settled as a result.
  - The Python direct path uses the same shaping and one local parse/validate/retry path; the
    Instructor code path is retired. One shared fixture pins the Python and Worker shapes.
  - Jobs already staged in B2 keep their pre-shaped `response_format` and are forwarded as before.
    No pipeline version or recipe change.
  - Routes may declare provider controls they always send (`request_params`, allowlisted:
    `chat_template_kwargs`, `reasoning_effort`); NVIDIA v4.1 runs with thinking off.

- **Moments: explicit pull-quote criteria and word-accurate quote timing** (`citypods/moments.py`,
  `citypods/moment_judging.py`, `citypods/stages.py`; review/36). The extraction prompt now says
  what a pull quote is for and what to avoid, derived from VISION, and the judge scores against the
  same criteria (moments prompt 1 -> 2, judge prompt 1 -> 2: new calibration cells). Candidates
  keep the exact spoken span (`quote_start`/`quote_end`) from the served-time words sidecar beside
  the padded clip window, decisions carry word-accurate `start`/`end`, and a short quote is widened
  to the 8 s clip minimum instead of dropped. Summary points record the real prompt version. Moments
  re-extract through the recipe hash (folded into the council-moments backfill above).

- **LLM lane capacity and route cleanup** (`config/provider_limits.yml`, `config/site_config.yml`,
  `citypods/moments.py`, regenerated catalogs; 2026-09-24 capacity review under review/48).
  - *DeepSeek:* one pool name per version. `deepseek/deepseek-v4-flash` is now OrcaRouter's v4
    only and `deepseek/deepseek-v4.1-flash` NVIDIA's v4.1 only; the `deepseek-v4-pro` alias is
    retired. The tournament scores v4 and v4.1 as separate contestants.
  - *GLM 5.3 Flash (OrcaRouter; AA 41.8, 800/day, 1M context, ~5 s; `json_object` verified live)*
    added to chapter-locator overflow (ahead of DeepSeek v4 and kimi-k3) and to r6-moments,
    including the council list. It adds a responsive, strong general-purpose pool where the
    Gemini Flash moments pools (20/day each) run out and locator overflow was latency-bound.
    Lane write budgets are raised to keep the same daily job counts.
  - *NVIDIA DeepSeek v4.1 kept out of production pools:* it returns empty content to any
    `response_format` (json_schema or json_object; verified live) and the v2 Worker forwards the
    job's format unchanged, so r6-moments and council-moments overflow go to OrcaRouter v4 instead.
    The tournament keeps its v4.1 contestant as a documented gap. The fix -- the Worker shaping
    structured output per route from verified methods -- is review/48 PR C.
  - *Tagger:* Kilo `step-3.7-flash` and OrcaRouter v4 added as throughput models after the
    pinned Gemini 3.1 Flash Lite (recipe/calibration key unchanged); they also take transcripts
    above Gemini's input ceiling. Daily write budget raised to keep 930 jobs/day.
  - *r6-moments:* Gemini 3.8/3.7 Flash and GLM 5.3 Flash added (independent pools; 3.6/3.5 ran
    out by midday). The council model list is part of the moments recipe hash, so **council moments are
    re-generated** (approved backfill).
  - *r6-judge:* glm-4.7-flash and gpt-oss-120b removed; gemma-4-26b-a4b-it joins the panel as its
    own calibrated judge. gemma-4-26b removed from `tournament:tag` and `r5-benchmark:tag` (its
    10k-token ceiling cannot take tagging inputs).
  - *Dead routes removed:* 22 Mistral routes -- the 21 routes of the seven plan-blocked models
    (Medium latest/2508/2505, Large 2512, Small 2603, Devstral 2512, Labs Leanstral) on all three
    accounts, plus the tertiary account's Codestral route, retiring that unused account (its key was
    never set on the Workers) -- and the paused SambaNova Llama 3.3 route. The v1 Worker's advertised
    default moves from Mistral Large to Codestral 2508.
  - *chapter-agenda is a same-priority pool:* Nemotron 3 Ultra, tencent/hy3 (OrcaRouter) and
    Gemini 3.1 Flash Lite are all in `models`, so the Worker sends each job to whichever route has
    capacity (the ~3,700-job Nemotron backlog had left the former backups idle). On
    `evals/chapter-agenda` (main + holdout, repaired validator) they are about equal (F1
    0.750/0.840, 0.760/0.867, 0.750/0.830). Nemotron stays `models[0]`, the only model in the
    agenda recipe hash, so nothing re-queues. hy3 and 3.1 Flash Lite are repeated in
    `backup_models` solely to keep the Worker's extended retry budget, which applies only when
    backups are declared; the lane parser now allows that overlap (the Worker de-duplicates
    routes). Gemini 3.5 Flash Lite leaves the lane, so agenda artifacts it produced are
    re-dispatched (deliberate backfill). 3.1 Flash Lite shares its daily quota with the tagger's
    primary; tagging routes will be added if it congests.
  - No pipeline version change; council moments re-run through their recipe hash.

- **First committed per-task evaluation set: `evals/chapter-agenda/`** (GH#1852;
  `scripts/eval_chapter_agenda.py`, `tests/test_eval_chapter_agenda.py`). 29 episodes whose meeting
  providers (Granicus, Swagit, CivicClerk) publish their own chapters, used as model-independent
  ground truth (376 chapters). Each model gets production's exact request and post-processing, runs
  with its providers paused on the v2 Worker, and is scored with the original crosswalk matcher.
  Provider errors are "unanswered" (retried, never counted as bad output); an empty or unparseable
  reply is invalid output. Rejected responses keep per-item validation outcomes and the raw reply.
  Results: `evals/chapter-agenda/results/2026-09-24.json`.

- **Removed the Airforce `kimi-k2.7-code` route** (`config/provider_limits.yml`, regenerated
  catalogs). It stopped being free: a canary under the v2 dispatch pause on 2026-09-24 returned 402
  "requires an active subscription or a positive Pay-as-you-Go balance". No lane referenced it. No
  pipeline version, recipe, or stored-artifact change.

- **Unblocked the LLM Dispatch v2 deploy: back under Workers Free's 64-variable limit**
  (`workers/llm-dispatch-v2/wrangler.jsonc`, `tests/test_llm_dispatch_worker_limits.py`). #1846
  declared `DO_ROWS_ENQUEUE_STOP`/`_CLAIM_STOP`/`_OPTIONAL_STOP` and `MAX_QUEUED_JOBS` at exactly the
  coordinator's code defaults, taking the Worker to 66 variables (43 vars + 23 secrets); Cloudflare
  rejected every deploy from then on, so #1846, #1847 and #1848 never reached production. Those four
  vars are removed (same effective values; the JS config test now checks the effective thresholds),
  and a new test derives the Worker's secrets from its fixed set plus every provider account's
  `api_key_env` and fails CI when vars + secrets + 2 headroom would exceed 64. No pipeline version,
  recipe, or stored-artifact change.

- **Removed the retired NVIDIA gpt-oss-120b route; lanes now fail CI if a model loses every live
  route** (`config/provider_limits.yml`, regenerated catalogs, `tests/test_llm_lanes.py`).
  `nvidia_gpt_oss_120b_free` had been paused (`rpd: 0`) since 2026-09-23 after NVIDIA started
  returning 410 Gone (end of life 2026-09-03, re-confirmed 2026-09-24); Groq's route still serves
  `openai/gpt-oss-120b`. The new registry-driven test checks that every `llm_lanes` model and backup
  resolves through the compiled v2 `model_routes_map` to at least one route that is not paused: a
  lane model with no live route is otherwise silent until its queued jobs never dispatch. It covers
  new lanes with no edit. No pipeline version, recipe, or stored-artifact change.

- **LLM Dispatch v2 can pause new claims without a redeploy**
  (`workers/llm-dispatch-v2/src/coordinator.js`, `index.js`, `protocol.js`,
  `citypods/compute/llm_dispatch_pause.py`, review/48 PR A). `POST /v2/dispatch:pause` stops new
  claims for `global`, `provider:<name>` or `route:<route_id>` for 1-3,600 seconds, after which the
  pause ends by itself; `POST /v2/dispatch:resume` ends it early. Provider/route pauses route
  claims around the paused routes (their models' other routes keep serving); a global pause returns
  before any SQL runs, so a paused tick writes zero DO rows. In-flight bundles and their 429
  retries are left alone (refusing a retry would fail the job); `GET /v2/dispatch:pause-status`
  instead reports the selection's live (unexpired) leased-job count as the drain signal, plus each
  selected route's
  `rpd_remaining` and `rpd_resets_at` on the provider's reset timezone. `POST /v2/dispatch:reserve`
  charges up to five out-of-band calls to a route's rpm/rpd ledger so production pacing counts
  canary and probe traffic. `/v2/stats` now includes `in_flight` by route/provider and active
  `dispatch_pauses`. The Python `paused(...)` context manager pauses, waits for drain, keeps the
  pause armed through the drain and the probe (marking the run `contended` if the drain times out
  or the pause could have lapsed), and always resumes; it refuses to send its token over plain
  HTTP. No pipeline version, recipe, or stored-artifact change.

- **Removed the unused NVIDIA Riva Translate route**
  (`config/provider_limits.yml`, regenerated `llm_routes.json` and both Workers'
  `dispatch_limits.json`). `nvidia_riva_translate_4b_instruct_v2_free` was reserved for future
  translation work, but no lane referenced it and its real context is only 8,192 tokens. Split
  out of #1841 so it doesn't wait on the catalog-reconciliation redesign. No pipeline version,
  recipe, or stored-artifact change.

- **DO rows read: id lookups no longer walk a whole terminal state**
  (`workers/llm-dispatch-v2/src/coordinator.js`). `confirmPurge`, `ackResults` and
  `retireConsumed` filter `WHERE id IN (...) AND state = '...'`, and SQLite's planner chose the
  `(state, updated_at, id)` index over the primary key, reading every row in that state. Live on
  2026-09-24 each cleanup run read ~18.8k rows (the whole 18k `purge_pending` backlog) -- 120 runs/day
  at the 12-minute cadence is ~2.3M of the Free plan's 5M daily rows read -- and a sweep's retire
  calls read the whole `completed` set per chunk (79.5k in one minute). The state filter is now
  written `+state` so the lookup seeks by id and the state is only checked per row. The rows-read
  guard now seeds an acked backlog and exercises ack/retire, and its estimator credits an in-order
  seek that stops at a bound `LIMIT`.

- **LLM dispatch runs to the real daily DO row budget instead of worst-case caps**
  (`workers/llm-dispatch-v2/src/`, `wrangler.jsonc`, `config/site_config.yml`, `citypods/`,
  producer workflows). The coordinator now sums the billed rows it actually writes (each SQL
  cursor's `rowsWritten`, persisted on scheduler writes it already makes) and gates on that total:
  - *90,000* (`DO_ROWS_ENQUEUE_STOP`): new enqueues, schema retries, scheduled cleanup and
    retention pruning stop; the rest of the day funds dispatch.
  - *97,000* (`DO_ROWS_CLAIM_STOP`): no new leases. Starts below the requested 98,000 because the
    DO's count can trail Cloudflare's by ~1.3% and cannot see Data Studio edits; raise it once the
    counter has been compared against Cloudflare's analytics.
  - *99,000* (`DO_ROWS_OPTIONAL_STOP`): acks, retires and cancels are refused too (all safe to
    skip). In-flight completions, attempt fencing and polls are never refused.

  The fixed daily lease cap (1,750) is gone as a working limit (`MAX_LEASES_PER_UTC_DAY` 7,000
  backstop): a typical lease costs ~13 rows, not the ~24 a worst-case cap had to assume, so dispatch
  no longer idles at half the budget. Ingress is bounded by a quota near real drain
  (`MAX_JOBS_PER_UTC_DAY` 1,450 -> 4,000, `MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` 5,800 -> 18,000,
  every `llm_lanes` reserved/daily budget x ~3.1, per-run caps unchanged) and a new pending cap,
  `MAX_QUEUED_JOBS` 20,000 (`queue_full`). New read-only `GET /v2/ingress-status?purpose=` and
  `python -m citypods.cli llm-ingress-status` report whether a lane is open; `build()` checks each
  enabled lane at start and zeroes a closed lane's per-run cap, so no prompts are built for work the
  Worker would refuse, while the run still applies already-completed results. Fails open. `daily_row_budget`/`queue_full` rejections defer like the
  daily cap. Cleanup runs every 10 minutes (was 12). `/v2/stats` reports `row_budget`.

- **Weekly provider-catalog reconciliation (observe and propose)** (`citypods/provider_catalog/`,
  `scripts/reconcile_provider_routes.py`, `provider-catalog-reconcile.yml`,
  `config/provider_catalog_decisions.yml`, review/48 Slice 1). Lists every provider's catalog
  (paginated), health-checks one live route per configured upstream model, and canaries up to three
  free-marked candidates per provider, each provider inside a drained v2 dispatch pause; scarce
  daily-quota routes are checked every four weeks, only with quota left, and charged to the Worker's
  ledger. Each provider is a plugin whose response signals are pinned against responses recorded
  under the pause on 2026-09-24. Findings go to one rolling issue: proven candidates with Artificial
  Analysis scores (informational; the GPT-OSS-120B / Nemotron-3 Super floor is a flag) and
  lane-backup checkboxes from the lane registry, unacknowledged anomalies on configured routes, and
  collapsed observations; it closes when nothing is actionable and reopens when something is. Lanes
  gain an optional `catalog_backup_candidates: false` opt-out. It changes no config and needs only
  `issues: write`. Every weekly run also reports a discovery self-check (`--backtest`): replaying the
  candidate gates against the configured routes re-finds 34/39 (the misses are three retired models
  and z.ai's free models, which its catalog omits). #1841's Gemini rate-probe header change is reverted (the OpenAI-compatible
  endpoint rejects `x-goog-api-key` and accepts Bearer). No pipeline version, recipe, or
  stored-artifact change.

- **Terminal-job cleanup drains as fast as dispatch can finish jobs**
  (`workers/llm-dispatch-v2/wrangler.jsonc`, `src/index.js`, `src/write_budget.js`).
  `CLEANUP_INTERVAL_MINUTES` 60 -> 12: 5 runs/hour x `PURGE_BATCH_LIMIT` 15 = 1,800 jobs/day, just
  above `MAX_LEASES_PER_UTC_DAY` (1,750), the most the Worker can finish. At 15/hour, 18,500 acked
  jobs were waiting for their rows and B2 objects to be released. The per-run limit is bounded by
  the 50-subrequest Free ceiling (2 B2 deletes per job), so the cadence rises instead.
  `validateConfig` now refuses a cleanup capacity below the lease cap, and the DO row-write
  projection counts retirement at the larger of the lease cap and the cleanup capacity
  (3 x 5,800 + 34 x 1,750 + 6 x 1,800 + 1,440 = 89,140 <= 90,000), so a faster cadence cannot
  quietly turn a terminal backlog into a row-write burst.

- **DO row writes per LLM job cut further (tier 4): per-route ledger batching and a leaner
  bundle table** (`workers/llm-dispatch-v2/src/coordinator.js`). Measured under workerd: 21.3 ->
  20.05 billed rows per completed job with the benchmark's 3-routes-per-bundle spread, plus ~0.25
  more from the retention prune no longer needed; bundles that put several jobs on one route save
  up to ~1.5 per job.
  - *Route/provider ledger writes batched per claim and per completion (P1).* A claim now
    advances each route's and provider's pacing ledger in memory and writes it once, rather than
    once per admitted job. `completeBatch` folds same-route success settlements (release,
    settle-to-actual, backoff reset) into one routes UPDATE per route; any non-success write to a
    route first flushes that route's pending successes, so statement order -- and the final
    backoff state -- is exactly what per-job writes produced. The TPM-window adjustment is summed
    per claim-time window and applied only for the window still current.
  - *Leaner bundle table (P3).* `bundles` is `WITHOUT ROWID` (no separate primary-key autoindex:
    insert 3 -> 2 rows), and a bundle is deleted when its last job settles instead of being marked
    `completed` and pruned seven days later (2 + 1 rows -> 1). The one-time rebuild copies only
    active/expired bundles; retained completed rows, which nothing reads, drop with the old table.
    Expired bundles keep the existing retention prune.
  - *Bundle size (P2) deliberately unchanged:* `MAX_BUNDLE_JOBS` is bounded by the 50-subrequest
    per-invocation ceiling it shares with cleanup (2 B2 calls + 1 gateway call per job), not by
    rows; with P3 each bundle now costs ~4 rows, so larger bundles would save at most ~0.3 per job.

- **DO row writes per LLM job cut a further ~16% (tier 3): consumption-based retirement and
  trigger-free queue counter** (`workers/llm-dispatch-v2/src/`, `citypods/compute/llm.py`).
  Measured under workerd: 25.3 -> 21.3 billed rows per completed job (44.3 -> 21.3 across tiers
  1-3, ~2.1x the jobs per day under the same row budget).
  - *Consumption-based retirement, never age-based.* After `poll_batch` durably persists a
    completed result (`write_deferred`), the client deletes that job's B2 payload and result
    objects -- using the keys the coordinator reports for that row -- and calls the new
    `/v2/jobs:retire-batch`, which deletes the row only if it is still `completed` with the same
    `result_key` (1 billed row, versus ack 2 + cleanup 1 plus two Worker-side B2 deletes). Nothing
    is ever deleted by upload age, so a long-queued job's payload is never at risk; queued,
    leased, failed, superseded and validation-failed jobs are untouched and keep the ack/cleanup
    path, which is also the fallback for any delete or retire failure. A concurrent consumer that
    polled before the delete sees the missing result as pending and finds the persisted record on
    its next lookup. Opt out with `CITYPODS_LLM_DISPATCH_V2_CLIENT_RETIRE=0`.
  - *Queued-job counter without per-row triggers.* The three `trg_jobs_queued_count_*` triggers
    (a billed row per insert, lease and requeue) are dropped; the count is maintained by explicit
    deltas folded into scheduler UPDATEs the hot paths already make, and recounted exactly once an
    hour by the scheduled cleanup (`recountQueuedJobs`), which also heals direct Data Studio edits.
    The count is diagnostic only (stats, empty-claim reason), never an admission input.

- **DO row writes per LLM job cut a further ~17% (tier 2): batched and folded bookkeeping writes**
  (`workers/llm-dispatch-v2/src/coordinator.js`). Measured under workerd: 30.3 -> 25.3 billed rows
  per completed job (~24.6 once calibration windows are full); a retried attempt 32 -> 29.
  - The per-purpose ingress ledger is upserted once per purpose per `enqueueBatch`, not per job.
  - A successful completion releases its reservation, settles to actual usage, and clears route
    backoff in ONE `routes` UPDATE instead of three.
  - `job_models` is rebuilt (once, bounded by the queued backlog) as a `WITHOUT ROWID` table
    clustered on the admission scan order, with a `UNIQUE (job_id, model)` index: 2 billed rows per
    indexed model instead of 3, same uniqueness, no sort in the claim scan.
  - `attempts` drops its `created_at` index; retention pruning reads oldest-first by rowid.
  - Token calibration persists every completion until a key's 32-sample window is full, then a
    deterministic 1-in-4 sample by job id (the learned p95 refreshes ~4x slower).
  - A claimed tick writes the scheduler row once (bundle counter folded into the claim snapshot).
  No data loss or behavior change beyond calibration refresh rate. The one-time `job_models`
  rebuild writes ~2 billed rows per queued job-model row on first start after deploy.

- **DO row writes per LLM job cut 32% (tier 1): three redundant `jobs` indexes dropped**
  (`workers/llm-dispatch-v2/src/coordinator.js`). Cloudflare bills every index entry a write
  touches, and a job is inserted once and changes state ~4 times, so each index on `jobs` cost ~4-5
  billed rows per job. `idx_jobs_state_updated` (an exact prefix of `idx_jobs_state_updated_id`),
  `idx_jobs_state_priority_created` (obsolete since `job_models` took over admission ordering), and
  `idx_jobs_purpose_state_created` (no query used it) are dropped on startup; every state-filtered
  query still seeks on `idx_jobs_state_updated_id` (planner-verified, rows-read guards pass).
  `attemptStarted` no longer bumps the indexed `updated_at`, which nothing reads for a
  non-terminal job. Measured under workerd: 44.3 -> 30.3 billed rows per completed job (enqueue
  12 -> 9, claim 9.9 -> 6.9, attempt start 6 -> 4, complete 10.3 -> 7.3, ack 5 -> 2); a retried
  attempt 40 -> 32. No data or behavior change; dropping an index writes no rows.

- **LLM dispatch budgets re-derived from measured billed DO rows**
  (`workers/llm-dispatch-v2/src/write_budget.js`, `wrangler.jsonc`, `config/site_config.yml`).
  The Free plan's 100,000 DO rows written per day is account-wide, and Cloudflare bills every index
  entry and trigger write. The old arithmetic ("~7 lifecycle writes per job", 24,000 ingress units)
  understated the real cost ~5x and never bounded dispatch; 2026-09-23 reached 97,877 rows by
  15:00 UTC. `bench/rows-written/` now measures each lifecycle phase under workerd (ingress 3 rows per
  write unit, claim 9.4/bundle + 7.6/job, attemptStarted 6, completeBatch 10.3, ack 5, purge 1,
  idle tick 1); for 2026-09-22's counts it predicts 70.2k rows against 71.1k billed.
  - New `MAX_LEASES_PER_UTC_DAY` (1,750) caps provider attempts per day; claims stop with
    `daily_lease_limit` and the counter (`lease_count_today`, exposed in `/v2/stats`) resets at
    00:00 UTC. `MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` 24,000 -> 5,800 and `MAX_JOBS_PER_UTC_DAY`
    8,000 -> 1,450. Worst case: 17,400 + 70,000 + 1,440 = 88,840 rows, under the new
    `DO_ROWS_WRITTEN_DAILY_BUDGET` (90,000), which `validateConfig` now enforces at deploy.
  - Lane budgets rescaled to fit (reservations 13,000 -> 3,780 of 5,800): chapter-agenda 500
    jobs/day, prelabeler 300, tagger 300, locator 150, shadow evaluator 60, and smaller research
    lanes. Sustained end-to-end throughput is ~1,300 LLM jobs/day on the Free plan; raising it
    means fewer billed rows per job (e.g. dropping the redundant `idx_jobs_state_updated` index)
    or Workers Paid.
  No recipe or pipeline-version change; nothing is re-queued. Producers that exceed their smaller
  lane budgets are deferred at ingress (0 rows written) and retried on later runs.

- **Pre-labeler batches sized to Google AI Studio's Gemma ceiling; gemma-4-26b shadow evaluator**
  (`citypods/tags.py`, `citypods/stages.py`, `citypods/llm_evaluation.py`, `config/site_config.yml`,
  `scripts/reconcile_stuck_chapter_agenda.py`).
  - *Sizing*: batches were sized to `tpm - 1024` of the model's first route and ignored its
    `hard_input_ceiling`, so ~85% of `google/gemma-4-31b-it` jobs (10-14k tokens) could not use the
    two 14,400-RPD AI Studio routes. Batches are now sized to the model's highest-daily-quota live
    route: raw input <= ceiling / `input_token_ratio` (8,333 for Gemma), and scaled input plus the
    batch's output budget within one minute of that route's TPM. The `topic-tags:prelabeler` lane's
    daily budget rises 5,000 -> 8,000 write units (2,000 jobs/day); its reservation is unchanged.
  - *Shadow evaluator*: a new audit-only `topic-tags:prelabeler-shadow` lane runs the identical
    prompt with `google/gemma-4-26b-a4b-it` (its own free Gemini quota) on subjects whose
    production assessment is current, storing `prelabeler_shadow_*` fields that never affect
    admission or display (`tagging.prelabeler.shadow_enabled`). Human reviews of those subjects are
    mirrored into the shadow's own calibration row, translated through the tag's truth (a shadow
    `needs_human_review` is not scored), and the weekly digest gains an "Evaluator comparison"
    section with per-evaluator precision and decision agreement. No reviewer load is added.
  - *Superseding old oversized batches*: `reconcile-stuck-chapter-agenda.yml` /
    `reconcile_stuck_chapter_agenda.py` accept `--lane topic-tags:prelabeler`, which cancels and
    discards aged Gemma pre-labeler batch handles (`<16hex>-<16hex>` recipes only) so the next tag
    run re-batches the still-pending candidates.
  Backfill: no recipe or schema version changes. Candidates with a current production assessment
  are never re-evaluated; only still-pending candidates are re-batched (new batch keys, new jobs).
  The shadow evaluator backfills gradually under its per-run cap (1,000 episodes): the tag lane's
  run-level pre-filter (`episode_needs_tagging`) and `TagsStage` share one shadow-pending
  predicate (`tags.needs_shadow_prelabel`), and the candidate window counts the shadow cap.
  - *Fixed with it*: the tags stage's completion marker fingerprints tag inputs only, so an
    episode marked complete was skipped by the completion cache even when evaluator work was
    owed -- which would have blocked the shadow backfill, and equally any production
    re-evaluation after a pre-labeler model or `llm_schema_version` change. `stage_is_dirty` now
    treats such episodes as dirty (`tags.episode_evaluator_work_pending`) whenever a tag backend
    is configured.
  - A route whose limits leave no pre-labeler input budget now raises instead of silently
    producing `payload-too-large` forever, and the reconcile `--lane topic-tags:prelabeler`
    resolves the production model from the `--site-config` it was given.

- **LLM dispatch throughput: route cleanup, a usable dispatch window, token calibration, and
  head-of-line admission** (`config/provider_limits.yml`, `workers/llm-dispatch-v2/`,
  `scripts/compile_llm_limits.py`, `citypods/compute/llm_policy.py`, `citypods/compute/llm_scheduler.py`,
  `config/site_config.yml`). A 2026-09-23 throughput review found the Worker dispatching ~1,000-2,000
  calls/day against a ~5,600/day write-bounded ceiling while Gemma, Flash Lite, and Nemotron capacity
  sat idle.
  - *NVIDIA prioritizes Nemotron 3 Ultra*: NVIDIA's Gemma route (172s median) and OpenRouter's two
    Gemma legs (~99% upstream 429s) are paused with `rpd: 0`; kimi-k3 and the DeepSeek route drop to
    concurrency 1; NVIDIA provider concurrency rises 2 → 3.
  - *DeepSeek v4.1*: NVIDIA retired `deepseek-v4-pro-0813`, `deepseek-v4-flash-0731`, and
    `gpt-oss-120b` (410 Gone). The new `nvidia_deepseek_v4_1_flash_free` route serves three pools
    through the new `also_serves` route field (one ledger): exact `deepseek/deepseek-v4.1-flash`,
    pooled `deepseek/deepseek-v4-flash` (with OrcaRouter), and `deepseek/deepseek-v4-pro`.
    `gpt-oss-120b`'s NVIDIA leg is paused. The `tournament:tag` contestant becomes the exact
    `deepseek/deepseek-v4.1-flash` pool so one contestant is always one model; its tournament
    win-rate history restarts under the new name.
  - *Dispatch window*: `ESTIMATED_CALL_DURATION_CEILING_SECONDS` 20 → 2 and `DISPATCH_WINDOW_SECONDS`
    25 → 30. The old pair admitted only jobs startable in the first 5s of each window although the
    window only bounds call *starts* (a started call is bounded by `MAX_RESPONSE_SECONDS`).
  - *404/410 → `route_unavailable`*: requeues the job and stands the route down
    (`ROUTE_UNAVAILABLE_BLOCK_SECONDS`, 6h) instead of failing the job terminally while the route
    kept full capacity (22-28 locator/moments jobs a day).
  - *Token calibration*: new route field `input_token_ratio` (measured from 1,727 paired B2
    payload/result samples) scales the chars/4 estimate before ceiling/context/TPM checks in both
    Python and the Worker. The Worker's never-decreasing `margin_tokens` reservation floor (one 15k
    Gemma batch made every later Gemma job reserve >14.4k/min) is replaced by a bounded window of
    recent input ratios and output sizes, and successful completions settle the token bucket to
    actual usage.
  - *Head-of-line*: when every route of a model that has capacity carries a size ceiling, the claim
    looks up to `MAX_CANDIDATE_LOOKAHEAD` (32) queue entries deep for jobs that fit, instead of
    stalling behind oversized queue-head jobs.
  No recipe, lane-string, or pipeline-version change, so deploying this does not re-queue any
  existing job or artifact (at runtime, a job that hits a 404/410 route is requeued as described
  above). Stored artifacts are unaffected. The Worker's existing `estimates` rows start a fresh calibration window (the old
  single-total summaries carry no input/output split).

- **Raised the validated LLM dispatcher and chapter-agenda intake limits**
  (`workers/llm-dispatch-v2/wrangler.jsonc`, `config/site_config.yml`).
  `MAX_IN_FLIGHT_LLM_CALLS` rises from 8 to 12 after production telemetry repeatedly exhausted
  that gate while a bundle slot remained free. The chapter-agenda lane now funds 1,500 daily jobs
  (6,000 daily write units) rather than 1,000 (4,000 units), with its per-run cap kept equal to
  its daily budget. The global 24,000-unit ingress budget, chapter-agenda's 2,000-unit reservation,
  per-provider and per-route limits, recipe schema, and backfill behavior are unchanged.

### Fixed

- **Unexpected-body TIF policy enforcement (proposed).** Remedy prompts receive each source
  aggregate policy, and local validation blocks district recreation and wrong feed ownership.
  Unmarked district-name clues require manual identity confirmation. The remedy recipe changes
  to `direct-v5-aggregate-policy`; remedy already bypasses result caches, so no stored catalog
  artifacts are invalidated and no audio/enrichment backfill is triggered.

- **Direct LiteLLM calls now have a bounded 720 s default timeout** (`citypods/compute/llm.py`,
  `tests/test_compute_llm.py`, `LLM_SETUP.md`). `LLMBackendConfig.timeout_seconds` (30 s,
  `LLM_TIMEOUT_SECONDS`) only covered HTTP calls to the dispatch Worker; direct provider calls
  (Instructor and native structured paths, and the unstructured direct path, with or without a
  policy) got a `timeout` only when the job's `inputs` carried one, and only `audit_remedy` sets
  one. Every other direct call fell back to LiteLLM's 6000 s `request_timeout`, and on 2026-09-24 a
  chapter-agenda benchmark hung for about 40 minutes on NVIDIA `deepseek-v4.1-flash`. A new
  `direct_timeout_seconds` (default 720 s, matching the v2 Worker's `MAX_RESPONSE_SECONDS`;
  env `LLM_DIRECT_TIMEOUT_SECONDS`) is now applied by `_provider_options(direct=True)` via
  `setdefault`, so a job-level `timeout` still wins. A blank env value keeps the default; zero,
  negative or non-finite values fail at startup. Deferred-dispatch capsules (`llm_deferred.py`) now
  persist the job's `timeout` and its `output_token_budget`, which were previously dropped, so a
  rebuilt job fell back to 1,024 output tokens. Older capsules keep the old defaults. The dispatch
  payload is unchanged. No pipeline version, recipe, or stored-artifact change.

- **Gemini daily request-quota 429s now use the provider reset window** (`citypods/compute/
  llm_failure_class.py`, `workers/llm-dispatch-v2/src/classify.js`). Google AI Studio's
  array-wrapped error identifies this condition in `QuotaFailure.violations[].quotaId` as
  `GenerateRequestsPerDayPerProjectPerModel-FreeTier` (and in the quota metric), while its
  `RetryInfo` may still advertise a short delay such as 30 seconds. Both classifiers now inspect
  those structured identifiers, classify the response as `own_rpd`, and let the existing daily
  reset handling ignore the short retry hint. No pipeline, recipe, or stored-artifact backfill is
  required.

- **A 404 no longer blocks a route for six hours** (`workers/llm-dispatch-v2/src/classify.js`).
  #1831's `route_unavailable` rule treated every 404/410 as "model retired" and stood the route
  down for `ROUTE_UNAVAILABLE_BLOCK_SECONDS` (6h). At ~06:00 UTC on 2026-09-23 NVIDIA's Nemotron 3
  Ultra backend went down and answered 404 -- directly and through OpenRouter and Kilo, which both
  front the same NVIDIA backend -- so all three chapter-agenda routes were blocked until ~12:00 UTC
  and dispatch stopped, although the model was serving again within the hour. Only 410 Gone now
  means retired; a 404 takes the upstream-capacity path (job requeued on the upstream budget,
  escalating 15s-5min route cooldown). Routes already blocked by the old rule stay blocked until
  their stored `blocked_until` passes or it is cleared by hand.

- **Restore detailed Durable Object scheduler diagnostics to the deferred sweep**
  (`citypods/compute/llm.py`, `scripts/llm_deferred_sweep.py`). The four-times-daily sweep now
  explicitly requests authenticated `GET /v2/stats?detail=1` once at startup, preserving route,
  queue-history, and failure diagnostics in its summary. Routine producer telemetry retains the
  constant-cost `/v2/stats` request, so this does not restore the former per-worker read load.
  No LLM throughput guard, model route, recipe, stored artifact, pipeline version, or catalog
  backfill changes.

- **Bound automatic v2 Durable Object scheduler snapshots by queue history**
  (`workers/llm-dispatch-v2`, `scripts/llm_submission_telemetry.py`). Producer workflows now use
  a constant-cost scheduler summary instead of the historical queue diagnostic; the exact queued
  count is maintained by SQLite triggers in the singleton scheduler row, with one legacy-count
  migration on first access. Empty claims use that counter rather than probing queued jobs, so the
  result remains exact beyond the previous 1,000-row cap. Historical diagnosis remains an explicit
  authenticated `GET /v2/stats?detail=1` action. No LLM throughput guard, model route, recipe,
  stored artifact, pipeline version, or catalog backfill changes.

- **Defer only the affected R7 episode when its timed-word sidecar is temporarily unreadable**
  (`citypods/stages.py`). The diarization lane now catches an exhausted transient object-storage
  read both while collecting candidates and immediately before running a claimed candidate. It
  records the stable `timed-words-unavailable` deferral and continues the remaining pilot queue,
  rather than failing the whole workflow. The worker-time path also avoids persisting a
  `speakers_error` for a transient prerequisite outage, so the next scheduled run retries it
  cleanly. This is error handling only: it does not change the diarization recipe or invalidate
  existing speaker artifacts.

- **Parallelize `reconcile_stuck_chapter_agenda.py`'s discard pass and give it a self-bounded
  wall-clock budget** (`scripts/reconcile_stuck_chapter_agenda.py`,
  `.github/workflows/reconcile-stuck-chapter-agenda.yml`). A production `--apply` run classified
  34,477 registry records in ~11 minutes but then ran for another 1.5+ hours and still didn't
  finish before the workflow's 110-minute step timeout killed it -- with nothing captured in the
  uploaded report, despite real B2/R2 mutations having already happened. Root cause: `_apply()`'s
  discard loop called `discard_deferred()` (a CAS lease-acquire + read + delete + index-cleanup)
  once per candidate, fully sequentially, even though each candidate's operations target an
  entirely independent `recipe_hash`-keyed object with no shared lock (confirmed safe to
  parallelize). With `--older-than-hours` set aggressively low, thousands of chapter-agenda
  candidates each cost several sequential network round trips. The discard loop now runs on a
  bounded thread pool (`DISCARD_WORKERS = 16`, mirroring `SNAPSHOT_READ_WORKERS`/
  `_STATE_SYNC_MAX_WORKERS`'s existing convention for this exact class of independent B2/R2
  operation). The script also now self-bounds to a wall-clock deadline
  (`--run-time-budget-minutes`, default 100, mirroring `scripts/llm_deferred_sweep.py`'s own
  `_StopState`/`--run-time-budget-minutes` convention and installing the same SIGINT/SIGTERM
  handlers) across both the registry load and the apply/discard phase, so an unexpectedly large
  registry now stops the run cleanly with a complete, honest report -- what happened, and
  `deadline_reached`/`omitted` counts for what's left -- instead of being killed by the external
  step timeout with an empty report. `run_time_budget_minutes` is also now a configurable
  `workflow_dispatch` input, mirroring `older_than_hours`/`max_row_writes`. The discard loop also
  now prints periodic progress to stderr (`DISCARD_PROGRESS_INTERVAL`, mirroring
  `repair_deferred_index`'s own `progress_interval` convention) -- the timed-out run's own
  workflow log had zero output for its entire ~1h39m apply phase, so there was no way to tell
  afterward how much of it actually happened; a live run is now observable as it goes, not only
  from a final report a killed process might never reach.

  A structurally identical unparallelized-discard-loop pattern exists in
  `citypods/compute/llm_deferred.py`'s `prune_expired_deferred_snapshot` (used by the
  `--full-prune-only` sweep mode) -- not yet observed timing out in production at the same scale,
  left as a known follow-up rather than fixed here.

- **Accept GitHub Actions' decimal-formatted `workflow_dispatch` number inputs in maintenance
  scripts** (`scripts/reconcile_stuck_chapter_agenda.py`, `scripts/probe_granicus_sustained.py`,
  `scripts/probe_granicus_chunked.py`, `scripts/remedy_unexpected_bodies.py`,
  `scripts/spike_r2_cas.py`). A `workflow_dispatch` input declared `type: number` renders as a
  decimal-formatted string (e.g. `"25000.0"`) even for a plain integer value or default, but each
  of these scripts fed that value straight into an `argparse` argument declared `type=int` --
  `int("25000.0")` raises `ValueError`, so any manual dispatch of `reconcile-stuck-chapter-agenda`
  failed immediately with `argument --max-row-writes: invalid int value: '25000.0'` (and the same
  shape for the other four). Each now uses a small `_whole_int` parser (`float(value)` then
  validate `.is_integer()`) instead, mirroring the pattern `probe_granicus_transport.py`'s own
  `_nonnegative_integer`/`_mib_to_bytes` already used successfully for this exact GitHub Actions
  quirk. Found via an audit for the same shape after `reconcile-stuck-chapter-agenda` was reported
  broken; no other instance exists in the workflow set (checked every `type: number`
  `workflow_dispatch` input's downstream consumer, including bash integer comparisons and
  `github-script` steps).

- **Give chapter-agenda/chapter-locator/prelabeler/discovery/tournament LLM calls a real
  output-token budget** (`citypods/chapter_jobs.py`, `citypods/chapter_titles.py`,
  `citypods/tags.py`, `citypods/discovery/classify.py`, `citypods/tournament.py`). These jobs
  never set `max_tokens`, so every dispatch silently fell back to `LiteLLMBackend`'s generic
  1024-token default -- far below what `config/site_config.yml`'s own benchmark documented
  (max_tokens=32768 for chapter-agenda's Nemotron route) or what `chapter_locator.py`'s
  `LOCATOR_OUTPUT_TOKEN_RESERVE` (16384) already assumed when fitting a request into a route's
  context window. Multi-item agenda extractions and locator anchor lists were routinely cut off
  mid-JSON, producing "not valid JSON" and unrecoverable grounding failures on the large majority
  of completions (observed: 1803/1813 chapter-agenda attempts and 72/72 chapter-locator attempts
  erroring in one CI run). The topic-tags prelabeler had the same problem at the opposite end -- a
  flat 1024-token budget regardless of batch size, when a batch can hold up to 100 assessments;
  its budget now scales with the candidate count. City-discovery classification
  (`classify-civic-platforms`) had no budget at all despite an unbounded response schema. The LLM
  tag tournament's pairwise judge also had none, though its small schema meant 1024 was in
  practice enough; it now states its budget explicitly instead of relying on the silent fallback.
  A new static audit (`tests/test_llm_job_token_budgets.py`) scans every `citypods/*.py`
  `structured_output` job-payload literal and fails if `max_tokens` is missing, so a future lane
  can't reintroduce this class of bug silently.

- **Stop a chapter-agenda/chapter-locator episode from retrying the same dead job forever**
  (`citypods/stages.py`, `citypods/compute/llm_deferred.py`). When a completed LLM response
  failed local validation (exactly the truncated-JSON failure mode above), the episode's own
  `status: "pending"` pointer was never cleared, so every subsequent run re-fetched the identical
  already-resolved response and failed identically -- permanently, since nothing ever gave it a
  fresh recipe. Both stages now retire that pointer on a finalize failure (locator retiring only
  its own `locator_status`/`locator_recipe`/`locator_job_ref` fields, leaving chapter-agenda's
  fields on the same dict untouched) so the next run dispatches a genuinely new job. Clearing the
  episode's own pointer is necessary but not sufficient, though: `write_deferred` never downgrades
  an already-completed registry record, and `enqueue_batch` serves any `look_up_deferred` hit that
  is a `JobResult` straight back out (`cached_completed`) with no new LLM call at all -- so a
  *second* validation failure under an otherwise-unchanged (content-addressed) recipe would have
  gone right back to being permanently stuck, just one bump-cycle later, since nothing deleted the
  bad completed record itself. A new `discard_completed_result` (compare-and-delete, mirroring
  `discard_deferred`'s/`discard_terminal_failure`'s existing safety pattern so a stale reader can
  never clobber a newer write) now removes that record on a genuine finalize failure -- but not on
  an artifact-storage write failure after a *good* response, which is a different, transient
  failure mode that must not discard an otherwise-valid completed result.

  **Backfill:** `CHAPTER_AGENDA_PIPELINE_VERSION` (2 -> 3) and `chapter_jobs.py`'s
  `LOCATOR_PROMPT_VERSION` (locator-v1 -> locator-v2) both bumped -- these feed their job's own
  recipe hash, which is what actually lets a fresh dispatch bypass a pre-fix job's dead-end
  terminal record at the Worker rather than being handed the identical broken content again. For
  both lanes this also forces every previously-*completed* artifact to be re-extracted (not just
  the ones that errored outright): a "successful" 1024-token-budget response may just have closed
  valid-but-incomplete JSON before the cap, silently under-counting agenda items/locator anchors
  rather than failing loudly. `ChapterBoundaryLocatorStage` previously had no
  `is_current_artifact`-style check of its own on `locator_status == "completed"` reuse (a real
  gap: a `LOCATOR_PROMPT_VERSION` bump alone would only have dirtied the outer `stage_is_dirty`
  marker, which the stage would then have silently re-stamped as current without recomputing); it
  now has one (`is_current_locator_artifact`, comparing each completed episode's stored
  `locator_model`/`locator_prompt_version` against the current constants), mirroring
  chapter-agenda's own check. The same gap existed one level higher: `episode_needs_chapter_agenda`
  /`episode_needs_chapter_locator` -- the pre-filter `run.py` applies to candidate episodes
  *before* either stage ever runs, for every `--lane chapter-agenda`/`chapter-locator`/`chapter`
  workflow invocation -- had no staleness awareness at all, so a completed-but-stale episode would
  never have reached either stage's own reuse check in the first place; both now apply the same
  model/version check. Both re-queues are gradual,
  bounded by each lane's own `max_dispatches_per_run`/daily budget, not instant.

- **Break StageStats.errors' 3-sample cap and add a reason breakdown** (`citypods/run.py`). A
  stage reporting hundreds of errors showed only a raw count and 3 raw sample strings in the build
  log -- exactly how the max_tokens bug above stayed invisible for so long: nothing surfaced
  *which* failure mode dominated. The sample cap is now 10, and a new `_error_reason()` masks
  variable substrings (episode uids, hex ids, item counts) so repeated failures of the same kind
  collapse into one bucket with a count, mirroring how `StageStats.defer_reasons` already buckets
  deferrals. Printed to the build log only, never added to the JSONL telemetry artifact (which
  `llm_submission_telemetry.py`'s own module docstring says must never carry "results").

- **Emit `llm_submission_stage` telemetry from the LLM tag tournament** (`citypods/tournament.py`).
  Every other LLM-producing lane's per-run activity (ran/reused/backlog/errors) shows up in the
  same CI telemetry dashboard used to diagnose the issues above; the tournament's `run()` never
  called `record_stage_activity`, leaving it invisible in that dashboard even though its own
  producer/ingress telemetry was already wired up.

- **Stop pending R6 handles from consuming fresh-dispatch budget** (`citypods/stages.py`). The shared
  moment extraction/judge cap now counts only new queue admissions; already-pending and cached
  deferred jobs can be reconciled without starving the other R6 verb. No model or route change and
  no pipeline-version/backfill change.

- **Normalize common structured-output wrappers once at the LLM boundary**
  (`citypods/compute/structured.py`). Fenced JSON, reasoning blocks, and the pre-labeler's
  provider-specific bare assessment list are now parsed before the existing per-verb Pydantic
  contracts validate them. Semantic grounding and locator unit checks remain strict.

- **Decode v2 Worker scheduler stats from their actual schema** (`scripts/llm_submission_telemetry.py`).
  Workflow summaries now expose active bundles/calls, claim reasons, and queued-by-model data
  instead of silently reporting nulls. No pipeline-version/backfill change.

- **Bound v2 Durable Objects cleanup row reads** (`workers/llm-dispatch-v2`). Terminal job cleanup
  and bundle pruning now query each terminal state separately and merge bounded per-state results
  in memory, avoiding SQLite temp-B-tree global sorts that read terminal history before applying
  `LIMIT`. The row-read regression guard now rejects those plans on growable tables; no schema,
  pipeline, or backfill change is required.

- **Bound stuck chapter-agenda reconciliation's v2 cancellation writes**
  (`reconcile-stuck-chapter-agenda.yml`, `scripts/reconcile_stuck_chapter_agenda.py`). Apply runs
  now default to a conservative 25,000 billed row-write budget, retain candidates beyond the budget
  for a later run, and report the estimated cancellation usage instead of exhausting the Durable
  Objects Free allowance in one pass.

- **Classify actionable AI Gateway failures before generic retries** (`workers/llm-dispatch-v2`).
  Gemini's structured `RetryInfo` delay and array-wrapped errors are now read from the single
  response body. Provider overload 503s and 504 timeouts use the existing route-only upstream
  capacity retry budget, while explicit provider input/context-limit errors get one bounded
  requeue after a short route quarantine so a longer-context sibling can serve the job. Malformed
  response text is retained only as a 4 KiB in-memory classification hint; no new diagnostic rows
  or per-request writes are added.

- **Continue stuck chapter-agenda reconciliation past transient record-read failures**
  (`scripts/reconcile_stuck_chapter_agenda.py`). An unavailable canonical deferred record is now
  retained and reported while the apply pass continues with other candidates; the run remains
  non-successful so the retained record can be retried on the next run.

- **Give stuck chapter-agenda reconciliation enough wall-clock budget** (`reconcile-stuck-chapter-agenda.yml`).
  The full deferred-registry maintenance pass now has a 120-minute job budget and a 110-minute
  classify-step limit, leaving time for its report artifact and making a future overrun fail
  visibly instead of being reported as a grey job cancellation.

- **Bounded endpoint-contract listing confirmation retry** (`citypods/contracts.py`). A provider
  listing that fails with a transient transport error now receives one separate confirmation
  attempt before the monitor files a contract issue. Persistent transport failures and semantic
  endpoint/parse failures remain failing results.

- **Retry provider-side NVIDIA missing-function 404s** (`citypods/compute/llm_failure_class.py`,
  `citypods/compute/llm.py`, and both dispatch Workers). NVIDIA NIM can return HTTP 404 with a
  `Function id ... is not found` body when a hosted deployment disappears; that response is now
  classified as `upstream_capacity` so the route is cooled down and configured backup models can
  take over. Ordinary unknown-model 404s remain terminal request defects.

- **Enforce paused `rpd: 0` routes in v2 admission** (`workers/llm-dispatch-v2/src/routes.js`,
  `workers/llm-dispatch-v2/src/pacing.js`). A paused free route could remain in a logical model's
  eligible list and pass the pacing check as immediately ready, causing free-only jobs to call a
  disabled provider instead of deferring. Paused routes are now filtered before admission and fail
  closed in the pacing primitive as well.

### Added

- **Historical feed coverage assessment (2026-10-02).** A source/label inventory and seven
  separately reviewable policy directions cover the residual #1747 backlog after the proposed
  TIF migration. Recommendations await category approval; no residual feed or exclusion changes
  have been applied.

- **Per-workflow LLM submission throughput telemetry** (`citypods/compute/llm_submission_telemetry.py`,
  `scripts/llm_submission_telemetry.py`, and the LLM producer workflows). Each run now records
  payload-free candidate disposition, fresh v2 admissions versus idempotent replays, ingress
  rejection reasons, batch staging/request/persistence timing, final LLM-stage defer reasons, and
  start/end Worker scheduler snapshots. The workflow step summary renders these dimensions together
  so producer, ingress, and Worker-execution bottlenecks can be distinguished without prompt or
  result logging. No pipeline version or backfill change.

- **Weekly full-registry cleanup for deferred LLM records** (`llm-deferred-full-prune.yml`,
  `scripts/llm_deferred_sweep.py`). The normal six-hour sweep uses pending indexes and therefore
  cannot rediscover completed records after they leave those indexes. A weekly, main-only
  maintenance run now lists the canonical registry and applies the existing 38-day TTL/deadline
  policy with compare-before-delete checks, including dispatch-object and reservation cleanup.

- **Stuck chapter-agenda reconciliation** (`scripts/reconcile_stuck_chapter_agenda.py` and
  `reconcile-stuck-chapter-agenda.yml`). A dry-run-first maintenance pass now reads the full
  deferred registry, classifies legacy-model or age-stuck agenda handles, batch-cancels queued v2
  refs, and supersedes safe client-side deferred records. Leased/in-flight jobs remain fenced to
  normal completion; the next chapter-agenda run recreates superseded work under the current
  Nemotron/Gemini policy.

- **Serialize deferred-record replacement and discard** (`citypods/compute/llm_deferred.py`).
  Producer writes and explicit supersession now share a short-lived R2 coordination lease because
  B2 has no conditional-delete primitive. Unsupported persisted remote handles are retained by
  the stuck-agenda reconciler instead of being mistaken for synthetic client-side work.

- **V2 dispatcher admission diagnostics** (`workers/llm-dispatch-v2/src/coordinator.js` and
  `src/index.js`). Every scheduled claim now records its outcome in the bounded `scheduler` row
  and exposes the last reason, daily reason counts, candidate rejection counters, route/provider
  concurrency rejections, and current leased counts through the authenticated `/v2/stats` probe.
  Empty cron ticks also emit a structured `scheduled_claim_empty` log, distinguishing global
  bundle/in-flight ceilings from route capacity and route/provider concurrency without requiring a
  live provider probe.

- **Airforce `codestral-latest` and `kimi-k2.7-code` free routes (`config/provider_limits.yml`,
  `workers/llm-dispatch-proxy/src/dispatch_limits.json`,
  `workers/llm-dispatch-v2/src/dispatch_limits.json`, `citypods/compute/llm_routes.json`).**
  Retains the `airforce` provider with two operational models passing the Gemma-4 quality floor:
  `mistral_codestral_airforce_primary` pooling with `mistral/codestral-2508` (providing an
  additional free capacity leg alongside native Mistral accounts), and
  `airforce_kimi_k2_7_code_primary` for `moonshotai/kimi-k2.7-code`.

- **Generic "preferred + backup model after N failed attempts" dispatch infrastructure**
  (`citypods/compute/llm_lanes.py`'s `LaneConfig.backup_models`/`backup_after_attempts`,
  `citypods/compute/llm_policy.py`'s matching `LLMRequestPolicy` fields,
  `workers/llm-dispatch-v2/src/routes.js`'s `backupModelsActive`/`modelsForJob`). Any
  `queue_only` lane may now declare backup models that become eligible once a queued job's
  Worker-durable `jobs.attempts` counter crosses a configured threshold without a successful
  response, or the job has already needed a JSON-schema-validation correction
  (`jobs.schema_retry_count >= 1`, carried forward — not reset — across `schemaRetry` clones so a
  chain of corrections crosses the same threshold as plain dispatch retries; the ingress write-unit
  charge for a correction clone is computed from that same incremented count, not the source job's
  pre-correction one, so a clone that activates backup-model indexing is charged for those extra
  index rows rather than undercounted). Enforced through the
  same ingress lane allowlist as `models` (`_modelsOutsideLane`), and never counted in a job's
  per-job write-unit cost at enqueue time. Direct-mode (non-`queue_only`) dispatch has no
  persistent cross-run attempt counter today and does not honor these fields — a Worker-only
  scope, deliberately, since it's what every current consumer (`chapter-agenda`) uses.
  - `completeBatch` raises its own class-specific retry ceilings (`MAX_5XX_RETRIES`,
    `MAX_UPSTREAM_CAPACITY_RETRIES`) to `backup_after_attempts + <that class's own budget>` for a
    job with backups configured (`_retryCeiling`, `coordinator.js`) — without this, a raw 5xx (the
    realistic dominant failure mode for a best-effort free route) would terminally fail the job on
    its second attempt, long before `attempts` could reach a double-digit threshold, making
    backups unreachable in practice (caught in review).
  - `_backupThresholdBelowLaneMinimum` (`coordinator.js`) rejects a job whose own
    `policy_json.backup_after_attempts` undercuts its lane's compiled minimum
    (`backup_after_attempts_below_lane_minimum`), the same way `_modelsOutsideLane` already
    constrains *which* models a job may name — `scripts/compile_llm_lanes.py` now compiles
    `backup_after_attempts` into the reservation map alongside `backup_models`.
  - `pollBatch` now resolves a completed job's actual route (`lease_route_id`) back to its
    canonical model (`routes.js::modelForRouteId`, a cached reverse of `model_routes_map`) and
    returns it; `citypods/compute/llm.py`'s poll path now prefers that over the stale
    enqueue-time-guessed `JobHandle.model` when building the final `JobResult`. Without this, a
    job that completed on a backup route would still be recorded under its primary model.

- **OrcaRouter free model catalog & endpoint routing (`config/provider_limits.yml`,
  `LLM_SETUP.md`, `ARCHITECTURE.md`, `workers/llm-dispatch-v2/src/classify.js`,
  `citypods/compute/llm_failure_class.py`).**
  - Added OrcaRouter (`api.orcarouter.ai`) as the 13th LLM provider in
    `config/provider_limits.yml`, exposing OpenAI-compatible endpoints with `ORCAROUTER_API_KEY`.
  - Added 3 free routes with exact upstream `-free` model names: `deepseek-v4-flash-free`
    (1M context, 10 RPM / 800 RPD), `tencent/hy3-free` (295B MoE, 256k context, 10 RPM / 800 RPD),
    and `z-ai/glm-5.3-flash-free` (320B MoE, 1M context, 10 RPM / 800 RPD), expanding physical
    routes to 76 across 40 deduplicated logical models.
  - Configured `retry_after_trustworthy: true` across OrcaRouter routes to respect exact rate
    window refill delays without exponential backoff, per provider documentation.
  - Added OrcaRouter 429 failure signature classification in `classify.js` and
    `llm_failure_class.py`: an HTTP 429 without `Retry-After` maps to `request_defect`
    (`orcarouter-prompt-cap`) to halt futile in-batch retries when the free tier prompt cap is
    exceeded; 429 with `Retry-After` maps to `own_rpd` (> 120s) or `own_rpm` (<= 120s). Handled
    `request_defect` in `coordinator.authorizeRetry` to refuse immediate in-flight retries.
  - Registered `custom-orcarouter` in Cloudflare AI Gateway routing
    (`CUSTOM_PROVIDER_GATEWAY_PATHS` in `tests/test_compute_llm.py`) with root-relative
    `/chat/completions` path mapping.
  - Wired `ORCAROUTER_API_KEY` into `.github/workflows/contracts.yml` for weekly custom-provider
    gateway live contract checks and `.github/workflows/llm-rate-probe.yml`.

### Changed

- **The Granicus Endpoint Contracts media probe now streams a three-second Worker-authenticated
  sample rather than locally remuxing an 8 MB prefix.** Arlington's archive origin ignores ranges,
  so its 8 MB truncated MP4 lacked the metadata required for a local remux even though the Worker
  and production-style stream were healthy. The new path stops FFmpeg at three seconds (about 83
  KB in the isolated Arlington diagnostic), preserving the bounded check while exercising the real
  Worker route. No production route, pipeline version, or stored artifact changes.

- **OpenCode's Gateway endpoint contract now checks its live model catalog instead of queuing a
  free inference request.** Both MiMo and the smaller Nemotron Lightning route can spend two full
  60-second attempts waiting at OpenCode even while `/models` returns the selected model immediately
  through the same Custom Provider and shim. The check still detects a URL-join/shim regression and
  now also fails if the catalog's named OpenCode route disappears; it no longer mistakes volatile
  free-model capacity for an endpoint-contract failure. No production dispatch behavior, pipeline
  version, or stored artifact changes.

- **Endpoint Contracts now runs its Granicus media-fetch check with the production-pinned
  FFmpeg 7.1.5 binary** rather than Ubuntu's independently-versioned package. The proxy had
  delivered an exact, byte-verified Arlington source, but the distro build failed its local
  three-second remux and falsely reported an upstream CDN throttle. This restores a meaningful
  upstream/proxy contract check; it changes no production route, pipeline version, or stored
  artifact.

- **LLM tag tournament incrementally decodes its archival source records.** It retains only a
  bounded recent-candidate window while scanning each source, so one large JSON archive cannot
  monopolize Python or force the tournament to materialize every historical record before it can
  choose current samples. Progress now includes the scanned and retained record counts. No
  pipeline version or stored artifact format changes.

- **LLM tag tournament now reports liveness during candidate preparation.** The runner emits its
  current phase immediately and once per minute while it loads source records or transcript/agenda
  evidence, then records its selected sample count. This keeps long restartable reads observable
  in hosted-runner logs and identifies the exact phase if the runner is interrupted. No pipeline
  version or stored artifact format changes.

- **AI Gateway custom-provider probes now retry a one-off timeout or 5xx once,** while preserving
  immediate failures for 404s and other semantic 4xx responses. z.ai's specific Alibaba WAF 405
  page is recorded as an upstream-availability warning rather than misclassified as a Custom
  Provider URL-join failure: direct and shim-local probes both reach its API, whereas the GitHub
  runner's gateway egress is intermittently blocked at the upstream edge. This changes no
  production route, pipeline version, or stored artifact.

- **LLM tag tournament restores only its working state before sampling.** It now fetches the
  tournament record and configured sources' episode records rather than the entire
  multi-thousand-file durable snapshot, and prints restore progress before any network work.
  Scoped restores also skip a full state listing when a legacy deployment has no remote manifest.
  This is an operational reliability fix only; no pipeline version or stored artifact format
  changes.

- **OpenCode's catalog now includes NVIDIA Nemotron 3.5 Lightning as a free, text-only route,**
  and the live custom-provider contract probe uses it instead of Mimo V2.5, which repeatedly
  reached the probe's 60-second read timeout. Lightning's 30B-total/3B-active MoE is a candidate
  for future bounded text-only evaluations; it does not change any production lane, pipeline
  version, or stored artifact.

- **NVIDIA's live AI Gateway contract probe now uses Nemotron 3 Super rather than Kimi K3.** The
  generic custom-provider sweep previously selected its first free NVIDIA route, Kimi K3, which
  twice exceeded the test's 60-second read timeout even as the existing Nemotron Super URL canary
  passed. Pinning the sweep to the responsive free route keeps its routing coverage while avoiding
  a slow model's availability from turning the endpoint contract flaky. This changes neither
  production dispatch selection nor pipeline versions or stored artifacts.

- **Removed the retired OpenCode DeepSeek V4 Flash free definitions.** OpenCode's current catalog
  no longer advertises `deepseek-v4-flash-free`; the live contract probe now uses the listed
  `mimo-v2.5-free` route, and the stale DeepSeek aliases are removed from the provider registry and
  generated catalogs. The shared `deepseek/deepseek-v4-flash` pool remains available through
  SiliconFlow, DeepSeek Direct, and NVIDIA's free build route. No pipeline-version bump or stored
  artifact backfill is required.

- **City discovery now pins classification to Gemini 3.7 Flash** with Gemini 3.6 Flash, 3.8 Flash,
  and 3.5 Flash as vetted structured-output fallbacks. This prevents the scheduler from selecting
  unrelated free routes whose provider credentials are not present in the discovery workflow; no
  stored records or pipeline versions are invalidated.

- **Auxiliary city discovery now bounds its rolling Issue body** and uploads the complete digest as a
  workflow artifact when it exceeds GitHub's 64KB body limit. The visible Issue retains the
  eligibility state marker and links to the run artifact; no candidate evidence is discarded.

- **LLM tag tournament workflow timeout aligned with its configured sample budget**
  (`.github/workflows/llm-tournament.yml`). The lane had been expanded from two samples to its
  configured ~46-sample budget while retaining a 22-minute step timeout, so GitHub cancelled the
  sampling step before it could publish the champion ticket. The job now has a 180-minute
  backstop and the sampling step has a 165-minute limit, matching the other asynchronous LLM
  lanes while preserving time for state persistence and ticket publication.

- **Recovered AI Gateway custom-provider routing after Cloudflare changed its URL join.** The
  latest Endpoint contracts run on 2026-09-15 showed that the gateway now honors registered Base
  URL paths, so the old compensating `/v1` caller paths double-prefixed Airforce, SiliconFlow,
  SambaNova, and NVIDIA. Their paths are now root-relative. The provider shim accepts both the
  current literal `/x` path used by existing z.ai/OpenCode registrations and the former `/v1`
  rewrite, so the fix does not require a synchronized dashboard edit. The live contract canary now
  asserts the current join instead of asserting the old behavior. The deprecated v1 Worker suite is
  retained because the documented retirement gate is not complete, with its custom-provider URL
  assertion updated to the same generated path. No pipeline-version changes or stored-artifact
  backfill are required.

- **Chapter agenda and locator workflows now pass the GitHub Actions token to their bounded
  enrich steps** and grant the minimal `actions: read` permission. This re-enables graceful yield
  when a newer run is queued; without it, the jobs only stopped at their wall-clock budget and
  emitted `GITHUB_TOKEN unset — graceful yield disabled`.

- **City discovery auxiliary eligibility now restores only configured source records**
  (`scripts/city_discovery.py`, `citypods/state.py`). The weekly scan previously downloaded the
  entire durable state snapshot, including thousands of unrelated sidecars, before measuring recent
  agenda coverage. It now scopes the pull to each configured source's `episodes.json`, preserving the
  same eligibility calculation while keeping the scheduled job within its runner budget. This is a
  read-path optimization only; no stored records or pipeline versions are invalidated.

- **Auxiliary city discovery now deduplicates shared source records** (`scripts/city_discovery.py`,
  `citypods/discovery/eligibility.py`). Multiple feed views can reference one canonical source;
  discovery now parses each source once and counts its episodes once per city entity. This prevents
  repeated large `episodes.json` expansions from exhausting the hosted runner. It is a read-path
  optimization only; no records or pipeline versions are invalidated.

- **`chapter-agenda` lane repinned from `mistral/mistral-medium-latest` to
  `nvidia/nemotron-3-ultra-550b-a55b:free`, with `gemini/gemini-3.1-flash-lite` +
  `gemini/gemini-3.5-flash-lite` as backup models (`config/site_config.yml`,
  `backup_after_attempts: 12`).** Mistral Medium is blocked by an account-tier issue
  (primary/secondary/tertiary keys all report an identical zero rate limit for every flagship
  model). A 30-episode benchmark scored with the project's own `_pair_features`/`_chapter_status`
  matcher (`scripts/research/agenda_chapters/audit_locator_crosswalk.py`) found Nemotron Ultra at
  `max_tokens=32768` the best replacement (29/30 valid JSON, 77.9% recall, 87.4% precision — best
  of any model tested — after fixing the same reasoning-token-budget-exhaustion bug already found
  in DeepSeek); Gemini 3.1/3.5 Flash Lite were the next-most-reliable candidates. Bumped
  `CHAPTER_AGENDA_PIPELINE_VERSION` `"1"` → `"2"` (`citypods/stages.py`) so the back catalog
  reprocesses under the new model — **backfill is gradual and automatic**: every episode whose
  stored artifact no longer matches the current production model/pipeline version is picked up by
  the ordinary chapter-agenda cron (every 2 hours), bounded by `max_dispatches_per_run: 1000`/day,
  draining over however many days the backlog takes.
  - Fixed a real, independent bug found while wiring the version-bump check:
    `AgendaChapterCandidatesStage.process()` had its own status-only early exit
    (`raw_agenda.get("status") in {"completed", "accepted", "not_applicable"}`) with no comparison
    to the current model or pipeline version, so on any run where nothing else in the batch also
    deferred, an already-completed episode would be "reused" and then re-stamped complete under
    the fresh fingerprint by `_mark_stage_complete` -- permanently laundering stale output as
    current. Fixed by adding `pipeline_version` to `AgendaCandidatesArtifact`
    (`citypods/chapter_artifacts.py`, empty default so pre-existing artifacts compare unequal to
    any real version) and gating the reuse check on both `model` and `pipeline_version` matching
    production. The currency check accepts both `AGENDA_PRODUCTION_MODELS` and
    `AGENDA_BACKUP_MODELS`, not just the primary — otherwise a completed backup-model artifact
    would look permanently stale and be needlessly re-dispatched (caught in review).
  - A `"pending"` episode whose in-flight job named a model no longer in production rotation (e.g.
    a stuck Mistral job) would defer to that dead/blocked job forever, since its recorded recipe
    hash could never match a fresh dispatch under the new model. Fixed: such jobs are now
    cancelled (reusing the existing `_cancel_chapter_fallbacks` primitive) and the episode falls
    through to a fresh dispatch in the same pass, checked against the union of primary + backup
    models so a job that already legitimately escalated to a backup is left alone.
- **`recover_agenda_item_extractor_response` (the GH#1078 recovery-shadow layer) is now wired into
  production** (`citypods/chapter_jobs.py::finalize_agenda_job`) instead of only the strict
  `validate_agenda_item_extractor_response`, which raised on the first rejected item and aborted
  the whole episode's extraction. A borderline item whose `display_ref` doesn't literally validate
  but whose evidence a source-only search confirms is now rescued and included, tagged with a new
  `AgendaCandidate.source` provenance field (`"strict"` | `"recovery"`,
  `citypods/chapter_artifacts.py`, backward-compatible default); `finalize_agenda_job` still raises
  on genuinely `unrecovered` items.
- **`config/provider_limits.yml` audit**: the `nvidia` provider block's `rpm` (and its comment's
  arithmetic) was stale -- 8 of its 9 routes are actually `rpm: 4` and one is `rpm: 0.5` (real sum
  32.5), while the field itself was `rpm: 6`, making the provider-wide cap the accidental binding
  constraint instead of per-route pacing (the block's own stated design). Raised to `rpm: 35` and
  corrected the comment. Added matching `secondary`/`tertiary` routes for the
  `mistral/mistral-medium-2505`/`2508` legacy aliases, whose account coverage previously lagged
  `mistral/mistral-medium-latest`'s.

### Removed

- **All paid LLM routes from the production catalog** (`config/provider_limits.yml` and the three
  generated catalogs). The catalog is now free-only; this removes the OpenRouter, SiliconFlow,
  DeepSeek Direct, and paid Z.ai fallback legs while retaining their provider definitions for
  future re-probing. No pipeline version or stored artifact format changes.

- **Discontinued Airforce `mistral-medium-3.5` route (`config/provider_limits.yml`,
  `workers/llm-dispatch-proxy/src/dispatch_limits.json`,
  `workers/llm-dispatch-v2/src/dispatch_limits.json`, `citypods/compute/llm_routes.json`).**
  Upstream `api.airforce` decommissioned `mistral-medium-3.5` across all channels (returning HTTP
  503 `model_unavailable`), removing it from their catalog. Mistral Medium tasks
  (such as `chapter-agenda`) now route strictly to native Mistral accounts
  (`mistral/mistral-medium-latest`) across primary, secondary, and tertiary credentials.

- **`ProviderTranscriptDiarizeStage` retired (`citypods/stages.py`, `citypods/records.py`,
  `citypods/report.py`, `citypods/assets/status.html`, `citypods/ops/workqueue.py`; review/31
  §A.5).** A citywide survey — every city/source group with a provider-aligned transcript on
  record: Addison, 18 separate Austin boards, Dallas, Denton, Travis County — found **zero**
  episodes anywhere with `speakers.source == "provider"`. The stage's `_SPEAKER_PREFIX_RE`
  required a `NAME: text` colon-delimited caption label; no caption vendor in this project's
  provider mix ever emits that shape. Real captions are either fully unmarked (Austin, Dallas,
  Addison) or use a bare `>>` speaker-change chevron carrying no identity (Denton, Travis
  County) — confirmed by reading the raw provider-aligned VTT text directly. `no-speaker-labels`
  (13-for-13 in Denton, the only city ever evaluated) was the correct output every time, not a
  bug. The stage, its pipeline-version constant, and its spec-hash/object-key/regex/extraction
  helpers are removed outright; `default_stages()`/`enrich_stages()` no longer run it; the
  `"diarize"` lane's owned blocks/stage-status now cover only `native_diarize`; the
  `/admin/status` provider-transcript panel drops its now-defunct diarize sub-section (align
  status, an unrelated sibling feature, is unaffected); the `"provider-transcript-diarize"` work
  class stays recognized for reaping pre-retirement manifest entries but is no longer emitted.
  `NativeDiarizeStage._collect_candidates`'s permanent `speakers_source == "provider"` skip is
  replaced with a migration: any episode still carrying that stale, unvalidated artifact has its
  speaker fields cleared and falls through into a real native diarization pass, instead of being
  treated as done forever. That clearing runs **before** the `pilot_selected` gate, not after —
  as first written it sat after that gate and so never ran for any body outside the R7 pilot
  (today, everything except Denton City Council: `1453` of `2164` Denton episodes), which would
  have left a stale artifact exposed indefinitely for every one of them, since native diarization
  never touches a non-pilot body either. How many live episodes actually need this migration is
  unresolved, not zero: a direct census found none today, but two real production runs each
  logged `~2000 reused` for the retired stage shortly before this shipped, a figure its own code
  cannot produce against that same live data no matter how it is replayed — see review/31 §A.5.


### Changed

- **Free LLM route optimization & failure classification hardening (`config/provider_limits.yml`,
  `workers/llm-dispatch-v2`, `citypods/compute/llm_failure_class.py`).**
  - **OpenCode route retirement:** Fully retired the remaining OpenCode free routes
    (`mimo-v2.5-free`, `nemotron-3-ultra-free`, `nemotron-3.5-lightning-free`) and removed the
    `opencode` provider block after verifying OpenCode permanently gates its free tier behind
    proprietary IDE sessions (`HTTP 400 MissingSessionID: OpenCode's free tier can only be used in
    OpenCode`). Hardened failure classifiers in `classify.js` and
    `citypods/compute/llm_failure_class.py` to treat any such upstream errors as capacity rather
    than request defects.
  - **Mistral zero-allowance exponential backoff:** Threaded response headers through
    `callAiGateway` in v2 dispatch and reordered `zero-provisioned-limit` before
    `openai-shaped-rate-limit`. When Mistral returns HTTP 429 with
    `x-ratelimit-limit-req-minute: 0`, the failure is classified as `payment_required`,
    escalating up the day -> week -> month cooldown ladder to naturally resume probing when
    monthly allowances rollover without setting `rpd: 0`.
  - **Gemma hard token ceiling admission:** Enforced `hard_input_ceiling` directly inside
    `routeFitsContext` (`workers/llm-dispatch-v2/src/routes.js`) and lowered Google Gemma 26B/31B
    ceilings to 10,000 tokens (`config/provider_limits.yml`), preventing jobs from exceeding
    Google's provider input token limit.
  - **OrcaRouter structured output:** Added `structured_output_profile: json_object` to
    `orcarouter_deepseek_v4_flash_free` in `config/provider_limits.yml`.
  - **Z.ai AI Gateway path alignment:** Configured `custom-zai` AI Gateway chat path to
    `/v4/chat/completions` matching Cloudflare AI Gateway's Base URL configuration.

### Added

- **LLM dispatcher active-bundle concurrency increased from 2 to 3** (`workers/llm-dispatch-v2`;
  review/44). This is a bounded throughput experiment for slow bundles: daily bundle, job, and
  ingress-write caps are unchanged, so projected DO row-write usage does not increase unless the
  additional slot actually drains more work. The nominal cost of one extra full bundle is about
  32 writes at the four-job design baseline, or 39 with the current five-job bundle setting.
  Roll back to 2 if provider failures, lease expiry, or measured DO row writes rise materially.

- **SambaNova route health cleanup.** Removed the stale SambaNova Qwen2.5-72B route, paused the
  SambaNova Llama 3.3 70B route after 820 retained AI Gateway attempts produced zero successes,
  and added the live-probed SambaNova Gemma 4 31B route to the existing Gemma model pool. The
  working OpenRouter Llama route remains available; no stored artifacts are invalidated and no
  provider backfill is triggered by this routing-only change.

- **Direct-transport failure classification parity & sibling-route capacity retry (PR-6 /
  Initiative 20; review/45 §20.9).**
  - Added failure classification parity to the direct LLM transport in `citypods/compute/llm.py`
    using `citypods/compute/llm_failure_class.py`.
  - When an HTTP 429 occurs on the direct path, it is classified across the 9-class taxonomy. On
    `upstream_capacity` (e.g., OpenRouter shared upstream pool saturation, Airforce guaranteed
    response failures, OpenCode server errors, or transient capacity messages), the exhausted
    route enters a 15-second cooldown without deferring the job, and the scheduler retries an
    available sibling route (or eligible fallback model) up to 10 times.
  - On `own_rpd`, the direct path blocks the route until the provider's next zoned midnight
    (`_next_local_midnight`) before deferring.
  - On `own_rpm`/`own_tpm`/`unknown_429`, the direct path blocks the route for 60 seconds (or
    advertised `Retry-After`) and defers.
  - Handled non-dict JSON error payloads gracefully in `citypods/compute/llm_failure_class.py`.
  - Concluded Initiative 20 (PR-1 through PR-6): bringing end-to-end empirical characterization,
    9-class failure taxonomy, sibling route failover, and dual-transport parity to LLM dispatch
    and direct invocation.

- **LLM rate-limit characterization & config feedback (PR-5 / Initiative 20; review/45 §20.8).**
  - Extended route schema in `config/provider_limits.yml` and `LLMRoute` dataclass
    (`citypods/compute/llm_policy.py`) with empirical rate characterization fields: `observed_on`,
    `observed_rpm`, `observed_burst`, `observed_input_ceiling`, `observed_recovery_seconds`,
    `retry_after_trustworthy`, and `upstream_429_default`.
  - Added compiler support in `scripts/compile_llm_limits.py` to validate and thread
    characterization fields into all three compiled catalogs: `dispatch_limits.json` (v1 and v2)
    and `citypods/compute/llm_routes.json`. If `hard_input_ceiling` is unset,
    `observed_input_ceiling` automatically feeds `hard_input_ceiling`.
  - In `workers/llm-dispatch-v2/src/coordinator.js` (`authorizeRetry`), when a route declares
    `retry_after_trustworthy: false`, the Worker overrides the advertised retry delay with
    `max(retryAfter, observed_recovery_seconds)`, preventing premature retry loops on providers
    with inaccurate or missing `Retry-After` headers.
  - In `workers/llm-dispatch-v2/src/pacing.js` and `citypods/compute/llm_scheduler.py`, route
    context checking honors `observed_input_ceiling` alongside `hard_input_ceiling`.
  - Recorded live probe measurements (`observed_on: 2026-09-09`) across Gemini, Groq, Mistral,
    SambaNova, Airforce, and OpenCode routes.

- **review/45 reconciled against `main` and extended with Initiative 20 — endpoint rate-limit
  characterization & failure-class-aware LLM backoff (planning only; no code changes).** 123
  commits landed between review/45's L3 detailing pass (`b91a3bc`, 2026-09-04) and this
  reconciliation. Four of them moved code the document cites directly, and every stale figure is
  corrected in place with an itemized audit in the new **§1.1 Reconciliation Log**: Initiative 4 is
  now **half shipped** (PR #1465 parallelized `push_records_merged`; the dirty-skip did not land,
  and both `DIAGNOSTIC` blocks now run inside worker threads); `stages.py` has **17** stage classes,
  not 19, after `ProviderTranscriptDiarizeStage`'s retirement, and the `EnrichmentStage` Protocol
  moved to `stages.py:694-703`; the `ctx.stop` idiom count dropped 31 → 21; monolith LOC grew
  ~18,800 → **~20,506** in four days; `enqueue_batch`'s per-job `put_cas` became a batched,
  thread-pooled staging step, which gives Initiative 19's admission pre-check a single clean
  insertion point instead of a per-job branch. §2 (state partitioning), §3 (v1 retirement, still
  exactly 15 workflows), and Initiative 6's timeout table were re-verified and stand unchanged.

  **Initiative 20** is the new pivotal throughput item, promoted to the head of §5's dependency
  order. The dispatch Worker currently collapses every provider HTTP 429 into one "we went too
  fast" response — `throttle_streak` + `buffer_seconds` + `MAX_429_RETRIES=1`, after which the job
  is **failed outright**, making 429 the only transient-looking status that destroys work (402,
  5xx, and upstream-400 all requeue). Across a 65-route catalog that is mostly free tiers and
  free-router aggregators, a large share of 429s are the provider's own pooled upstream saturating,
  unrelated to our request rate — so a healthy route is penalized and the job is thrown away.
  Daily-quota and token-quota 429s are conflated into the same 60-second buffer, leaving
  `dailyQuotaReadyAt`/`nextZonedMidnightMs` unreachable because nothing in the 429 path writes
  `rpd_count`. Nothing persists a failure *reason* anywhere, so there is no evidence base to tune
  against. The initiative specifies, as six independently mergeable PRs with two mandatory live
  measurement steps between them (§20.11): a nine-value failure taxonomy and an ordered signature
  table duplicated across `workers/llm-dispatch-v2/src/classify.js` and
  `citypods/compute/llm_failure_class.py` with a drift-guard test; a probe harness
  (`citypods/llm_rate_probe.py` + `llm-rate-probe.yml`, dry-run by default per house `--apply`
  convention, free-routes-only, hard request/wall-clock caps, never edits config) that measures
  enforced RPM, burst capacity, real input ceilings, and actual recovery timing against advertised
  `Retry-After`; per-class route penalties replacing the single unconditional `UPDATE routes`; a
  terminal 429 that **requeues under the existing transient budget instead of failing**; and a
  bounded `(utc_day, route_id, failure_class)` counter surfaced through the existing `/v2/stats`
  and guarded by `test/rows-read.test.js`. It generalizes PR #1476's hand-run live Gemini test —
  which found the enforced per-request ceiling (~125,000) sat far below the configured `tpm`
  (250,000), and that NVIDIA did not behave the same way — from one field on 14 routes into a
  repeatable loop across all 65. No production behavior changed in this entry; review/11's
  §"Rate-limited LLM dispatch Worker" row is updated to point at it.

- **Unexpected-body remediation now handles historical selector families safely.**
  Recurring Granicus/Swagit labels with the same dated body prefix are locally collapsed to a
  wildcard such as `Agenda Committee on *`; the classifier cannot invent that selector, and
  isolated dated labels remain exact UUID inclusions or manual review. `/remedy` also limits each
  pass to a bounded number of classification batches and reports the deferred remainder so a
  large historical issue can be resumed after each accepted PR. The #1590 feed cleanup adds the
  validated recurring feeds, simplifies duplicated Fort Worth labels, and routes the confirmed
  Addison, Fort Worth, Pflugerville, and Waco historical exceptions without changing provider
  transport or episode identities. The local validation boundary now defers new feeds with fewer
  than three observed meetings, recurring families proposed as individual UUIDs, generic aggregate
  labels, and target feeds with no meaningful taxonomy overlap; unfiltered feeds remain a safe
  explicit escape hatch. New feed selectors are additive config only; no stored artifacts are
  invalidated or backfilled automatically. Remedy-created feeds with historical-only evidence are
  marked `dormant` after one year, `retired` after two years, and `dormant` for an irregular series
  with a long recent gap, so old one-off discoveries do not appear active by default.

- **`NativeDiarizeStage` registers with `PROGRESS` and logs per-attempt start/done/error lines
  (`citypods/stages.py`).** Investigating a live run (denton-tx, 2026-09-05) that appeared to sit
  at `no tracked work active` for hours turned out to be a genuinely busy pyannote pipeline call
  with no progress instrumentation at all — the diarize lane was the one long-running caller that
  `citypods/progress.py`'s `PROGRESS` registry didn't cover, so a healthy multi-hour attempt was
  indistinguishable from a hung one until the runner was killed. The single blocking
  `backend.run_inference(...)` call for each candidate now runs inside `PROGRESS.track(source=
  <city entity>, uid=<episode>, phase="diarize")`, so the heartbeat's `active work:` line shows it
  busy with an elapsed time instead of reporting nothing. Each attempt also prints an
  `[enrich] diarize start uid=... body=... recording_s=... estimate_s=...` line before starting
  and a matching `diarize done`/`diarize error` line with `elapsed_s`/`ratio` afterward, naming the
  episode's own `body` so a shared-source run (per-body feeds sharing one `source_key`, e.g.
  `denton-tx-city-council` and `denton-tx-board-of-ethics`) is never ambiguous about which meeting
  type is actually running. If the run is killed before the first candidate finishes, the last
  heartbeat's `active work:` line names the stuck uid and its elapsed time directly, instead of
  requiring a `thread activity:` stack-sample read to infer that the run was busy at all.

- **OOM proof instrumentation and a fixed memory-spike margin for diarize workers
  (`.github/workflows/r7-diarization.yml`, `citypods/diarize.py`, `citypods/stages.py`,
  `citypods/resources.py`).** The recurring diarize SIGTERM (runs #59, #61-63) has always been
  "OOM most likely, not proven" — this closes the proof gap and adds a defense-in-depth
  mitigation, both asked for directly, rather than continuing to reason from indirect evidence.
  `r7-diarization.yml` now captures `dmesg`/`free -h`/`/proc/meminfo` in an `if: always()` step
  right after the diarize step, so a genuine kernel OOM-kill leaves its own unambiguous log line
  even through an external cancellation (GH Actions runs `always()` steps during its own
  cancellation sequence, before the runner is torn down) — the one signal this project's own
  app-level logging structurally cannot produce, since a hard kernel kill reaps the process
  before any of that code runs. `run_diarize_job` now logs each candidate's own `peak_rss_mb`
  (Linux's `VmHWM` high-water-mark counter, via the new `citypods.resources.
  process_peak_rss_bytes`, deliberately *peak* rather than the existing `process_rss_bytes()`'s
  *current* reading, which a since-freed spike would never show), and `_diarize_executor` now
  sets `max_tasks_per_child=1` so that reading means "this candidate's own peak," not "the
  highest peak any candidate this reused worker process has ever seen" (`VmHWM`/`ru_maxrss` are
  both monotonic for a process's whole lifetime). A genuine `MemoryError` or
  `OSError(errno=ENOMEM)` is now caught and re-raised with that same peak-RSS reading attached,
  rather than reported as an unremarkable generic diarize error. Separately, asked directly
  whether reserving more memory could simply avert this: the recurring onnxruntime `Where node`
  broadcast error's own logged dimensions (`12288 by 50599`) imply an attempted allocation up to
  `12288 * 50599 * 4` bytes (float32) ≈ 2.49GiB for that one intermediate tensor alone, on top of
  whatever steady-state RSS a job already holds — and run #63's own heartbeat showed only
  `~3.0GiB` genuinely free at the exact moment its error fired, close enough to that figure to be
  a plausible tipping point. `DIARIZE_RSS_SPIKE_MARGIN_BYTES = 3GiB` is now subtracted once from
  the diarize memory ceiling (`diarize_memory_ceiling_bytes()`) — once from the ceiling, not once
  per concurrent worker, since the trigger is data-dependent and rare rather than a certainty
  every worker hits simultaneously. Stated as plainly as the gap that motivated this: none of it
  proves OOM was run #63's actual cause after the fact — only that the next occurrence will
  produce evidence tight enough to actually settle the question. See review/31 §A.4's
  2026-09-07 addendum (the entry immediately after the RSS re-validation one) for the full
  reasoning.

- **`_attach_embeddings` had zero onnxruntime error detection, and it was actively corrupting
  episodes marked successful in production (`citypods/diarize.py`, `citypods/stages.py`).**
  Caught live via #1592's new peak-RSS logging: a running production `enrich --lane diarize`
  job's own log showed the recurring `Where node` broadcast error firing five separate times,
  every time immediately followed by that same candidate's `peak_rss_mb` print, then a normal
  `diarize done` — never `diarize error`. That's proof, not inference: `process()`'s own
  onnxruntime check (already live on `main`) would have raised and marked the episode
  `speakers_error` had the error occurred there — since all five instead reported success, the
  error was firing somewhere that check doesn't cover. `_attach_embeddings`'s per-turn embedding
  loop had only a bare `try/except Exception: return` around itself, which catches genuine
  Python exceptions but not onnxruntime's own C++-logged, non-raising kernel failures — the
  identical failure mode already fixed for `process()`, just at a second, uncovered call site.
  Segmentation/clustering for those five (and any other silently-affected) episodes are
  unaffected (proven by the same logic: a `process()`-level failure would have raised) — only
  the corrupted turn's embedding, feeding the separate R7 identity layer, is at risk.
  `_attach_embeddings` now runs its per-turn loop inside the same fd-redirect capture
  `process()` uses and raises on any captured error-level line, no longer best-effort for that
  case specifically (a corrupted embedding merging into the wrong cluster is worse than none);
  also restructured to try each turn independently, so one Python-level turn failure no longer
  sacrifices every other turn's embedding. `DIARIZE_PIPELINE_VERSION` bumped "2"→"3": the
  failure is silent by definition, so a version bump (not a targeted reprocess of the five uids
  caught live here) is the only way to guarantee every historically-affected episode, not just
  these five, gets a chance to either succeed cleanly or now correctly fail loud. Separately,
  the peak-RSS numbers at each of the five incidents mattered: three of five ran meaningfully
  hotter than the conservative RSS formula predicts (+24%, +31%, worst +45% on a 15.09h
  recording — a ~4.5GiB gap, already bigger than the 3GiB spike margin #1592 shipped), scaling
  with recording length/turn count rather than looking like one fixed-size spike — consistent
  with onnxruntime's memory arena growing (and never shrinking) further on each degenerate
  kernel execution within one process. `DIARIZE_RSS_SPIKE_MARGIN_BYTES` raised 3GiB→5GiB past
  the worst *observed* gap, not just the worst *modeled* one. See review/31 §A.4's 2026-09-07
  addendum (the entry after the OOM-proof one) for the full incident evidence and reasoning.

- **Root-caused the recurring "Where node" embedding-extraction error and fixed it at the
  source, not just detected it (`citypods/diarize.py`).** Built a real corpus — 13 individually
  isolated failing turns from 5 real production recordings, saved durably outside `/tmp` — and
  found the exact cause: every one of the 13 satisfies `broadcast_dimension = duration_seconds
  × 100`, which pins the fixed side of the mismatch (`12288`) to exactly `122.88 seconds`.
  NeMo TitaNet-Small's exported ONNX graph has a hard internal buffer sized for at most 12288
  frames, never generalized to longer inputs — confirmed experimentally (not just by
  regression): the real turn closest to the boundary succeeds truncated to 122.88s and fails at
  123.00s, every time, a hard cliff. Checked whether truncating a long turn risks attaching the
  wrong voice-print (a >120s turn could plausibly be a segmentation failure merging two
  different speakers, not one continuous monologue): split all 13 into 15s sub-windows and
  compared pairwise cosine similarity end to end — every window stayed consistently similar
  (0.75-0.95, no case showing the sharp drop a real speaker change would produce) — genuine
  monologues, safe to truncate. `_attach_embeddings` now truncates any turn past
  `DIARIZE_MAX_EMBEDDING_TURN_SECONDS` (120s) *before* extraction rather than only detecting the
  failure after the fact; re-ran the real corpus against the fix and all 13 previously-failing
  turns now succeed. Turn boundaries and every other turn are untouched — only the audio window
  sent for *that turn's own* embedding is capped; `embedding_truncated: true` records which
  turns were affected. The detect-and-raise safety net (above) stays underneath for any other,
  not-yet-characterized trigger of this error. See review/31 §A.4's 2026-09-07 addendum (the
  entry after the peak-RSS one) for the full corpus methodology and evidence.

- **Memory margin cut back down, and a memory-dominant diarize candidate given adaptive threads
  (`citypods/diarize.py`, `citypods/stages.py`, `citypods/resources.py`).** A live production
  run surfaced a real, self-inflicted throughput cost from the previous entry's 5GiB spike
  margin: a 15.09h candidate's own reservation got clamped to the whole (now-smaller) ceiling,
  and three other candidates sat blocked for its entire runtime. Checked directly, not assumed:
  the margin wasn't the primary cause — that exact batch (four very long recordings whose
  combined needs exceed even the raw, margin-free budget) would have serialized to one
  candidate at a time regardless of margin size, including zero. The margin only decided whether
  the giant candidate's own reservation got needlessly clamped. `DIARIZE_RSS_SPIKE_MARGIN_BYTES`
  cut 5GiB→1GiB: the mechanism it was sized against (RSS overshoot from the embedding-extraction
  bug firing repeatedly within one process) is now mostly prevented at the source by the
  truncation fix above, so the margin's remaining job is ordinary platform/model variance, which
  the RSS formula's own proven conservatism already covers most of. Separately, asked directly
  to add: `_DiarizeAdmission.claim()` now grants a candidate whose own need exceeds 65% of the
  memory ceiling 2 threads instead of the pool's default 1 (the same single-job latency optimum
  already measured), since a candidate that memory-dominant leaves the other configured
  workers' CPU capacity otherwise sitting idle behind it. Deliberately not #1496's per-worker
  adaptive scheme (reverted in #1507 after it raced two workers into both bumping at once and
  oversubscribed the runner): this is decided once, centrally, under `claim()`'s own lock, and a
  new `_committed_threads` counter enforces a hard, real-time ceiling checked at the moment of
  granting — never assumed safe from a static worst case. `MemoryReservation.budget_bytes` is a
  new read-only property the dominance check needed and nothing previously exposed. See
  review/31 §A.4's 2026-09-07 addendum (the entry after the corpus one) for the full run-log
  evidence and reasoning.

### Fixed

- **Relaxed `litellm` floor to stable `>=1.101.0` and refreshed constraint locks (`pyproject.toml`,
  `constraints/prod.txt`, `constraints/dev.txt`, `review/45`).** An ephemeral development release pin
  (`litellm==1.95.0.dev1`) in `constraints/prod.txt` broke CI runs (`chapter-agenda` run 471) after
  upstream LiteLLM pruned `1.95.0.dev1` from PyPI upon releasing `1.103.0.dev1`. Relaxed the
  pre-release lower bound (`>=1.94.0rc3`) in `pyproject.toml` to the current stable release
  `>=1.101.0`, updated `constraints/prod.txt` and `dev.txt` to `litellm==1.101.0` and
  `aiohttp==3.14.3`, and added `pydantic-settings==2.15.0`.

- **Raw, undecoded PDF bytes could be persisted as a real `agenda_text_artifact`
  (`citypods/agenda_text.py`, `tests/test_agenda_text.py`, GH#1092 follow-up).** `_extract_pdf`'s
  fallback for a non-importable `pypdf` (a required dependency, `pypdf>=5.0` — should never fire
  in a correctly provisioned run) decoded the PDF's own raw bytes as UTF-8 and returned that as
  if it were extracted text. Real PDF container syntax and garbled compressed-stream bytes decode
  into plausible, keyword-bearing noise rather than raising, so the corruption cleared
  `assess_agenda_document`'s alpha-char/agenda-content-score thresholds by chance and slipped
  past the placeholder/quality gate GH#1092 built for exactly this class of bad extraction —
  confirmed against a real production episode (Austin Integrated Water Resource Planning
  Community Task Force) whose durable artifact was 53k characters of PDF structural syntax and
  binary noise. Fixed on both sides: the `ImportError` fallback (in both `_extract_pdf` and the
  parallel `extract_pdf_layout_text`) now returns no text instead of raw bytes, so a genuinely
  unreadable native PDF falls through to the existing suspicious-native/OCR path like any other
  bad extraction; `_is_placeholder_text` gained a structural `%PDF-` file-signature guard as a
  second, independent layer; and `_extract_pdf`'s inner exception handling now also catches
  `pypdf.errors.PyPdfError` (previously uncaught, so a genuinely malformed PDF skipped the
  OCR-repair path entirely instead of degrading gracefully like every other bad-PDF case) and, on
  any of these now-caught exceptions, discards whatever partial text/links a multi-page PDF had
  already accumulated before the failure rather than returning that truncated prefix — a
  CodeRabbit catch: a partial prefix that happened to pass the native quality checks on its own
  would otherwise let a truncated agenda through and skip OCR recovery entirely.
  `scripts/audit_raw_pdf_agenda_artifacts.py` surveys durably stored artifacts for the same
  raw-bytes signature so any pre-fix episodes can be found and reset for re-derivation — reading
  directly from the B2 origin and deduplicated by content-addressed key (never the public,
  worker-proxied `audio.citymeetings.fyi` domain, which a naive per-episode survey saturates: a
  full-catalog run resolved 312,821 episode references down to 17,312 unique artifacts). Run
  against production, it found 67 corrupted objects across 70 episodes, all in Austin, TX
  (committed as `scripts/fixtures/raw_pdf_agenda_hits_2026-09-13.json`).
  A storage read failure is tracked separately from a clean "not corrupted" result (the survey's
  `--json` output is `{"hits": [...], "failed_keys": [...]}`, all progress/diagnostics on stderr
  so stdout stays valid JSON, and the process exits 3 — distinct from 0/1 — whenever any key
  couldn't be read, so an incomplete run is never mistaken for a confirmed-clean one).
  `scripts/reset_raw_pdf_agenda_state.py` + the `Reset raw-PDF-bytes agenda state` workflow clear
  those 70 records' derived agenda/chapter state from that manifest, re-verifying each against
  current state first (a record already reprocessed since the survey is left alone) and pushing
  one source at a time (`--sequential`) since the cohort mixes normal-sized and very large,
  80-120MB, `episodes.json` files under what would otherwise be one 16-way-concurrent push. The
  reset acquires its maintenance lease before syncing/re-verifying state (narrowing, though not
  eliminating — `AgendaTextStage`'s own push does not check this lease, the same limitation
  `reset_agenda_chapter_state.py` already has for the same fields — the window for a concurrent
  write to be clobbered) and refuses to plan or apply against an incompletely-synced source.

- **Audio-lane push now actually closes the agenda/chapter maintenance-reset TOCTOU noted just
  above (`citypods/records.py`, `citypods/statesync.py`, `citypods/run.py`; CodeRabbit review on
  #1627).** Both `scripts/reset_agenda_chapter_state.py` and `scripts/reset_raw_pdf_agenda_state.py`
  (which reuses the former's `reset_record`/`reset_agenda_chapter_state` mechanics unchanged)
  acquire a maintenance lease and write explicit `null` tombstones for
  `links["agenda_text_artifact_key"]`/`agenda_backup_artifact_key` (and their non-`_key` URL
  companions) before pushing, so a scoped merge can't resurrect the stale pointer — but the
  regular Audio workflow's own `lane=audio` push never checked or waited on that lease at all, so
  a concurrent audio run that had already decided (from an earlier read) to reuse the existing
  artifact could push its stale, unchanged value straight over either reset tool's fresh
  tombstone, silently undoing the reset for that episode. Rather than making the continuous,
  wall-clock-bounded audio pipeline acquire the chapter leases for its whole run (which
  chapter-agenda/chapter-locator can afford as short, infrequent cron jobs but audio can't,
  without risking an in-flight run being aborted or a reset starving behind it), the fix works at
  the data level: `SourcePipeline.fetch_merge` snapshots each uid's own
  `RESET_GUARDED_AGENDA_LINK_KEYS` (new shared constant, `citypods/records.py`) values as pulled
  at the *start* of the run, before any stage can touch them, and `merge_preserving_foreign` gains
  an `agenda_link_baseline` parameter: a push whose local value for one of these keys still equals
  that snapshot (this run never actually recomputed it) defers to `remote`'s current value when it
  has since diverged — the reset's tombstone landing mid-run — instead of resurrecting the stale
  pointer merely because the audio lane "owns" `links`; a run that genuinely (re)derived the key
  always wins, so un-tombstoning on the very next normal run still works correctly.
  `scripts/reset_agenda_chapter_state.py` now imports the shared constant instead of a private
  duplicate, so both reset tools' target field list and this protection can never drift apart. See
  ARCHITECTURE.md's maintenance-lease section for the full mechanism.
- **Bounded research/review workflows now survive oversized and stale work (`tournament.py`, shared
  review resolver).** The tag tournament previously loaded chapter artifacts for the entire
  append-only catalog before taking its newest bounded sample, so the 46-sample weekly run hit its
  22-minute step timeout. It now sorts episode metadata first and materializes only enough newest
  candidates. The shared weekly resolver isolates unreadable, stale, or already-closed children so
  one H16 durable-state mismatch cannot abort the sweep or prevent batch finalization; ambiguous
  LLM tag decisions are treated as non-storing outcomes as well.
- **Diarize RSS memory model re-validated at 5min-8h (`citypods/diarize.py`, `tests/test_diarize.py`).**
  Run #59's `BrokenProcessPool` crash on a 15h outlier raised the question of whether the shipped
  350MB + 650MB/hr formula (only ever measured up to 60min) dangerously underestimates real usage
  at long durations. Measured locally under the corrected `window_shift_ratio=0.3`: real peak RSS
  fit 368MB + 461MB/hr (R²=0.9954, genuinely linear, no acceleration through 8h), and the shipped
  formula overestimates real usage at every point past 5min — it stays conservative, not unsafe.
  Left unchanged rather than tightened toward the new fit: the re-validation ran on local Apple
  Silicon, not the GH Actions Linux runners production uses, and review/31 §A.1a already
  documents a case where Apple Silicon numbers gave the wrong answer against real runner hardware.
  Added a regression test pinning the current constants and spot-checking the formula stays at or
  above every measured point, so a future change to either is deliberate. See review/31 §A.4's
  2026-09-07 addendum for the full comparison table and reasoning.

- **`citypods/diarize.py` raised sherpa-onnx's `window_shift_ratio` default from 0.1 to 0.3.** A
  live production run (denton-tx run #59) logged a real onnxruntime error inside the pyannote
  segmentation encoder (`Non-zero status code returned while running Where node ... Attempting to
  broadcast an axis by a dimension other than 1`). Reproduced deterministically against the exact
  pinned `sherpa-onnx==1.13.7`: any continuous span of audio with no VAD-detected pause whose
  window count crosses a fixed internal buffer (~123s at the default shift) triggers it; no
  upstream fix exists as of the current release (1.13.7) and no matching tracker issue was found.
  `window_shift_ratio` is a real, publicly exposed parameter (since 1.13.5); raising it avoided
  the error outright on synthetic continuous speech and is 2.9-3.0x faster (fewer windows to
  run). Accuracy validated against three real, CC BY 4.0-licensed VoxConverse dev clips via
  `citypods/speaker_benchmark.py`'s `compare()`: `turn_cluster_accuracy` at 0.3 was within noise
  of 0.1 on every clip. `DIARIZE_PIPELINE_VERSION` bumped "1"→"2" to force re-diarization of
  artifacts computed under the old default. See review/31 §A.1a addendum for the full comparison
  table and the caveat that the real clips, unlike the synthetic repro, never triggered the error
  at either ratio.

- **A diarize job whose onnxruntime session logged an error-level kernel failure was still
  reported as a success (`citypods/diarize.py`, review/31 §A.1b).** onnxruntime's C++ logger
  writes error/fatal-level diagnostics straight to the process's stderr file descriptor, bypassing
  Python's `sys.stderr`/`logging` entirely — sherpa-onnx's Python bindings expose no
  severity/callback hook for it. Confirmed in production (R7 Diarization run #59, GH Actions run
  34072536373, "Diarize Denton pilot meetings", 2026-09-07): a `[E:onnxruntime:,
  sequential_executor.cc:620 ExecuteKernel] ... Attempting to broadcast an axis by a dimension
  other than 1. 12288 by 15974` line was logged mid-inference, and ~4.2s later the same job
  reported a normal-looking `diarize done ... ratio=0.142` completion with no Python exception and
  no visible change to the outcome. `diarize()` now redirects fd 2 (`os.dup2`) around exactly the
  `diarizer.process(samples)` call — safe because it only ever runs inside the isolated diarize
  worker process, never the parent — restores it in a `finally` before any exception handling
  runs, and scans the captured output for onnxruntime's own `[E:`/`[F:` (error/fatal, now raises
  `RuntimeError`) and `[W:` (warning, now logged) severity markers. The raised error routes
  through `NativeDiarizeStage._run_one()`'s existing per-item exception handling unchanged,
  marking the episode `speakers_error` instead of silently `speakers_synced`. Independent of and
  a safety net beneath the `window_shift_ratio` fix above: that fix targets the one reproduced
  trigger condition, this detects *any* onnxruntime error-level log during `process()`, known
  trigger or not.

- **A worker that claimed a too-big diarize candidate blocked instead of a smaller one that fit
  (`citypods/stages.py`, `citypods/resources.py`).** review/31 §A.4 always specified "skip to the
  next-largest candidate that clears both checks rather than blocking the slot" when a candidate's
  predicted memory need doesn't currently fit, but that rule was never actually implemented: the
  admission queue's `claim()` picked a candidate by wall-clock time-budget fit alone, and the
  memory check happened separately afterward in `_run_one`'s unconditional, *blocking*
  `reservation.reserve()` call. A worker that claimed a candidate too big for the memory free right
  now therefore held its slot hostage until enough freed up for *that exact candidate* — with no
  path back to the queue to try a smaller one instead. Confirmed in production (denton-tx,
  2026-09-06): three of four workers sat blocked in `reserve()` for 20+ minutes on candidates
  needing 5.9–7.3GiB against ~3.8GiB free, while one long meeting ran alone and queue order (not
  fit) decided whether anything shorter got a turn. Added `MemoryReservation.try_reserve()`, a
  non-blocking sibling of `reserve()`; `claim()` now tries it for each time-fitting candidate in
  longest-first order and returns the first that fits *both* budgets, committing the reservation
  atomically so `_run_one` never reserves it twice — falling back to the old blind-claim-and-block
  behavior only when nothing pending fits the memory that's free right now, which is the one case
  where blocking genuinely is the only option.

- **`r7-diarization.yml` never installed ffmpeg, so every diarize candidate failed instantly
  (`.github/workflows/r7-diarization.yml`).** The job runs on plain `ubuntu-latest`, not the
  `citypods-audio-runner` image `audio.yml` uses (that image is the one that actually ships
  ffmpeg) — but a stale comment claimed "the runner image ships already," and no install step was
  ever added. `citypods/diarize.py`'s `_load_waveform` shells out to a bare `ffmpeg` on `PATH`
  with no fallback, so a live run surfaced this as every one of 170 queued candidates erroring in
  ~18–30s with `ffmpeg is required to decode audio for diarization but was not found on PATH` —
  the pilot was producing zero diarization output. Added the same checksum-pinned static-ffmpeg
  install (matching production's `audio.yml` pin, 7.1.5) and `GITHUB_PATH` export that
  `ci.yml`/`asr.yml` already use, rather than `apt-get install ffmpeg` (Ubuntu noble's package is a
  major version behind).

- **Eight findings from a third CodeRabbit pass on #1485.** *A false cost claim:* the
  `MINUTES_ROSTER_PARSER_VERSION` comment promised a bump "re-extracts from the already stored
  document (no re-fetch, no re-OCR)", but the code fell straight through to
  `fetch_document_bytes` + `extract_document` — a full provider re-download and, for a scanned
  PDF, a second OCR pass over the whole archive. Since that claim was the stated reason the bump
  is safe, the cheap path is now implemented rather than the comment downgraded:
  `_stored_minutes_text()` re-parses the `minutes-text` artifact this stage already wrote, and
  re-fetches only when that artifact is unreadable. *A silently unnameable class of person:* the
  proper-noun guard required every token capitalized, so "Ana de la Cruz" failed on "de" — and
  `self-introduction + title-cue` is the *only* two-signal path a staff member has in a new city,
  so particle surnames would never have been named at all; the first token must now read as a
  proper noun, with known particles allowed after it. *Two stale-skip holes:* `capture_context`
  was absent from the projection digest, so editing it left every ledger row on the previous
  value, and the audit's empty-roster ratio had no recency bound, so a deep append-only archive
  diluted it permanently and records from an already-fixed parser gap kept the finding alive —
  it is now bounded to 90 days like `check_agenda_quality`, while the `disjoint` test stays
  unbounded because its correctness depends on full membership history. *A normative doc
  contradicting the code:* review/31 §C.4.2 listed section and cue resolution symmetrically
  ("both fire → member"), but `classify_speaker_tier` returns on an explicit section before
  consulting cues, so a staff section beats an elected cue — the list is now ordered and cites
  the test that pins it. Plus three test gaps: body scoping and recency for `check_roster_quality`,
  and the naming reserve against a reference backlog larger than the weekly limit, which the
  previous test never actually entered.


- **Six more findings from a second CodeRabbit pass on #1485.** *An office with no name became a
  person:* leading-only role-word stripping always spares the last word, so
  `"ALSO PRESENT: City Manager, City Attorney"` enrolled people called "Manager" and "Attorney",
  who then narrowed `roster_person_ids` and removed correct voice matches for the whole meeting;
  a residue whose every word is a role word is now rejected, while "Mark Manager" still survives.
  *The verdict snapshot had no owner:* `naming_candidate_id` excludes the signal set on purpose,
  so a re-projection between packaging and ingest can legitimately change a candidate's
  combination under the same id — but ingest verified that field against the ledger (rejecting
  the reviewer's ruling as tampering for the system working as designed) while the snapshot read
  it from the same mutable row. Those fields are now *carried* in the issue payload and not
  verified, and the snapshot records what the human actually saw. *A stale derivation version:*
  cue vocabularies, roster parsing, tier rules, canonicalization and the member rule all changed
  what the projection derives from unchanged inputs, which by the rule documented on
  `IDENTITY_PIPELINE_VERSION` requires a bump it had not received — so already-fingerprinted
  episodes would have kept their old projections. *Throughput:* `_finalize` held `finalize_lock`
  across the storage upload, serializing every worker's completion behind one network write; the
  object is content-addressed so no two workers can contend for it, and the upload now happens
  before the lock. Plus two test gaps: the single-worker executor contract is pinned directly
  (every diarize test replaces that factory, so nothing else protected it), and a stage test's
  negative assertion was satisfied by its own seeded rows and would have passed if the stage
  produced nothing.


- **Eleven findings from an external review of #1485, each verified against the code first.**
  Two could publish the *wrong person's* name. (1) The gate approves a `(cluster, name)` pair, but
  the stage reduced its decisions to `dict[str, bool]` and handed that flag to `assign_turn`,
  which independently picks its own best voice match — so clearance earned by "Matt Bodine"'s
  introduction authorized publishing whoever the voice print ranked first. Approved *names* are
  now carried through and the voice match must agree; a disagreement is still recorded as
  `shadow`, which is what puts it in front of a reviewer, and two conflicting approved names for
  one cluster publish neither. (2) `allowed_ids` was body-scoped but `confirmed_names` and
  `person_ids` were registry-wide, so an approved profile for another city's Jane Doe satisfied
  the local member-confirmation check and lent her opaque id to the published attribution; both
  are now scoped. Also fixed: `cue_candidates` was initialized only inside
  `if ep.transcript_words_key`, so a sidecar-less episode either raised `UnboundLocalError` or
  silently inherited the *previous* episode's cues, whose cluster labels mean different speakers
  in a different meeting; `_name_then_title` accepted any comma-terminated phrase, so
  `"Thank you, Assistant Planner Matt Bodine"` proposed a staff member named "Thank you" — which
  auto-publishes, since self-intro + title-cue is a complete staff combination; a memory wait
  could outlast the runtime budget the claim was validated against, so admission is revalidated
  before inference; verdicts joined to the mutable candidate row could migrate into a combination
  no reviewer evaluated, so each verdict now snapshots the combination and tier it ruled on;
  `min_member_verdicts` was missing from the projection digest, so changing it left cached
  publications untouched; the disjoint-roster diagnostic was written into `minutes_roster`, a
  block the speaker-identity lane does not own, so it was discarded on push — the audit now
  derives it from records instead; cached rosters were reused on the strength of their sidecars
  existing, so `MINUTES_ROSTER_PARSER_VERSION` now re-extracts from the stored document when the
  parser changes; naming-review issues carried an opaque cluster id with no timestamps or cue
  text, inviting rulings on name plausibility alone — exactly what the precision table must not
  be trained on; and reference candidates outranked every naming candidate, so a steady arrival
  of eight or more per week could starve naming calibration indefinitely, since only naming
  verdicts populate the precision table.


- **Nine defects from the CodeRabbit review of #1485, each verified against the code first.**
  *Silent misattribution:* `"ALSO PRESENT:"` — the conventional heading for the clerk, attorney
  and manager — matched no qualifier vocabulary, so it fell through as an unsectioned row, and an
  unsectioned roster hit tiers as **member**; the City Manager would have been handed the
  cross-meeting speaker page the tier policy withholds. Their titles were not stripped either, so
  `"City Manager Sara Hensley"` was stored as a person's name, matching no spoken name and
  corroborating nothing. *Unbounded work:* `_InlineExecutor` resolves its `Future` before
  returning, so `future.result(timeout=…)` could never raise — on a single-vCPU runner (or
  `workers: 1`) the backstop was silently unreachable and one hung inference would hold the job
  until Actions sent SIGTERM, the exact failure the backstop exists to bound; a single worker now
  gets a real one-process pool, and the inline executor is test-only. *Budget overrun:* the
  diarize deadlines were anchored at lane-setup time rather than to `enrich_phase_start`, so the
  minutes `pull_state()` spends restoring thousands of objects pushed the 320m backstop past the
  workflow's own 330m timeout — the tag lane already subtracted that elapsed time. *False
  provenance:* `diarize()` accepted any `model` value but always loaded the one segmentation
  release, so a non-default `speakers.model` changed artifact fingerprints and the reported model
  without changing inference; it is now rejected until a validated mapping exists. *Inverted
  signal:* `minutes_roster_status` was assigned before the storage writes it describes, so a
  failed write left `"parsed"` beside an unchanged roster and the audit read the defect as
  healthy. *Deferred ≠ failed:* the diarize backstop wrote `speakers_error` onto the episode, so a
  healthy long meeting that merely ran out of runway read as a broken diarization to the
  feed-health audit until some later run overwrote it. *Unusable command:* `record-benchmark`'s
  `--selected-engine` was pinned to `("pyannote", "wespeaker")` and so could not name the engine
  §A.1a actually selected. Plus two test gaps: membership-signal provenance and registry-name
  canonicalization are now asserted **through the stage**, where deleting the call fails the test.
  Found while fixing these: the disjoint-roster check compared raw spellings, so a legitimate
  minutes correction raised a feed-health issue for the system working as designed.


- **Suspected bad rosters are a feed-health issue with resolution steps (`roster-quality`).**
  `MinutesTextStage`/`SpeakerIdentityStage` persist how each roster parse went on the episode
  record (`minutes_roster.status`: parsed / empty / disjoint), and the daily audit turns a
  repeated failure into one actionable issue — the same record-only pattern `check_agenda_quality`
  uses, so archived episodes outside the provider's fetch window are covered and the audit does no
  new work. A `disjoint` roster (names sharing nobody with the body's own prior meetings, i.e. a
  parse that succeeded on the wrong text) is reported on sight because it actively suppresses
  correct attribution; `empty` rosters only escalate as a feed-wide pattern, since one unparsed
  civic document is normal variation. The issue body carries the effect and five numbered
  resolution steps, with minutes URLs redacted of signed material.

- **Reject roster entries that are not name-shaped, and strip leading titles (review/31 §B.3a).**
  Measured against seven realistic minutes shapes, four produced junk that entered the person
  registry as members: `"a quorum of the Council was established at 6:02 p.m"`, a run-on line
  fused into one six-word "name", OCR noise, and `"Yes"`/`"Absent: None"`. Junk is strictly worse
  than silence here — a roster name enrols a person in the body registry, carries forward as
  standing membership, tiers as a **member**, and through `roster_person_ids` acts as a correction
  constraint (`allowed_ids &= roster_ids`), so a roster of junk resolves to zero known people,
  intersects `allowed_ids` to empty, and **suppresses every correct voice match for that meeting**
  while `confirmed=` simultaneously goes true. An empty roster has no such path: it yields `None`,
  which already means "make no correction". `_clean_roster_name` now rejects spans with digits,
  over five words, over 60 characters, or containing parliamentary/prose tokens, and strips
  leading honorifics longest-first (`Mayor Pro Tem` before `Mayor`). Stripping is not cosmetic:
  corroboration compares the roster name to the *spoken* name, so a stored "Mayor Gerard
  Hudspeth" could never corroborate a chair cue proposing "Gerard Hudspeth" — failing for exactly
  the people who speak most. `MinutesTextStage` also now counts `minutes-roster-parsed` vs
  `minutes-roster-empty`, because "no minutes yet" and "minutes present but unparseable" were
  previously indistinguishable downstream though only the second is a defect.

- **Bound and sandbox the R7 diarize decode, and refuse unknown-length episodes (CodeRabbit
  review of #1484).** Three real defects, each verified against the code before acting.
  `_load_waveform`'s `subprocess.run` had no `timeout`, and it runs inside a worker *before* the
  next `ctx.stop()` check — malformed media could hold its admission slot until the job's own
  330-minute timeout, so it now bounds the decode and reports a stuck one as an actionable
  per-episode error. It was also the only ffmpeg call site in the repo without a
  `-protocol_whitelist` (10+ others pin one); it now pins the narrowest form, `file,crypto,data`,
  since the diarize input is always a local temp file — without it a downloaded artifact that is
  really a manifest could make ffmpeg fetch the URLs it names. ffmpeg's stderr, which reaches logs
  and a stored `speakers_error`, is now credential-redacted and length-bounded. Separately,
  `NativeDiarizeStage` converted a missing served duration to `0.0`, which estimates as 0s of
  runtime and so "fits" any remaining budget while reserving only the base memory footprint — and
  because admission sorts longest-first, such an episode lands late, exactly when the budget is
  tightest. That is run 51's failure mode (an unbounded item admitted because its cost was
  unknown) with the cost hidden behind a default instead of a slow model; those episodes now defer
  as `unknown-duration` until the duration lands.

- **Finish the focused #1231 unexpected-body cleanup and harden its remedy contract.** Added
  normalized `*`/`?` body globs for recurring provider-label families, used them for the seven
  currently affected feed families (including Dallas's dated Purchasing Bids labels), and removed
  the Waco single-GUID exception in favor of the recurring committee selector. The direct remedy
  schema now defers conditional-field validation to the local evidence boundary, preserving valid
  decisions and reporting only incomplete or unverifiable findings for manual review instead of
  failing a whole batch. No pipeline versions, stored episode artifacts, or catalog backfills change.

- **Make `/remedy` direct and bounded (issue #1231).** Classify in the Actions process with local
  schema/evidence correction, shared quota accounting, and no dispatch/deferred cache access.
  Version the remedy recipe by prompt/schema and preserve every finding in the evidence artifact;
  compact batches use local evidence IDs, explicit manual-review outcomes, and action-specific
  validation. Report partial failures honestly, install pinned verification dependencies, enforce
  a 55-minute process deadline with fallback issue reporting, and include findings in the generated
  PR without closing the audit issue on merge. Old remedy cache records are bypassed, not bulk
  deleted; existing audio/enrichment artifacts are unchanged and no catalog backfill is triggered.

- **Resolve R7 speaker diarization pilot city entity scoping and generalize allowlisting
  (GH#1274).** The scheduled R7 diarization workflow (`r7-diarization.yml`) completed in 30–40ms
  reporting `0 ran, 0 errors` because `stages.py` passed feed slugs (e.g.
  `denton-tx-board-of-ethics` or `denton-tx-city-council`) to `pilot_selected()`, while
  `config/site_config.yml` scopes pilot bodies by city entity (`denton-tx`), resulting in every
  episode being skipped as `pilot-not-selected`. Updated `stages.py` (`NativeDiarizeStage`,
  `ProviderTranscriptDiarizeStage`, `SpeakerIdentityStage`, and `_mark_stage_complete`) to use
  canonical entity slugs (`city.city_entity or city.slug`), and enhanced `citypods/speakers.py`
  (`pilot_selected` and `pilot_capture_context`) to support entity-prefixed feed slugs, wildcard
  city selectors (`city: "*"`), wildcard bodies (`body: "*"` or `all_bodies: true`), and global
  allowlisting (`allow_all_cities: true`). Unconfigured capture contexts under wildcard rules
  gracefully fall back to `{city_slug}-audio-v1` while preserving fail-closed security for empty
  pilot lists. No pipeline version change; existing content-addressed artifacts remain valid and
  unprocessed pilot episodes will be picked up on subsequent runs.

- **Chunk the deferred sweep's queue-only v2 submission at the Worker's batch limit
  (`scripts/llm_deferred_sweep.py`).** The sweep handed `LiteLLMBackend.enqueue_batch` its entire
  queue-only backlog in one call; the ingress Worker caps a single enqueue-batch request at
  `_WORKER_BATCH_LIMIT` (1000) jobs and rejects an oversized request with HTTP 400 for the whole
  batch, not just the overflow. Once the backlog grew past that limit, every queue-only record in
  the run failed to submit at once and the workflow went red (`llm-deferred-sweep.yml` failed on
  every run once the pending backlog exceeded 1000). The sweep now chunks the same way
  `BatchingDispatchBackend.flush()` already does — `_WORKER_BATCH_LIMIT`-sized chunks submitted via
  `_enqueue_batch_with_retry` — and treats a chunk not yet attempted when the sweep's deadline hits
  as still pending rather than failed, consistent with "deferred ≠ failed".

- **ASR align/diarization workflows broken by a fleet-wide Python 3.14 Renovate bump.** The
  `github-actions` PR that pinned Actions SHAs (#1353) also bumped every `setup-python`
  step's `python-version` from `3.12`/`3.13` to `3.14`, Renovate's default behavior for that
  input. `constraints/asr.txt`/`constraints/prod.txt` are compiled specifically for CPython 3.12
  (`scripts/compile_constraints.sh` resolves inside `python:3.12-slim-bookworm`), and
  `whisperx==3.8.6` has no distribution satisfying pip's resolver on 3.14 — `asr.yml`'s align
  lane, `asr-bench.yml`, `asr-quality-eval.yml`, and `r7-diarization.yml` all install extras that
  pull in whisperx, and failed deterministically (`ResolutionImpossible`) on every run since the
  merge, while `asr.yml`'s transcribe lane (no whisperx) stayed green. Reverted `python-version`
  to `"3.12"` in the four affected workflows (including `asr.yml`'s `reconcile` job, which shares
  `constraints/prod.txt`), with a comment pointing at the constraints compile target so a future
  blanket Python bump doesn't silently re-break these. No pipeline version change; no stored
  artifacts affected.

- **Active stop and runner budget boundaries for the LLM topic tags workflow.** Added
  `tag_run_time_budget_minutes: 140` configuration and wired `StopSignal` in `citypods/run.py`
  to actively stop `tag` lane runs as soon as tagging producer quotas (tagger and prelabeler)
  are exhausted. Wired `_run_bounded` to honor `ctx.stop` immediately across enrich passes and
  capped global candidate submissions to the purpose allowance window with headroom. In
  `citypods/tags.py`, eliminated duplicate transcript downloads between episode and chapter
  tag input generation.

### Changed

- **Members become established rather than permanently gated, and ASR spellings are corrected
  automatically (review/31 §C.4.12-C.4.13).** "Every member occurrence needs a human" was a
  per-meeting tax that never fell, for the tier that appears in every meeting. A member is now
  *established* after 4 correct rulings for that person on that body (or an approved voice
  profile), after which the ordinary combination gate governs. Both keys are required, not
  either: 4 rulings answer "who is this person, spelled how", while the signal combination
  answers "is *this* cluster them, here" — confirming Jane Doe four times says nothing about
  whether a fifth meeting's cluster is really her, and members are the tier that earns a
  cross-meeting speaker page, so a misattribution compounds. This also tightened prior behaviour:
  a member with an approved voice profile used to publish immediately, bypassing the combination
  gate entirely. The cost is near zero because the same reviews feed both counters — reviewing
  member candidates is what generates combination verdicts. Person statistics are keyed
  `(city, body, name)` and never pooled, since a person belongs to one body, and established
  status is revocable on the same precision bar. Separately, the premise that "later minutes
  correct ASR spellings" turned out to be false: `fuse_proposals` groups on the normalized name,
  so a cue heard as "Gerrard Hudspeth" and a roster reading "Gerard Hudspeth" were two candidates
  carrying one signal each, both failing the agreement rule — a misspelled member produced *no
  name at all*, and minutes could never correct a spelling they never met. `canonical_name()`
  now snaps a heard name onto the official spelling before fusion at a 0.90 similarity bar
  calibrated on real civic pairs (Gerard/Gerrard 0.97, Meltzer/Melzer 0.96, Maguire/McGuire 0.93
  are one person; John/Jane Smith 0.80 and Watts/Watkins 0.83 are not), refusing to rewrite on a
  tie so two similarly-named officials are never collapsed.


- **Minutes attendance lines carry member/staff sections, and `speaker_identity` skips episodes
  with no new work (review/31 §B.3, §C.5.7).** `parse_roster`'s status word was anchored to the
  start of the line, so `MEMBERS PRESENT:` / `STAFF PRESENT:` matched nothing at all — the cities
  that helpfully separate a council member from the City Attorney were exactly the ones whose
  rosters parsed as empty. An optional qualifier is now captured and mapped to a canonical
  `members`/`staff` section (staff wins a mixed "Staff Members Present", since "members" is filler
  there and misfiling a staffer as a member would hand them the cross-meeting speaker page the
  tier policy withholds), and the section is stored on the registry person so `body_membership`
  carries the distinction through the weeks before the next minutes publish. Widening the pattern
  created a new requirement it also satisfies: `Others/Guests/Public/Visitors Present:` lines are
  now excluded explicitly, because the old anchor had been excluding them by accident and the
  roster seeds the person registry — an audience member landing there would be enrolled as a
  probable official and, since an unsectioned roster hit tiers as `member`, could be offered a
  speaker page. Separately, `speaker_identity` stays always-revisit (a human decision must never
  wait on a media mutation) but now does no per-episode I/O when nothing feeding a naming decision
  moved: a coarse run-scoped digest over profiles/verdicts/thresholds, plus a per-episode digest
  over the diarization keys, roster, and **current pull-quote attributions** — that last part so a
  lost or rolled-back record push re-dirties the episode instead of being skipped forever on a
  marker that outlived its own output. Measured on the stage's own fixture: two object reads on
  the first run, zero on the second.

- **R7 naming closes its feedback loop, and covers the minutes-lag window (review/31 §C.5).** Three
  fixes that together make the adaptive gate able to actually learn. (1) `naming_candidates` never
  reached the weekly review queue — `speaker_review.package` built its pool from `candidates` and
  `reference_candidates` only — so no verdict could ever reach the precision table and no signal
  combination could ever become trusted. The three candidate classes are now a table keyed by the
  ledger that holds them, which also fixes a second break of the same shape: `self-introduction`
  rows live in `reference_candidates`, but only the literal `"chair-reference"` kind was
  recognized, so a self-introduction rendered as a shadow-match issue and then failed ingest
  against a ledger it was never in. (2) The queue was ordered by `candidate_id` hash; with a
  weekly limit of 8 that ordering, not the backlog, decides how fast the gate learns, so it now
  ranks references (one approval mints a voice profile that names its subject in every past and
  future meeting) above naming verdicts above shadow matches, better-corroborated first within
  each class. (3) A member speaking in last night's meeting has no roster for weeks and so had
  exactly one signal and never reached review; `body_membership()` now supplies the standing
  "who sits on this body" that `observe_attendance` already accumulates and
  `refresh_membership_status` already decays — no "last N meetings" window to pick or to get wrong
  across an election. It is a **distinct** signal from `SIGNAL_ROSTER` (a roster says someone
  attended *this* meeting; membership says they sit on the body — sharing a precision bucket would
  blend two different-quality signals), it yields once real minutes arrive, and it never reaches
  `roster_person_ids`, which uses a real roster to *remove* names. `UNTIMED_SIGNALS` now names the
  invariant that roster and membership can never name anyone in any combination, however many
  agree — previously true only as a side effect of the originating-signal rule. Also scopes
  `allowed_ids` to the episode's own body, which review/31 §C.4.3 required and which was invisible
  while a single body was piloted.

- **R7 speaker naming is a tiered, self-tuning gate instead of a flat per-cell threshold
  (review/31 §C.4; new `citypods/naming.py`).** `auto_publish_allowed`'s policy — 30 reviews × 30
  days × 95% precision per `(city, body, engine_recipe, capture_context)` cell, plus a private
  gold-set benchmark for that cell — is deleted. It multiplied as `30 × cities × bodies`, so no
  amount of better detection could scale past it, and it produced one publish/don't-publish flag
  for a whole episode, unable to express "confirm this member but auto-name that staffer". The
  replacement normalizes every signal (voice print, chair-recognition cue, self-introduction cue,
  roster corroboration, spoken title) to one claim shape — *signal S proposes name N for cluster
  C* — fuses agreeing signals into a single reviewable candidate, and decides per candidate by
  tier: council/board **members** always require human confirmation, **staff** publish
  unattended once their signal combination has earned it (≥20 verdicts at ≥95% agreement, no
  calendar element), and **everyone else** is never named. Precision is tracked per *signal
  combination* and pooled globally, so city #2 inherits the trust city #1 earned instead of
  re-earning it, with a per-city divergence guardrail that returns a city with genuinely worse
  audio to human review. Cold start is fail-closed. Three consequences worth knowing: the
  precision table is **derived** from the append-only review ledger on every run rather than
  persisted beside it (no second source of truth to drift, and pre-gate verdicts are inert by
  construction instead of needing a destructive migration); a cleared candidate now names its
  cluster **directly** via `cue_identity(method="cue-fusion")`, because `assign_turn` can only
  name a cluster that already matches a stored voice print and a staff presenter appearing once
  never acquires one; and `chair_reference_candidates` now reports a `title_cue` separately from
  `cue_kind`, since "the chair recognizes *Council Member* Jane Doe" carries an elected title
  inside a recognition cue and dropping it would have tiered a council member as `other`.
  `calibration_cell()` survives as the reviewer-facing scope label on ledger rows.

- **R7 diarization runs a concurrent, admission-controlled worker pool (review/31 §A.4).**
  `NativeDiarizeStage.process()` was a strictly serial `for ep in episodes:` loop, so one long
  meeting consumed a whole run and the backlog cleared one item at a time. It now collects every
  candidate up front (admission needs the full eligible set to pick a best fit), then runs a pool
  of `speakers.workers` single-threaded worker processes — measured across three different GH
  Actions runner CPUs (AMD Zen4, Intel Xeon 6973P-C, AMD Zen3), N single-threaded processes beat
  every other split on aggregate throughput by 65-78%, including the same 2-thread single-job
  latency optimum run N-wide. Admission is **best-fit-decreasing**: each freed worker claims the
  largest candidate whose estimated runtime still fits before the start cutoff, which with runway
  means the longest meeting (so long meetings are never starved by a queue of short ones) and,
  as the budget shrinks, narrows to progressively shorter ones on its own — no phase threshold to
  tune. Estimates are re-read per claim, so samples from items finishing this run sharpen later
  decisions. Memory is a second, independent constraint: each worker reserves its predicted peak
  RSS (~350MB + ~650MB per hour of audio, measured near-identically on all three CPUs) against
  `speakers.memory_budget_mb` via the same `MemoryReservation` accountant H8 already uses for
  audio encodes, so several long meetings running at once cannot OOM the runner. A new
  `diarize_backstop_minutes` (default 320) adds ASR's second tier: the start cutoff bounds what
  may *begin*, the backstop bounds how long an in-flight item may keep the job alive, marking it
  deferred and closing admission (it does not kill the subprocess — see review/31 §A.4 for that
  residual and why admission, not the backstop, is the real control). The pool uses a `spawn`
  context, never `fork`: the enrich run always has a heartbeat thread alive, and forking a
  multi-threaded process is the documented CPython deadlock hazard. Model files are prefetched
  once in the parent so spawned workers don't each re-download the same ~46MB, and a
  `BrokenProcessPool` (usually an entry point that runs work at import time, which `spawn`
  re-executes in every child) closes admission with an actionable message instead of failing
  every remaining candidate with the same opaque one. Candidates deliberately hold their
  timed-words *key* rather than its bytes: every candidate is now live at once, so retaining
  each sidecar would have turned a bounded per-item read into a whole-backlog memory spike.
  Also wires `self_introduction_candidates` into `SpeakerIdentityStage` -- it shipped defined
  but never called -- and adds that stage's first tests, which is what surfaced the gap.

- **R7 native diarization engine: pyannote-audio → sherpa-onnx + NeMo TitaNet-Small
  (review/31 §A.1a).** Run 51 (denton-tx, 2026-09-05) exposed pyannote's real CPU cost — ~2.2s
  of compute per second of audio, capping a single diarizable meeting at roughly 2h40m before
  the `diarize_start_cutoff` admission window (285m) runs out, a real problem for this project's
  many longer meetings. A same-day offline trial (two real, transcript-matched Denton City
  Council excerpts, a purpose-built gold-labeling tool, and `citypods/speaker_benchmark.py`'s
  own scoring extended past its prior hardcoded two-engine limit) found NeMo TitaNet-Small —
  run through `sherpa-onnx`'s CPU-only ONNX pipeline — matches pyannote's measured accuracy
  (turn_cluster_accuracy 0.947/0.937 vs. 0.962/0.956) at 8-13x its CPU speed, removing the
  ceiling outright with no GPU/external dispatch. `citypods/diarize.py` now runs
  `sherpa_onnx.OfflineSpeakerDiarization` (pyannote-segmentation-3.0 for VAD/segmentation +
  a swappable, per-recipe-calibrated embedding model, default TitaNet-Small) instead of
  `pyannote.audio.Pipeline`; **neither model is Hugging-Face-gated**, so `HF_TOKEN` is no longer
  needed for this lane (`scripts/preflight_diarization.py` rewritten to validate the new
  models are downloadable instead of checking HF auth; `r7-diarization.yml` drops the
  `HF_TOKEN`/`HUGGINGFACE_HUB_TOKEN` secrets and the torchcodec/shared-ffmpeg workaround
  pyannote needed). `pyproject.toml`'s `diarize` extra is now `sherpa-onnx` + `numpy` in place
  of `pyannote-audio`. TitaNet-Large and naive INT8-quantized TitaNet-Small were both evaluated
  and rejected (no real accuracy gain and clustering collapse respectively — see review/31);
  WeSpeaker-ResNet34/CAM++ were also evaluated and rejected on accuracy despite being fast
  (identity scrambling within continuous single-speaker speech). Also new:
  `citypods.speakers.self_introduction_candidates` — a second automatic naming-evidence signal
  (alongside the existing `chair_reference_candidates`) that scans the first ~10s of a
  speaker's own turn for a self-identification ("MY NAME IS...") or name-then-staff-title
  ("Matt Bodine, Assistant Planner") pattern, for the same identify-then-human-confirm
  pipeline, never assigning a name directly (wired into `SpeakerIdentityStage` by the
  worker-pool change above, which also added the first tests for that stage). Also closes the run-51 cold-start hole the swap would
  otherwise have reopened: `DiarizeRuntimeLog.estimate_seconds` now falls back to a seeded
  `DIARIZE_DEFAULT_RUNTIME_RATIO` (0.2 s/s, rounding up the worst measured single-threaded RTF)
  instead of returning `None`, so a recipe with no samples yet is *bounded* rather than admitted
  with no cap — changing the engine discards every measured sample, which is exactly when that
  matters. The worker pool, best-fit-decreasing admission ordering, and memory-pressure cap (also
  designed in this pass, review/31 §A.4) land separately. New diarization-pipeline recipe hash — existing pyannote-produced `speakers.json`
  artifacts remain valid or reachable; new/changed episodes re-diarize under the new recipe.

- **Preserve external-compute spend during lease cleanup (GH#1329).** Settlement and release
  use the existing reservation's provider cycle when callers omit it, rather than resetting the
  balance to a bare calendar-month key. Explicit stale-cycle callbacks and unknown owners are
  no-ops; admission still rolls provider cycles normally. This prevents Modal/Beam reconciliation
  from erasing settled spend and sibling reservations. Existing incorrect balances require an
  operator correction; the fix does not infer historical charges. No pipeline version changes or
  artifact backfill. The configured provider caps and reserves are unchanged.

- **Reproducible Worker deployments and documented shim-token rotation (GH#1328).** All five
  Wrangler action inputs now pin `4.129.0`, with a Renovate npm regex tracker on the weekly
  hygiene cadence and reviewed upgrades. Wrangler is excluded from the output-affecting custom
  manager rule. The provider shim README documents coordinated secret/Base URL rotation for
  z.ai and OpenCode, including maintenance, validation, and rollback. No pipeline version changes
  or stored-artifact invalidation; existing artifacts are left as-is.

- **One canonical registry for every LLM dispatch lane.** `config/site_config.yml` gains an
  `llm_lanes` block keyed by the exact `LLMRequestPolicy.purpose` string, carrying both that lane's
  models and its Cloudflare Dispatch v2 ingress write budget. `scripts/compile_llm_lanes.py`
  compiles it into the Worker's `ingress_reservations.json`, drift-checked at deploy the same way
  `dispatch_limits.json` already is. This replaces a hand-maintained `INGRESS_PURPOSE_RESERVATIONS`
  var whose keys had drifted to name purposes no client sends — it reserved capacity under
  `topic-tags` and `moments` while the client sends `topic-tags:tagger`, `topic-tags:prelabeler`,
  `r6-moments`, and `r6-judge` — which withheld 10,000 of 30,000 daily ingress write units from
  every real lane while being unusable by the lanes it named. An unregistered purpose is now
  rejected at ingress (`purpose_not_registered`) instead of drawing on shared headroom, so a new
  verb or task requires a new lane entry and a sub-purpose does not inherit its prefix's budget.
  `tagging.llm_model(s)`, `tagging.prelabeler.model`, `moments.llm_model(s)` and
  `moments.judges.models` are removed, and the chapter, tournament, and R5-benchmark routes move
  out of Python constants into the same block. **Model values are unchanged, so no recipe hash
  changes and no stored artifact is invalidated**; `tests/test_llm_lanes.py` pins the
  recipe-affecting strings so a future edit surfaces its backfill cost instead of silently
  queueing catalog rework. The lane's route list is enforced, not merely documented: a job whose
  `allowed_models` name a route its own lane never declared is rejected at ingress
  (`model_not_in_lane`), and both gates also cover the supersession path, which consumes no
  admission budget and so must not be a way around registration. The registry has no per-run
  override by design — the Worker's reservation map is compiled from the committed
  `config/site_config.yml` alone, so lanes resolved from any other config would look like they
  applied in the producer and simply not exist at ingress.

- **Batched research-lane dispatch and a higher dispatch ceiling.** `citypods/tournament.py` and
  `citypods/r5_benchmark.py` built a fresh `LiteLLMBackend` inside their innermost loops, so every
  candidate generation and every pairwise comparison was its own Worker request and the backend's
  per-instance ingest-throttle state was discarded on each call. Both now share a run-scoped
  `PerModelBatchingBackends` collector and submit one bounded `enqueue_batch` per model. The
  tournament's per-run budget is derived from its two lane budgets (candidate jobs and comparison
  jobs bill to different purposes) instead of a hard two-sample clamp that had capped it near 32
  jobs/day, giving 46 samples per run. A lane whose per-run cap exceeds what its daily write
  budget funds is now rejected outright — four lanes shipped with that skew, and the surplus was
  simply rejected at ingress. Worker knobs are retuned against the measured binding
  constraint — the shared 100,000/day Durable Object row-write budget, not the per-invocation
  subrequest ceiling: `MAX_BUNDLES_PER_UTC_DAY` 1,000 → 1,400 and
  `MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` 30,000 → 24,000 lift the dispatch ceiling from 4,000 to
  5,600 LLM calls/day at 69% of the write ceiling. `MAX_BUNDLE_JOBS` stays at 4 because raising it
  is what breaches that budget. No recipe, artifact, or pipeline version changes.

### Fixed

- **Gemini free-tier 429s on oversized single requests, and a silently-deferred `/remedy` path.**
  Live-tested against the real Gemini API this session: `tpm` on the free tier is a hard
  per-request ceiling with no burst room above it — a single request over the usable window fails
  outright no matter how idle the account is — and the real usable ceiling can sit well below both
  `tpm` and the model's advertised context window (confirmed on an otherwise-idle model: ~125,000
  actual, vs. the `250000` both our config and Google's own quota error report). Confirmed live
  this is *not* universal: NVIDIA's free tier accepted a real request nearly 3x its configured
  `tpm` outright, so a blanket scheduler rule would have broken working capacity elsewhere.
  `LLMRoute` gains an opt-in `hard_input_ceiling` field (`citypods/compute/llm_policy.py`), set
  only on the 14 Gemini/Gemma routes in `config/provider_limits.yml` (120,000 for the
  250k-tpm flash family, 8,000 for the 16k-tpm Gemma routes — conservative interim values pending
  per-model calibration), enforced as a second, tighter gate in `select_route`
  (`citypods/compute/llm_scheduler.py`) and in the Cloudflare Worker's token-bucket pacing
  (`workers/llm-dispatch-v2/src/pacing.js`, which previously assumed every route could burst up to
  5 windows deep). `COUNCIL_MOMENT_MODELS` (`citypods/moments.py`) and the `chapter-locator` lane
  (`config/site_config.yml`) gain `deepseek/deepseek-v4-pro` and `moonshotai/kimi-k3` (free NVIDIA
  routes, no hard cap) as overflow for a full-transcript job too large for Gemini's real ceiling.
  Separately, `citypods/audit_remedy.py`'s `/remedy`-issue-comment classification never set
  `purpose` on its `LLMRequestPolicy`; a capacity miss silently persisted a deferred handle to the
  shared registry (`LiteLLMBackend.run_inference` writes it before the caller's own exception path
  runs) for the unrelated `llm-deferred-sweep` cron to retry hours later, disconnected from the
  original request — the opposite of the real-time turnaround `/remedy` promises. It now sets
  `purpose="audit-remedy"` and explicitly discards that handle on a capacity miss instead
  (`discard_deferred`), and its evidence-bundle assembly is now also capped by a token budget
  (`EVIDENCE_TOKEN_BUDGET = 100_000`) as an additional backstop alongside the existing fixed
  `MAX_ARCHIVED_BODIES` body-count cap, so it reliably fits under the tightest `REMEDY_MODELS`
  route's ceiling rather than depending on a fallback model. Trimming escalates in three passes so
  a bundle made entirely of findings already at the minimum-episode floor (nothing left for the
  first pass to touch) can still be brought under budget: strip each episode's free-text `body`
  next, and only as a last resort drop whole findings outright (least-evidenced first, one always
  kept so the model never gets an empty bundle), recording the count on
  `evidence["findings_omitted_count"]`. The Cloudflare Worker's mirror of the same hard-ceiling gate
  (`workers/llm-dispatch-v2/src/pacing.js`) now compares it against the input-token estimate alone,
  matching `select_route`'s contract, instead of the combined input+output `reservation` — the
  Worker was previously rejecting jobs the Python scheduler had already accepted whenever the
  output estimate alone pushed the combined total over the ceiling. `mistral/mistral-large-2512` (`403 tier_not_allowed`
  live) and NVIDIA's `nemotron-3-ultra-550b-a55b` route (`404` live at its configured model id) are
  both currently broken independent of this fix — flagged, not fixed here; Mistral is deliberately
  not depended on for the new overflow paths, since it separately carries its own account-wide
  monthly budget cap. No recipe hash or pipeline version changes: `models[0]` is unchanged on both
  affected lanes, and `hard_input_ceiling`/`EVIDENCE_TOKEN_BUDGET` are scheduler/runner-side only.

- **R6 accepted jobs no longer report false submission failures.** Meeting moments run #13
  accepted all 14 jobs, then treated four immediate poll errors as failed submissions. Shared
  run-scoped collectors now flush bounded enqueue batches only; durable handles retain execution
  and schema failures for normal reconciliation and its existing bounded retry/correction policy.
  Rejected submissions still fail the producer. This also fixes the same collector contract for
  tags, chapters, and research lanes. No recipe/version change or artifact backfill is required.

- **Remedy unexpected bodies workflow runtime, state integrity, and structured output schema.**
  `.github/workflows/remedy-unexpected-bodies.yml` previously took ~30 minutes per run due to
  several compounding issues:
  - Step 1 (`Collect unexpected-body evidence`) lacked Cloudflare R2 credentials, causing
    `pull_canonical_state` to fail manifest resolution and fall back to listing only 424 B2 files.
    Missing historical meeting records caused hundreds of existing meetings in Dallas, Denton,
    and Fort Worth to be falsely flagged as unexpected bodies, producing massive prompts that
    exceeded context budgets and triggered Gemini 429 rate limits. R2 secrets are now wired into
    step 1.
  - Step 1 previously ran against the entire catalog across all cities and feeds, refetching
    sibling feeds on the same source view dozens of times (e.g. Dallas was scraped 36 times).
    `scripts/audit_feeds.py` now accepts `--issue` to scope evidence collection strictly to
    feeds sharing the source keys of affected feeds parsed from the issue state marker, skips
    sibling fetches when collecting evidence, and bypasses issue reconciliation on dry-run
    evidence generation.
  - `classify_unexpected_bodies` now specifies `structured_output` (`unexpected-body-remedy`
    contract bound to `RemedyOutput`) in `InferenceJob.inputs`, preventing Pydantic validation
    failures from unstructured model responses.
  - Removed an unnecessary `apt-get install -y ffmpeg` step and eliminated a redundant second
    `pull_canonical_state` invocation in Step 2.

- **Chapter agenda extraction and boundary locator runtime bottlenecks eliminated.** Eliminates
  redundant 7m 29s replay loop for deferred `JobHandle` items by recording pending status and
  job refs directly in memory after batch flush. Short-circuits agenda text and transcript
  artifact downloads from B2 storage when deferred jobs are already pending. Wires
  `max_dispatches_per_run` from `config/site_config.yml` into runner `StageContext` for
  `chapter-agenda` and `chapter-locator` producer dispatch caps (1,000 max dispatches), avoiding
  quota breaches and Worker write rejections. Pre-filters global queue candidate episodes in
  `_run_enrich_global_queue` down to eligible episodes needing work (dropping candidate queue
  from 25,031 to ~1,777 items). In batch-prepare pass: enabled stats accumulation and deducted
  provisional `llm-pending` counts for replayed `JobResult` items or submission errors to eliminate
  double-counting while preserving accurate stage totals. No recipe, artifact, or pipeline
  version changes.

- **Granicus Worker fallback respects slice download caps on truncated probes.**
  `download_verified` in `citypods/granicus_chunked.py` previously treated `max_bytes` solely as a
  remote media cap (`total > max_bytes`), causing truncated media-fetch probes with an 8 MB cap
  to immediately fail against large meeting video files (>1 GB) with
  `ChunkedDownloadError("Worker object exceeds the configured media cap")` and trigger spurious
  `RateLimitedMediaFetchError` contract probe failures (#1241). Added a `max_download_bytes`
  parameter to `download_verified` to bound byte ranges and stream limits without rejecting large
  remote objects, and preserved captured FFmpeg diagnostic logs when contract checks encounter
  exceptions.

- **Topic-tag dispatches use the registered v2 lane purpose.** `llm_tag_suggestions()` previously
  defaulted to the storage feature name `topic-tags`, while the v2 ingress registry requires
  `topic-tags:tagger`. The tagger and pre-labeler now share explicit purpose constants, preventing
  rejected queue submissions without changing recipes, artifacts, or backfill behavior.

- **Endpoint Contracts workflow installs dev dependencies for AI Gateway probe.** `contracts.yml`
  runs `tests/live/test_ai_gateway_contract.py` via `python -m pytest` to probe Cloudflare AI Gateway
  custom-provider routing, but its install step previously locked only `constraints/prod.txt`,
  failing scheduled runs with `No module named pytest`. The install step now installs `.[dev]`
  constrained by `constraints/dev.txt`.

- **Topic-tag checkpoints no longer spend most of their time in serial storage I/O.** Dispatch
  batches now stage independent B2 payloads and persist accepted/deferred handles with bounded
  concurrency. An ambiguous transport failure retries the exact same prepared envelope, retaining
  job IDs and B2 keys rather than creating an avoidable second upload set. Per-purpose ingress
  budget rejections are now durable deferrals (with reason-count telemetry), not failed
  submissions, and do not trigger a meaningless status poll. Independent source-record
  fetch/merge/upload checkpoints also run with bounded concurrency while retaining the existing
  per-source foreign-block merge. No dispatch quota, recipe, artifact, pipeline version, or
  backfill behavior changes.

- **Topic-tag ingress now reaches the Worker before the runner timeout.** The tag lane formerly
  retained every new queue-only job in a process-local `BatchingDispatchBackend`; its only flush
  was in the final epilogue, so a 165-minute step timeout could cancel the run with zero accepted
  LLM jobs. The collector now flushes before each durable checkpoint, and the pre-labeler has its
  own 1,250-dispatch producer cap rather than continuing after tagger capacity has filled. The
  Worker remains authoritative for ingress and daily quotas; this changes no recipe, artifact,
  pipeline version, or backfill behavior.

- **Tag/moments lanes no longer spend a whole run checkpointing.** The mid-pass checkpoint
  re-anchored its interval timer *before* doing its work, so a checkpoint slower than the 180s
  interval came due the instant it returned and the lane checkpointed continuously; and
  `_run_bounded` refilled its submission window *after* `on_progress`, so the worker pool sat empty
  for that whole window. Measured on an instrumented run: the checkpoint takes **272s then 589s**,
  dominated by the durable state push (225s/555s) rather than the local record persist (47s/34s).
  Together these had the tag lane completing **one item per ~250s cycle** with eight workers
  available — one `stage start`, one `stage done`, then 229 seconds of nothing but heartbeats,
  repeatedly — and being cancelled at GitHub's 180-minute job timeout on three consecutive runs
  (2026-09-03/04). The interval now re-anchors after the checkpoint, scales so checkpoint cost stays
  under ~25% of wall clock, and the window is refilled before the callback so workers keep going
  across it. Adds a thread-activity sampler to the heartbeat, since its existing `active work:` line
  only covers one instrumented call and reported "no tracked work active" for a busy run.

  Verified on three instrumented production runs of the same lane:

  | | `main` | + interval re-anchor | + refill & adaptive interval |
  |---|---:|---:|---:|
  | stage completions / min | 2.6 | 23.6 | **50.6** |
  | worker parallelism | ~1 item / 250s | 2.9x | **5.7x** |
  | distinct sources touched | 3 | 11 | 11 |
  | checkpoint overhead | ~continuous | — | **15% of wall clock** |

  A 261s checkpoint now sets `next_interval=1043s` instead of coming due again after 180s, and
  9 stage completions land *during* that checkpoint where previously the pool sat empty. At 19.5x
  the original rate, a backlog that took the full 180-minute job timeout finishes in roughly ten
  minutes of the same work.

- **The R5 benchmark no longer bills the catalog's prelabel lane, or prelabels an incomplete
  candidate set.** `llm_prelabel_candidates` hard-coded `purpose="topic-tags:prelabeler"`, so the
  shadow benchmark spent the production catalog's ingress write budget while its own
  `r5-benchmark:judge` lane went unused; the purpose is now a parameter that keeps the production
  default. Separately, a prelabel entry that reaches `resolved` is never recomputed, and under
  Dispatch v2 the whole first tagger pass comes back deferred — so the pre-labeler assessed the
  rule engine's candidates alone and permanently froze that verdict, never looking at the LLM
  candidates it exists to evaluate. It now waits for every tagger to resolve an example before
  spending a job on it.

- **LLM producer lanes no longer fail silently.** A failed batch submission is not a deferral —
  nothing is queued, so no later run picks it up — but the enrichment, tournament, and benchmark
  entry points counted the failures, printed a line, and exited 0. All four now report them and
  exit non-zero. `scripts/llm_deferred_sweep.py` had the same defect and is fixed the same way,
  with one distinction its reconciler role requires: submission rejections are counted separately
  from reconcile failures (`submit_failed` in the end summary), and only the former set the exit
  status — a bad payload or a provider error is an ordinary per-record outcome for a sweep and
  must not turn that workflow permanently red. The Worker's new registration gate makes this
  reachable in production: a legacy record carrying the bare `topic-tags` purpose is upgraded to
  queue-only by the sweep and rejected at ingress as `purpose_not_registered`. The four lane workflow steps also gain a step-level timeout below their job
  timeout: a job-level timeout *cancels* the run, which GitHub shows as a grey "cancelled"
  indistinguishable from a manual cancellation and which skips every later step, so nothing is
  persisted or reported. `tag.yml` hit exactly that on eight consecutive scheduled runs between
  2026-08-26 and 2026-09-02. `llm-tournament.yml` gets the same guard for a new reason: its
  sampling step now sizes itself from the lane budget (~46 samples, up from a hard-coded 2), so
  overrunning the 30-minute job would spend all that work and skip the champion-ticket step.

- **Record-first, quota-filling LLM producer lanes.** Record-backed enrichment now prepares from
  the restored append-only episode archives instead of first scraping every live provider and only
  falling back to records on an error. Queue-only topic-tag and R6 moments runs are bounded by their
  committed dispatch-count quotas rather than an earlier runner deadline, allowing each daily run
  to enqueue its full quota when enough pending work exists; Cloudflare Dispatch v2 still owns
  provider pacing, admission, and quota enforcement. No recipe, artifact, taxonomy, or pipeline
  version changes, so existing artifacts are retained and no backfill is auto-invalidated.

- **Serialize Airforce and add a request-start safety margin.** Restores provider and route
  concurrency to one for Airforce's one-RPM Mistral Medium route, and spaces starts by 62 seconds
  (the documented minute plus a two-second clock-skew margin). This is intentionally not
  response-time pacing; it changes scheduling only and requires no recipe, artifact, pipeline
  version, or catalog backfill.

- **Increase Airforce provider and route concurrency.** Raises `concurrency` from 1 to 4 for the
  `airforce` provider and `airforce_mistral_medium_3_5_primary` route in
  `config/provider_limits.yml` and recompiled catalogs (`llm_routes.json`, `dispatch_limits.json`).
  Permits up to 4 concurrent in-flight requests against `api.airforce` to improve throughput now
  that failure modes other than global rate limits are isolated.

### Added

- **System architecture evolution & refactoring program (review/45), detailed to L3.** Records a
  reviewed umbrella for future throughput, reliability, observability, LLM dispatch, and
  modularity work; hardened from an initial "L3 dev-ready" overclaim into a gated L2 program, then
  detailed back to **L3 dev-ready per workstream** the same day — every one of its 18 initiatives
  plus state-store partitioning (§2) and v1 retirement (§3) now carries exact file/function
  references, algorithms, schemas, and test plans grounded directly in the codebase (several
  premises in the earlier draft were corrected against the real code in the process: Initiative
  8's stage-signature claim was factually wrong, Initiative 11's LOC estimate was off by ~10x,
  Initiative 14's "priority already in `llm_lanes`" was false). It does not itself activate a
  state-store cutover, retire v1, or ship an 11-PR schedule — those still-destructive steps carry
  their own explicit maintainer-approval checkpoints inside the now-detailed design; review/26
  duration normalization and review/34 tournament work remain their own accepted designs.

- **review/45 gains Initiative 19, folding in [GH#1463](https://github.com/BashfulBits/city-meeting-podcasts/issues/1463).**
  GH#1463's dirty-source-tracking ask (its item 3) is already GH#1458/Initiative 4 — cross-referenced,
  not duplicated. Its remaining scope (an atomic/expiring v2 admission reservation before B2 payload
  staging, hardening the deferred-job registry's crash-recovery guarantee with a proof obligation
  rather than an assumption, and extended per-purpose admission/rejection stats) is specified as a
  new L3 initiative sequenced after Initiative 4, grounded against the real `enqueue_batch`/
  `coordinator.js` admission flow (confirmed: `write_deferred` already persists accepted jobs
  independently of episode-record persistence, but recipe-hash determinism across a crash/restart is
  currently unproven; rejections are not persisted anywhere today).

- **Provider-chapter fallback gate and bounded v2 ingress/reaping.** Generated agenda and boundary
  extraction now runs only for episodes without `source_chapters`; provider markers clear any stale
  generated overlay and batch-cancel queued v2 fallback jobs. Dispatch v2 now budgets ingress in
  pessimistic Durable Object write units with purpose-scoped reservations, raising the former 5k
  job ceiling without removing its runaway-workflow guard. The deferred sweep consumes v2 terminal
  jobs through a cursor feed and job-reference pointers after one explicit index repair, instead of
  downloading every pending v2 record each cadence. No chapter recipe or pipeline-version bump is
  introduced, so existing no-provider-chapter fallback artifacts are retained.

- **Airforce provider, Mistral Medium latest migration, and 429 throttle fix.** Adds
  `airforce` provider in `config/provider_limits.yml` routing through Cloudflare AI Gateway
  (`custom-airforce/v1/chat/completions`, `AIRFORCE_API_KEY`) to serve `mistral-medium-3.5`.
  Standardizes Mistral Medium routes on `mistral/mistral-medium-latest` (50 RPM / 0.83 RPS,
  25k TPM) with legacy aliases `mistral/mistral-medium-2508`, `mistral/mistral-medium-2505`,
  and `mistral/mistral-medium-3-5` normalized automatically. Clears cross-model overflow routing
  so Mistral Medium traffic stays isolated to official Mistral and Airforce endpoints. Fixes a
  deadlock in LLM Dispatch v2 where transient 429 route buffer penalties were checked as static
  duration thresholds in `_capacityFraction`, permanently excluding throttled routes from
  candidate ranking.

- **Cloudflare AI Gateway rate-limit resilience and Groq free-tier limits update.** Implements
  aggregate provider-level TPM rate limiting across Python (`citypods/compute/llm_budget.py`,
  `llm_policy.py`) and Cloudflare Workers V2 (`workers/llm-dispatch-v2`), sharing token buckets
  across multiple routes under the same provider account (e.g. `nvidia`). Adds per-route and
  provider concurrency limits (`concurrency: 1` on SambaNova, OpenCode, Kilo; `concurrency: 2` on
  NVIDIA) to prevent free-tier concurrency exhaustion. Adds `parseRetryAfterSeconds` in Workers V2
  gateway to capture and honor upstream `Retry-After` and reset headers (`x-ratelimit-reset-*`),
  updating route cooldown buffers dynamically. Adds full randomized jitter (`0.5 + Math.random()`)
  to 429 and transient 5xx retries to break thundering-herd storms. Updates the Groq free-tier
  catalog in `config/provider_limits.yml`, removing deprecated Llama 3.3 routes and adding
  `gpt-oss-120b`, `qwen/qwen3.6-27b`, and `qwen/qwen3.8-27b` routes meeting the Gemma-4 floor.

- **Groq Qwen 3.8 27B free route.** Registers `qwen/qwen3.8-27b` with its published 30 RPM, 1K
  RPD, 8K TPM, 131,072-token context, and 65,536-token output limits. Groq's separate 2M TPD
  ceiling is documented in the provider registry but is not yet enforceable because the route-ledger
  schema has no daily-token field. The route is available for explicit Qwen requests; Gemma routing
  and the production judge remain unchanged pending task-specific evaluation.

- **NVIDIA build.nvidia.com provider and free-capacity pooling for Mistral Medium overflow.** New
  `nvidia` provider in `config/provider_limits.yml` (OpenAI-compatible NIM gateway, `NVIDIA_API_KEY`)
  with a conservative, explicitly self-imposed cap: 12 RPM provider-wide (30% of the ~40 RPM
  community-reported, unpublished baseline) and 100k TPM per route (not a true provider-level TPM
  ledger — see the provider block's comment). Adds direct free routes for `moonshotai/kimi-k3`,
  `deepseek-ai/deepseek-v4-pro-0813`, `google/gemma-4-31b-it`, `openai/gpt-oss-120b`,
  `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`, and `nvidia/riva-translate-4b-instruct-v2`
  (reserved for future translation work), and pools with existing routes for DeepSeek V4 Flash and
  both Nemotron 3 Ultra and Super — the last two previously reachable only through OpenRouter/Kilo/
  OpenCode brokers, whose free Nemotron slots return 429/503 "upstream provider has no capacity"
  under load. Mistral Medium's quota-exhaustion overflow (`model_routing`, both 2508 and 2505) now
  targets DeepSeek V4 Pro and Nemotron 3 Super ahead of Gemini 3.5 Flash Lite, reflecting Mistral's
  own account moving from a rate limit to a $10/mo credit cap. NVIDIA's embedding
  (`nemotron-3-embed-1b`) and TTS (`magpie-tts-zeroshot`) models, and Gemini's embedding
  (`gemini-embedding-1/2`) and TTS (`gemini-3.1-flash-tts`) models, are intentionally **not** wired
  in here — they need a distinct non-chat-completions request shape this schema doesn't support yet.

- **Shared weekly review adapter and merge-gated tournament tickets.** H15, R5, R6, R7, and H16 now use
  one typed issue envelope, publisher, native-child batch surface, trust-gated resolver, and scheduled
  finalizer. Empty batches are not published; blocked capacity is distinct from no candidates; bodies are
  UTF-8 byte bounded with their full workflow artifact retained. H16 evidence children now record durable
  Confirm empty / Restore media overrides and unresolved evidence re-surface. The weekly tag tournament
  publishes one rolling ticket per verb at a strict `>60%` gate. A checked route selection opens a
  configuration-only PR; merge is the maintainer-selected approval gate, and retained-catalog selection
  starts a resumable bounded tag backfill. No output pipeline-version bump is introduced.

### Fixed

- **Debounced weekly review resolution with cohort-wide batch sweep.** Resolves an issue where
  review sub-issues (R5, H16, H15, R6, R7) were not closing when multiple checkboxes were checked
  in rapid succession. GitHub Actions concurrency queue collapsing (`cancel-in-progress: false`)
  previously dropped intermediate runs and individual runs only resolved `$EVENT_ISSUE`. The
  workflow now runs a dedicated `weekly-review-debounce` job that pends until review edits have
  ceased for 5 minutes (resetting whenever a new review edit arrives), followed by an uninterrupted
  `resolve` job that sweeps all open review children together, pre-filters issues with checked
  decisions, and finalizes cleared batches without mid-run cancellation risk.

- **Gemini direct AI Gateway routing and remedy workflow resilience.** Fixes 404 client errors when
  routing direct Gemini calls through Cloudflare AI Gateway by mapping Gemini's path prefix to
  `/v1beta` instead of `/v1beta/openai`, matching LiteLLM's native Google AI Studio adapter
  (`VertexLLM`) which calls `{api_base}/models/{model}:generateContent`. Preserves the
  `/v1beta/openai` base in `config/provider_limits.yml` and worker dispatch payloads for Cloudflare
  Workers compatibility. Broadens exception handling in `classify_unexpected_bodies` and
  `scripts/remedy_unexpected_bodies.py` to catch all inference exceptions, preventing workflow
  crashes and guaranteeing report generation on classification failures.

- **Airforce 429 retry-after guarantees are now authoritative in LLM Dispatch v2.** A parsed
  provider delay is no longer capped or jittered downward; it becomes a route-level `blocked_until`
  floor, including when it exceeds the current executor window or adaptive 429-buffer ceiling.
  Retried work may add only positive post-deadline jitter. This changes scheduling only: no recipe,
  artifact schema, pipeline version, or catalog backfill is involved.

- **Legacy v1 LLM completions can now be recovered without polling the Worker.** The temporary,
  manually dispatched recovery importer scans legacy R2 request records directly. It first joins
  exact v1 references still persisted by the resumable agenda-extraction and chapter-location
  stages, then reconstructs only unfinished agenda/locator prompts from their durable source bytes
  and accepts an R2 record only when one owner matches its exact normalized prompt and recorded
  response-schema shape. It validates the structured response before writing a completed B2
  deferred record, and reports direct and reconstructed candidates, unavailable inputs, pending,
  failed, invalid, unowned, many-owner, and many-record matches separately. It never guesses an
  owner, creates no B2 pending handles, calls no Worker endpoint, and retains R2 records for a
  later verified cleanup decision. This is a temporary migration aid for draining v1; no recipe,
  artifact schema,
  pipeline version, or backfill changes.

- **The temporary deferred sweep did not leave enough reaping time for legacy v1 handles.** The
  scheduled pass now runs for 90 minutes inside a 105-minute Actions timeout, retaining a
  15-minute teardown margin. This allows the B2 deferred registry's finished v1 entries to be
  verified and persisted after snapshot and maintenance work. It does not enumerate unregistered
  legacy R2 requests, alter dispatch rate, change any artifact schema, or trigger a backfill; the
  longer budget is temporary until the registered v1 queue drains.

- **Lifting the v1/v2 split-cap rate-limit multiplier to 1.0 (review/44 Phase 3 coexistence exit).**
  Following complete draining and purging of the legacy v1 LLM queue in Cloudflare R2
  (`citypods-llm-dispatch`), `split_cap_multiplier` in `config/provider_limits.yml` is restored from
  `0.50` back to `1.0`. All provider and route limits (RPM, RPD, TPM, monthly TPM) across Python and
  the Cloudflare Workers (`workers/llm-dispatch-v2`, `workers/llm-dispatch-proxy`,
  `citypods/compute/llm_routes.json`) are now unscaled to full 1.0x capacity.

- **The LLM deferred sweep could turn a failed v2 batch read into a singleton-poll storm.** An
  unresolved v2 handle fell through from the bulk poll into `reconcile()`, so a partial or failed
  recovery could make one Worker invocation per remaining job and consume the full four-hour sweep
  budget without reaping work. V2 now uses one initial and at most one recovery batch, then leaves
  unknown jobs for the next six-hour cadence; legacy queue-only capsules are submitted in bounded
  v2 batches as well. The sweep emits client-owned v1/v2 counts plus one v2 scheduler snapshot and
  runs for 30 minutes within a 40-minute Actions timeout. Both authenticated dispatch endpoints
  now require HTTPS, so a configuration error cannot send their bearer token over cleartext. V1
  remains on its existing temporary R2-backed reap path—no new ledger or endpoint. No artifact
  schema, recipe, pipeline version, or backfill behavior changes. A follow-up after the first
  bounded production run found that its initial registry snapshot still read every B2 record
  serially before the deadline check, so the sweep now emits a flushed snapshot-start event and
  loads at most 16 records concurrently. Snapshot reports include listed/loaded/omitted counts and
  stop admitting reads at the wall-clock deadline, leaving the untouched tail for the next cadence.

- **SambaNova's Free-tier routes were admitting an incorrect daily quota.** The two physical
  SambaNova routes now use the documented 20 RPM / 20 RPD source ceiling, with the existing
  v1/v2 split-cap compiling that to 10 RPM / 10 RPD per dispatcher while both transports coexist.
  The shared provider ledger also carries a 20 RPM safety ceiling, and SambaNova calls override
  AI Gateway's five-attempt retry series with one attempt so a known 429 is not immediately
  re-sent four more times. SambaNova's documented 200k TPD allowance is not modeled because the
  catalog has no daily-token field; this change therefore uses the conservative request cap rather
  than inventing a token parser. No pipeline version or artifact backfill is involved.

- **NVIDIA's per-model rate limit was generalised to every NVIDIA route, throttling the ones doing
  the work.** `deepseek-v4-pro`'s measured ~30/hr quota was applied as `rpm: 0.5` across all nine
  NVIDIA routes. NVIDIA's limits are per model, and `nemotron-3-super` has never returned a single
  429 — but it inherited one request per four minutes per Worker, and it was the route actually
  carrying Mistral Medium's overflow. Combined with `concurrency: 1` and nemotron's 127–140s median
  latency, throughput collapsed. Only `deepseek-v4-pro` keeps 0.5 rpm now; the rest return to 4.
- **The 402 backoff ladder could stop escalating, depending on the day of the week.** The rungs are
  calendar dates — tomorrow, next UTC Monday, start of next month — and those are not inherently
  ordered. On a Sunday "next Monday" *is* tomorrow, so a second 402 bought no additional cooldown;
  near a month end, "start of next month" can fall before next Monday, so a third 402 could regress
  below the second. The rungs are now combined into a strictly increasing ladder, each at least a
  day beyond the previous. Found because the Sunday collision failed the v2 suite on 2026-08-30.

- **Mistral Medium's overflow now prefers the model that was actually measured on the task.**
  `review/40`'s frozen-gold scoring (2026-07-31, 322 source-backed positives over 24 agendas) is the
  only evaluation of agenda-chapter extraction, and DeepSeek V4 **Flash** won it — F1 .734 against
  Mistral Medium's .643. The overflow chain nonetheless led with DeepSeek V4 **Pro**, chosen on a
  general "higher quality tier" argument that never referenced that evaluation; Pro has never been
  scored on this task, and neither has Nemotron 3 Super or Gemini 3.5 Flash Lite. Measurement has
  since undercut the tier argument as well: Pro runs ~42s median with multi-hour 429 lockouts, and
  Nemotron spends ~10k completion tokens per job, mostly hidden reasoning. Flash now leads (two free
  legs, OpenCode and NVIDIA), Pro drops to last, and the config records which orderings rest on
  evidence and which are merely operational.
- **The 429 route cooldown ceiling is four hours, up from thirty minutes.** NVIDIA's developer forum
  reports that each request made while blocked extends the lockout, so a 30-minute ceiling meant ~48
  probes a day, each potentially re-extending it — matching production, where `deepseek-v4-pro` sat
  pinned at the cap and still 429'd 5.5 hours in. The change is also the cheap test of that theory:
  if lockouts shorten once we probe roughly hourly, probing was the cause. Guessing high costs an
  idle route until the next probe, and any success clears the streak immediately; guessing low, if
  the theory holds, costs a lockout that never ends.

- **`llm-dispatch-v2` reset daily quotas on a rolling 24-hour window instead of the provider's
  calendar day, hiding whole models from the scheduler.** `reset_timezone` appeared only in v2's
  compiled catalog and in no v2 source file — v1 has `zonedDateKey`/`routeResetTimezone`, v2 had
  neither. v2 anchored `rpd` at the first request of a window and only refreshed 24 hours later, so
  a route exhausted at (say) 14:00 local stayed exhausted until 14:00 the *next* day, well past the
  provider's real reset. Gemini's free tier rolls at midnight `America/Los_Angeles`, giving up to
  ~14 hours of needless starvation. The consequence is worse than slowness: `_capacityFraction`
  scores an exhausted route 0, and `_rankModelsByCapacity` drops any model whose weighted score is
  0, so an affected model disappears from the ranking entirely and its queued jobs go unclaimed.
  **28 routes carry an `rpd`**, 14 of them Gemini/Gemma on Pacific time. Daily accounting is now
  keyed on `zonedDateKey(now, reset_timezone)` across all three places that touch it — the
  reservation stamp, the capacity score, and `earliestSafeStart`'s readiness — with a new
  `rpd_day_key` column and the usual `_ensureColumn` migration. `rpd <= 0` keeps its pre-existing
  pacing meaning rather than being quietly redefined while fixing timezones.

- **Route rates below one request per minute are now expressible, and NVIDIA is paced to its actual
  per-model quota.** Three separate places clamped a fractional rate *up* to 1 — `_scale_rate_limit`
  (`0.25 x 0.5` became `1`, four times the configured rate), `routeAvailable`'s per-minute bucket,
  and the v1 test harness's split-cap un-scaling. The middle one was the dangerous one: a route
  paced below 1 rpm was refused its first request on a fresh ledger (`0 + 1 > 0.25`), and because
  that refusal is what prevents `requests_available_at` from ever being written, the route would
  never admit anything again — silently dead rather than slow. Recompiling the existing catalog
  changed **zero** routes, so the change only enables new sub-1 configurations.
  **NVIDIA's quota is per model, not per account** — verified on one key by interleaved calls:
  `deepseek-v4-pro` returned 429 nine times out of nine while `nemotron-3-super` returned 200 three
  times, twice inside the same minute. Each route is therefore paced at `0.25 rpm` (15/hr per model,
  against observed lockout onsets at 28 and 37 successes/hr), with the provider-wide cap raised to
  6 so it stays a safety net rather than making nine models share one model's budget. This costs no
  throughput — the quota caps us either way — it spends the budget evenly instead of burning it in
  half an hour and then sitting locked out for 22+ minutes.
- **A 402/429 route block could stay stuck forever when two dispatches landed in the same
  millisecond.** The stale-guard compared `requestStartMs > blockedAtMs`, so a success starting in
  the same millisecond as the rejection was treated as predating it and never cleared the block.
  Now `>=`: a call starting in that millisecond did not begin *before* the rejection.

- **A 429 now stands the whole route down, not just the job that hit it** (`llm-dispatch-proxy`).
  Retrying only the job is not enough against a provider that enforces a quota *window*: it answers
  every request with 429 until the window rolls, so each remaining queued job was still admitted at
  the route's normal rpm and rejected in turn. NVIDIA on 2026-08-29 showed the shape exactly — two
  lockouts of 26.1 and 27.0 minutes absorbing 54 and 47 **consecutive** 429s, with no successes
  interleaved, roughly 50 wasted dispatches per cycle that could not have succeeded. The route now
  takes an escalating cooldown (`throttled_until`), honouring `Retry-After` when the provider sends
  one and otherwise doubling from a minute to a half-hour cap, converging on a ~26-minute lockout in
  about six occurrences rather than fifty. A success clears it, subject to the same stale-guard as
  the 402 block: only a call that *began* after the 429 proves recovery. Both cooldowns are
  measured from the instant the rejection arrived rather than from the batch's start time —
  the latter shortened the window by the upstream call's duration and stamped the stale-guard
  early enough that a sibling starting mid-batch could still clear a cooldown it never saw,
  which also corrects the 402 guard shipped moments earlier. `Retry-After` is parsed in both
  RFC 9110 forms, so an HTTP-date deadline is honoured instead of silently discarded. `llm-dispatch-v2` already
  had an equivalent via `throttle_streak`/`buffer_seconds`, so this closes the gap between them.
  Also corrects a comment that claimed 429 was "already handled by requests_available_at/Retry-After"
  — it was not; `Retry-After` only ever fed the per-job retry delay.

- **A 402 requeue in `llm-dispatch-v2` would have stranded the job permanently.** Claiming a job
  deletes its `job_models` index rows, and the requeue introduced above fell through to a generic
  `UPDATE jobs SET state=...`, leaving the job `queued` while still holding a stale lease and with
  no index row — `claimDispatchWindow` could never select it again, and v1's operator requeue
  script only reads R2, so it would have been invisible there too. It now takes the same branch as
  a durable 5xx retry (clearing the lease and re-indexing) and shares the 5xx retry budget, so a
  route that stays 402 across every cooldown cannot requeue a job forever. Caught in review before
  reaching production.
- **A stale success could reopen a 402-blocked route.** Without a per-route concurrency cap a batch
  runs several requests on one route, and a sibling that *started before* a 402 landed would clear
  the block on completion, proving nothing about the account's balance. The block now records when
  it was set, and only a call that began after that clears it.

- **NVIDIA 429s were a concurrency problem, not a rate problem.** Roughly 57% of post-fix NVIDIA
  calls came back 429 while we were averaging just **1.15 requests/min** — some 35x under NVIDIA's
  ~40 RPM community-reported free baseline — and burning ~1,865 tokens/min against a 100,000 TPM
  cap. Neither limit was binding. What binds is overlap: successful calls run **41s median, 77s
  p90, 399s max**, while 429s return fast and tightly clustered at 8.3–9.1s, the signature of an
  admission rejection rather than a rate window. With v1 at `BATCH_CONCURRENCY: 2` and v2 at
  `MAX_JOBS_PER_ROUTE_PER_BUNDLE: 4`, up to six 41-second calls could pile onto one model. Every
  NVIDIA route now sets `concurrency: 1` (the knob both Workers already honour, as OpenRouter's
  free legs do), with `rpm` 12 → 4 and `tpm` 100000 → 40000 as secondary guards that align the
  config with what the dispatchers could ever exercise. Note the ceiling is per-Worker-ledger, so
  v1 and v2 each keep one in flight while both transports are live — the same coexistence caveat as
  `split_cap_multiplier`.

- **`llm-dispatch-v2` billed for work a free route could have taken.** Its route comparator ranked
  purely by available capacity, with `free` appearing nowhere except the hard exclusion applied when
  a job does *not* set `allow_paid`. So whenever a job did allow paid, a paid route with more
  headroom outranked a partly-consumed free one — the opposite of v1, which tries every free route
  first and elevates to paid only when no free route exists or waiting for one would miss the job's
  deadline. Measured on a mixed pool, 3 of 4 jobs went to the paid route while a free route had
  capacity. Free now sorts ahead of paid before any capacity signal, so paid is reached only once
  every free route is exhausted. Rows read did not regress (35 → 31 on the same probe; the fix adds
  no SQL, only reordering iteration over the already-cached per-window route ledger).

- **A 402 no longer consumes the job that discovered the exhausted budget** (both dispatch
  Workers). The escalating 402 backoff blocks the whole route, but the triggering job was still
  marked terminally `failed` — so every cooldown lapse burned exactly one recoverable job per
  route, recoverable only by an operator requeue. Production showed the pattern precisely: 2
  failures per Mistral route on 2026-08-26, matching `payment_required_streak=2` in the ledger,
  versus 1,260 on 2026-08-22 before the backoff existed. A 402 is a route-level budget signal, not
  a defect in the job, and the dispatcher already has enough information to say so — it blocks the
  route in the same branch. The job is now requeued instead: admission keeps it off the blocked
  route, so it runs on an overflow route or once the cooldown clears, still bounded by `attempts`.

- **Requeued 971 dispatch jobs stranded by the AI Gateway routing bug, and gave the recovery script
  an `--error-status` filter.** The gateway 404s left `mistral/mistral-medium-2508` jobs terminally
  `failed` — 404 is in neither dispatch Worker's `retryableStatus` set and gets no `blocked_until`,
  so each one hard-failed on its first attempt with no failover and was never revisited. They sat
  alongside 1,264 records of the *same logical model* failed with 402 payment-required, which
  `requeue_failed_llm_dispatch.py` could not tell apart: it selected on model prefix alone, so
  recovering the routing failures would have re-submitted the payment failures too — re-failing all
  of them and, since the 2026-08-25 402 backoff, driving an escalating route-wide `blocked_until`
  that keeps other jobs off Mistral as well. The new filter selects on the terminal error's upstream
  status; a dry run and an independent classification pass agreed on 971 exactly, and the apply
  moved `failed` 2,243 → 1,272 with zero conflicts.

- **`workers/llm-provider-shim`: a thin shim for providers AI Gateway cannot address.** The gateway
  rewrites the *last path segment* of a Custom Provider's Base URL to a hardcoded `v1` (undocumented;
  established by registering a throwaway custom provider against an echo service). Kilo's
  `/api/gateway` became `/api/v1` and z.ai's `/api/paas/**v4**` became `/api/paas/**v1**` — each
  reproducing, on a direct curl, the exact 404 the gateway returned. Kilo is fixable by registering
  `https://api.kilo.ai/api/gateway/v1` (it serves that path); z.ai is not expressible under the rule
  at all, so the shim restores its real prefix and keeps it inside AI Gateway's logging instead of
  bypassing the gateway. The shim pins its destinations to an allowlist, fails closed without its
  secret, and forwards only `authorization`/`content-type`/`accept`, because it relays third-party
  API keys. OpenCode is routed through it as well, for a cause never identified from outside: its gateway
  URL was already correct and returned a real 400 directly, yet 404'd through the gateway, and
  replaying the gateway's full header set directly did not reproduce it. The shim resolves it,
  which also disproved the leading theory that opencode.ai rejects Cloudflare-edge traffic.
  Verified 2026-08-29 end to end through the gateway: z.ai 200, Kilo 200, OpenCode a genuine
  upstream 429 (free-tier quota) in place of the routing 404 — and unlike 404, 429 *is* in
  `retryableStatus`, so it fails over properly.
- **Live contract tests for the gateway's undocumented URL join** (`tests/live/`, `pytest -m live`,
  wired into the weekly `contracts.yml`). The deviation lives in Cloudflare's edge, so no offline
  test can see it: these assert every custom provider's configured URL actually reaches its
  provider API (rejecting routing-404 fingerprints, empty-body 404s, and Cloudflare edge blocks
  that would otherwise pass as ordinary 4xx), plus a canary asserting NVIDIA's bare path still
  fails — if it ever starts working, Cloudflare changed the join and the compensating prefixes
  have become double-prefixes.

- **Cloudflare AI Gateway dropped the Base URL path for Custom Providers, 404-ing every NVIDIA and
  SambaNova route.** The gateway joins the caller-supplied path at the provider's *origin root*,
  discarding the path component of the registered Base URL — the opposite of what
  [its documentation](https://developers.cloudflare.com/ai-gateway/configuration/custom-providers/)
  describes (`{base_url}/{provider-path}`). NVIDIA's routes were therefore dispatching to
  `https://integrate.api.nvidia.com/chat/completions` and receiving an empty-body `text/plain` 404
  from NVIDIA's AWS load balancer; SambaNova's were hitting `https://api.sambanova.ai/chat/completions`
  and receiving a plain-text `404 page not found`. Because 404 is not in either dispatch Worker's
  `retryableStatus` set, these hard-failed with no failover. Fixed by carrying the base path in each
  provider's `ai_gateway_chat_path` (`/v1/chat/completions`), verified live against the gateway:
  all nine NVIDIA route models returned HTTP 200 completions, and SambaNova returned a genuine
  upstream 429 in place of a routing 404. A new guard test asserts the invariant for every
  `custom-*` route so a provider added with a root-relative path fails in CI rather than in
  production.
- **Re-enabled `nvidia_deepseek_v4_pro_0813_free` and `nvidia_deepseek_v4_flash_0731_free`,
  retiring a misdiagnosis.** Both were disabled on the theory that NVIDIA gated them behind a
  per-key "Public API Endpoints" entitlement. They were failing for the Base-URL-path reason above,
  and both return HTTP 200 with the path corrected — no entitlement request was needed or filed.
  `deepseek/deepseek-v4-flash` is back to four provider legs.

- **NVIDIA build DeepSeek routes disabled: both 404, root cause not a naming bug.** Both
  `nvidia_deepseek_v4_pro_0813_free` and `nvidia_deepseek_v4_flash_0731_free` return 404 with no
  JSON body. An initial fix changed the pro route's `upstream_model` from
  `deepseek-ai/deepseek-v4-pro-0813` to `deepseek-ai/deepseek-v4-pro`, reasoning the `-0813` suffix
  was a marketing label rather than the API identifier; that reasoning was wrong -- NVIDIA's own
  official sample code for this model uses the `-0813`-suffixed string verbatim, confirmed against
  the real failing request payload, and reverted. Both routes use their correct, docs-matching
  model strings and the correct `https://integrate.api.nvidia.com/v1/chat/completions` URL
  (confirmed against NVIDIA's own OpenAI-SDK sample), yet both still 404. This matches NVIDIA
  Developer Forum reports from multiple unrelated developers of the identical symptom on these
  exact models (`GET /v1/models` lists them, the playground works, `POST /v1/chat/completions`
  404s "Function not found for account" before reaching a serving container) -- most likely
  explanation: NVIDIA gates some models behind a "Public API Endpoints" entitlement that must be
  explicitly requested/granted per API key (see NVIDIA Developer Forum threads "Request Public API
  Endpoints access for my API key" and "Request for access to DeepSeek V4 Pro NIM public API
  endpoint"), which this account's key likely hasn't been granted for these two models yet. Since
  404 gets no automatic block/retry treatment in either dispatch Worker the way a real 429 does,
  both routes are commented out (not just documented) rather than left live to hard-fail every
  attempt.
  `deepseek/deepseek-v4-flash` still has three working legs (SiliconFlow, DeepSeek Direct,
  OpenCode); `deepseek/deepseek-v4-pro`'s only route while this is disabled is DeepSeek Direct's
  paid leg, so Mistral Medium's `model_routing` overflow onto it is not free right now.
- **R7 pilot scope and timed-word artifact integrity (GH#1274).** Denton’s native diarization pilot
  now matches the provider’s explicit `City Council` label family instead of requiring a raw body
  string that Swagit does not persist. Transcript, provider-alignment, native-provider, and external
  worker adoption paths now inspect word-sidecar JSON and require at least one finite, positive-length
  timed word; invalid sidecars are re-routed to alignment or fresh ASR, and fresh outputs cannot be
  marked complete until validation succeeds. Dispatch lease reconciliation uses the same check, so an
  empty `.words.json` cannot settle work as done. Existing valid transcript/ASR bytes are reused; the
  validation fingerprint causes a gradual normal-run audit, and only recordings with missing or invalid
  word timing are regenerated. No output schema or ASR pipeline-version bump is introduced.

- **R7 sidecar review hardening.** Malformed timed-word rows now reject boolean, null, and
  overflowing timestamps without raising; joint and section-only City Council labels stay outside
  the pilot; a provider-linked episode cannot reuse an invalid ASR sidecar; and repeated external
  ASR outputs without usable timed words use a persisted exponential cooldown. The roadmap index and
  regression coverage now record these completion semantics. No output schema or ASR pipeline-version
  bump is introduced.

- **LLM dispatch V2 mixed-result recovery (GH#1318).** Enqueue and poll batches now preserve
  accepted, replayed, pending, completed, rejected, and failed per-job outcomes instead of
  converting one item into a whole-batch failure. Unknown outcomes use one bounded recovery round:
  sets larger than five are retried as a batch, while smaller sets use isolated requests. The
  deferred sweep originally applied the same threshold. Failed poll chunks remain isolated so later
  chunks still run; retry diagnostics omit response bodies. Payload-free structured counters expose
  batch, retry, singleton, and schema-correction request counts. The later batch-only sweep fix
  above supersedes its small-set singleton fallback. No artifact schema, recipe, pipeline version,
  or backfill behavior changes.

- **Unexpected-body remediation evidence collection.** The remediation workflow now passes its
  GitHub token to the audit's issue-reconciliation read and runs that collection in dry-run mode;
  this prevents step 7 from failing with an unset `GH_TOKEN` and prevents evidence collection from
  mutating issues or dispatching a second remediation run.

- **Blank optional R2 endpoint handling.** Storage helpers and the R2 maintenance scripts now use
  the standard account endpoint when `R2_ENDPOINT` is unset, empty, or whitespace-only, while
  preserving explicit jurisdiction-specific endpoint overrides.

- **Observable exhausted storage reads.** S3-compatible object reads now preserve the affected key
  and original cause when bounded transient retries are exhausted. Deferred LLM snapshot and index
  repair paths report and skip only unavailable objects, retain existing pointers during uncertain
  repair, leave migration incomplete until every canonical read succeeds, and continue reconciling
  independent records; downloads use unique per-call staging files; strict reads still surface
  authentication, configuration, and other non-transient errors.

- **LLM dispatch V2 deferred schema corrections and moments reconciliation.** The standalone
  deferred sweep now registers the `moment-extraction` response contract. It also stages one
  corrected v2 payload and submits it through a durable schema-retry endpoint that clones the
  completed job's routing policy into a new idempotency namespace, then consumption-acks the
  malformed source after the replacement record and correction marker are persisted. This replaces
  the v1-only correction path that produced schema-correction failures for v2 jobs and leaves failed
  corrections retryable; uncertain HTTP failures retain the deterministic staged payload for a
  safe idempotent retry.

- **Unexpected-body remediation now catches new table rows automatically.** An audit run dispatches
  the remediation workflow when it creates the consolidated issue or adds a newly affected feed
  row to an existing one. Cosmetic refreshes and changed detail on an existing row do not re-run
  it; `/remedy` remains available for an explicit retry. The rolling consolidated issue is
  preserved, avoiding duplicate tickets for the same feed-health check.

- **Unexpected-body issue guidance now exposes the catch-up command.** Consolidated issues explain
  that a merged feed-config PR does not close the issue until a later audit observes zero current
  unmatched rows. The existing `/remedy` command is documented for explicit retries, and the
  recovery path is discoverable in the affected-row tables.

- **LLM dispatch V2 consumption ack, parallel result resolution, and a 6-hourly sweep.** A v2 job's
  DO row and B2 objects were held for `COMPLETED_RETENTION_DAYS` (38) after completion even though
  the client had fetched, validated and durably persisted the result minutes later --
  `delete_dispatched_ref` is a v1-only path and v2 had no equivalent, so nothing communicated
  consumption. `POST /v2/jobs:ack-batch` now does, called once per poll chunk (not per job) after
  `write_deferred` succeeds, reducing post-ack retention to roughly one hourly cleanup tick --
  completion-to-release still spans the six-hour observation cadence for a job the sweep hasn't
  yet polled. A result that failed structured-output validation remains unacked while the sweep's
  schema-correction path re-reads it, then is acked after the corrective clone is accepted. A failed
  ack is harmless -- the result is already durable client-side -- and never fails the poll.

  Fixed a latent stranding bug found while wiring this up: `purgePendingBatch` selected only
  `completed`/`failed`, so a row already in `purge_pending` was never re-listed. A cleanup run that
  died between the B2 deletes and `confirmPurge` therefore orphaned its B2 objects permanently,
  contradicting the method's own documented idempotency contract. It now re-lists carried-over rows
  first, then tops up to the limit with newly-eligible ones.

  `poll_batch` resolves completed results through a bounded thread pool instead of serially. Each
  completion costs several sequential B2 round trips (the result GET plus `write_deferred`'s own
  reads and writes) which are pure I/O wait, so the sweep's runtime scaled with the completion
  count; measured ~7.9x faster at 16 completions. The deferred sweep moves from once daily to every
  six hours, keeping the 17:30 UTC DeepSeek off-peak run exactly -- a job completed minutes after
  dispatch was previously only *observed* up to ~23h later, which kept both the deferred registry
  and the coordinator's `jobs` table near their maximum between runs.

- **LLM dispatch V2 Durable Object rows-read overage.** `claimDispatchWindow` full-scanned the
  `bundles` table twice on every cron tick -- once for the lease-expiry sweep, once for the
  active-bundle count -- because `bundles` carried only its `bundle_id` primary key and nothing in
  the codebase ever deleted from it. Instrumenting the real coordinator measured **6,400 of a
  tick's 6,424 rows read (99.6%)** from those two statements at 3,200 accumulated bundles, which
  exhausted the Workers free tier's 5M daily Durable Objects rows-read budget on 2026-08-27; the
  cost grew with every bundle ever claimed, which is why reads climbed steadily while writes
  stayed flat. Adds `bundles (state, created_at)`, turning both into index seeks over the
  `active` rows only -- a population `MAX_ACTIVE_BUNDLES` already bounds. Same tick, same table
  sizes: **6,424 -> 30 rows read**.

  Also adds retention for the two append-only bookkeeping tables that had none. `bundles` and
  `attempts` have no B2 counterpart and no client-side reader, so both now age out inside the DO
  (`BUNDLE_RETENTION_DAYS`/`ATTEMPT_RETENTION_DAYS`, default 7) on a bounded per-tick delete
  budget; a bundle is only ever removed once terminal, past retention, and past its lease, so no
  late `completeBatch` can lose one it could still settle. `attempts` gains a `created_at` index
  so that pruning is itself a bounded seek rather than the scan it exists to prevent.

  Finally, wires up `purgePendingBatch`/`confirmPurge`. Both shipped with Phase 2 with tests but
  were called from nothing, so terminal `jobs` rows and their B2 payload/result objects were never
  released. They now run from `scheduled()` on an hourly cadence (`CLEANUP_INTERVAL_MINUTES`),
  deleting B2 objects before confirming the row drop so a crash mid-way simply retries. This
  required a second new index, `jobs (state, updated_at)`: the existing
  `(state, priority, created_at)` index could not serve the purge query's age filter, so wiring it
  up naively would have read every completed job on each run (**60,189 -> 367** VDBE ops at 6,000
  terminal jobs) -- reintroducing the same unbounded-scan shape.

  Adds `test/rows-read.test.js`, a standing guard against this whole bug class rather than
  against these four queries. It exercises every RPC entry point and asserts two invariants: no
  statement may full-scan a table that grows with traffic, and the same operations against 10x
  the accumulated history must read about the same number of rows. The second catches what the
  first cannot -- an index seek constrained only on a low-cardinality `state` column still walks
  every row in that state, which is exactly how the purge-query trap above hides behind a plan
  that reads as `SEARCH`. Verified by mutation testing: removing any of the four indexes, or
  reverting the candidate lookup to a queue-head scan, fails at least one invariant.

- **LLM dispatch V2 rollout compatibility migrations retired.** Both the `job_models` backfill and
  legacy `retryable` recovery migrations (below) completed in production -- confirmed 2026-08-28 via
  a Data Studio query against the live coordinator showing both `scheduler.*_complete` flags at `1`
  -- so their code, config knobs (`MAX_QUEUED_JOB_MODEL_BACKFILL_PER_CLAIM`,
  `MAX_LEGACY_RETRYABLE_RECOVERY_PER_CLAIM`, `MAX_MIGRATION_WRITE_UNITS_PER_UTC_DAY`,
  `MAX_MIGRATION_ROWS_SCANNED_PER_UTC_DAY`), and per-tick state threading were removed from
  `coordinator.js`/`index.js`/`wrangler.jsonc`, along with the tests that only existed to exercise
  them. The `scheduler` columns those migrations wrote are left in place on already-migrated
  instances rather than dropped -- an unused column on a single-row table costs nothing, and
  `ALTER TABLE ... DROP COLUMN` against live production data is an unnecessary risk for zero
  benefit; a fresh DO instance's schema simply no longer declares them. See review/44's "Retired:
  the rollout compatibility migrations".

- **LLM dispatch V2 linear, budgeted compatibility migrations.** Historical queued-job model
  indexing now captures a rollout-time SQLite row-id high-water mark and advances a durable cursor,
  so it reads the finite old population once instead of repeatedly searching the queue head. Legacy
  `retryable` recovery follows the existing state/priority/created index. The migrations share
  conservative daily row-read and write-unit budgets (`250,000` and `5,000`) and cautious per-cron
  caps (four backfill rows, one recovery row); a zero cap or daily budget remains an emergency
  pause. A job whose mappings exceed a daily budget resumes from a durable model offset; partial
  backfill jobs remain out of admission and a `retryable` job is queued only after all mappings
  exist. Each job retains every explicitly allowed model -- there is no allowed-model cap. This is
  scheduler-only: no model fallback, pipeline version, stored artifact, or record format changes.

- **LLM dispatch final-5xx recovery.** AI Gateway now performs the configured short retry series
  before either Worker sees a final response. V1 retains a final 500/502/503/504 as one durable
  pending retry (rather than failing on its former one-attempt production setting). V2 now returns
  a final 5xx to the indexed queue for a later cron, with one bounded outer retry and a short route
  cooldown so other models/accounts can continue draining. A final 5xx can no longer leave
  a V2 record forever in the previously unclaimable `retryable` state: each cron recovers a
  bounded batch of such historical rows, while the V1 offline reindexer has an explicit
  `--recover-retryable` recovery mode. Timeout, transport, and result-write ambiguity is surfaced
  as `failed`, not silently parked. No model fallback, pipeline version, or stored artifact is
  changed.

- **V2 dispatch admission is capacity-ranked, rather than globally FIFO.** The scheduler DO keeps
  an indexed queued-model membership for every explicitly allowed model on each job, ranks model
  pools by their routes' live free capacity, treats 402-blocked, paused, and capacity-exhausted
  routes as zero, and reads only four candidates from a model before trying the next pool. The
  exact per-job token and lane gate remains authoritative. This improves use of independent
  free-tier capacity without adding V2 model routing: V2 still does not use the V1 Mistral →
  Gemini 3.5 Flash Lite overflow fallback. A job's index membership omits any model whose every
  configured route is structurally too small for its own token estimate, so a handful of
  oversized jobs can no longer occupy a model's bounded candidate window forever and starve
  smaller jobs behind them; a SQLite trigger keeps the index's admission-order priority in sync
  with a direct `jobs.priority` recovery edit; and the one-time pre-index backfill cursor latches
  off after its fixed rollout population, rather than re-scanning the queued backlog on every cron
  tick.

- **Pipeline and GitHub Actions reliability hardening.**
  - **Runner timeout bounds:** Reduced `chapter-locator.yml` timeout to 45 minutes to prevent
    hung runner orphan processes from holding runner quota.
  - **Review issue overflow protection:** Added a 60,000-character ceiling guard in
    `llm_evaluation.py` and `llm-tag-review.yml` before creating/updating GitHub review digest
    issues, preventing GraphQL `Body is too long` failures.
  - **Granicus media probe fallback:** Enabled Cloudflare Worker chunked fallback with an 8 MB
    cap for truncated probe fetches in `media.py` when Granicus CDN returns HTTP 403 to ffmpeg.
  - **Auxiliary discovery error handling:** Caught upstream LLM provider exceptions (quota, auth,
    rate limits) in `scripts/city_discovery.py` to return `DEFERRED_EXIT` (75) and added fallback
    provider secrets to `city-discovery.yml`.
  - **ASR quality webhook filtering:** Filtered issue webhook events to `"H15 sample "` in
    `asr-quality-ingest.yml` and gracefully handled missing metadata in `transcript_quality.py`.
  - **Diarization setup ordering:** Placed FFmpeg shared library installation before python
    dependencies in `r7-diarization.yml`.
  - **LLM deferred sweep fault tolerance:** Wrapped individual record reads in `llm_deferred.py`
    so transient storage retries don't abort entire snapshot sweeps.


- **R7 diarization model-access diagnostics.** The preflight now verifies `HF_TOKEN` before
  loading pyannote and reports invalid credentials, unaccepted gated-model terms, unavailable
  configured models, Hub availability, and post-access pyannote runtime failures separately. This
  changes no diarization recipe, artifact schema, or `DIARIZE_PIPELINE_VERSION`; no backfill is
  triggered.

- **R7 diarization runner provisioning.** Explicitly install FFmpeg's shared runtime before the
  pyannote preflight. Pyannote 4 decodes through torchcodec, which needs the dynamically loaded
  `libav*` libraries rather than merely an `ffmpeg` executable. This does not bump
  `DIARIZE_PIPELINE_VERSION`: the shadow pilot failed during runtime preflight, so it produced no
  stored diarization artifacts that need invalidation or backfill.

- **Dynamic `model_routing` expansion and bounded requeues in `workers/llm-dispatch-proxy`.**
  `selectRoute` and `nextCapacityRetryAt` now dynamically expand `model_routing` at dispatch
  time, matching the Python scheduler and ensuring resident R2 records enqueued before an
  overflow route was configured (e.g. Mistral Medium → Gemini 3.5 Flash Lite) immediately
  benefit from overflow capacity without requiring record migration. In addition, `dispatchBatch`
  now defers `no_capacity` heads in memory during the candidate preparation loop and relocates at
  most one blocked head per idle tick, eliminating multi-minute sequential R2 write loops and
  preventing `exceededCpu` runtime terminations under the Workers Free 10 ms CPU budget.

### Added

- **R9 runtime and dependency maintenance automation (Shipped).** Implemented the full
  dependency-pinning and automated maintenance policy from `review/22`. Synchronized
  `.github/renovate.json5` with complete two-lane rule coverage across all Python runtime,
  hygiene, output-affecting packages, and Cloudflare Worker manifests. Added a static CI
  guard (`scripts/check_dependency_policy.py`) that fails if any declared `pyproject.toml`
  dependency escapes Renovate package rule classification, and expanded `ci.yml` to execute
  test suites across all 5 Cloudflare Workers (`granicus-media-proxy`, `swagit-list-proxy`,
  `llm-dispatch-proxy`, `llm-dispatch-v2`, `city-request-intake`).


- **R7 calibrated speaker attribution (in progress).** Added pyannote-backed native speaker-turn
  artifacts, private city/body membership and golden-voice registries, the 30-day/30-review/95%-precision
  public-identity gate, minutes-backed silent correction, R6 single-speaker pull-quote attribution, and
  static speaker pages. Diarization/version backfills are gradual: only episodes with an eligible retained
  transcript/audio artifact are reconsidered; audio and transcript bytes are never regenerated.
  The pilot now serializes its private state per city/source, uses a recipe-specific measured runtime
  profile, scopes profiles/calibration to the active embedding and explicit capture context, requires
  a recorded private benchmark decision before public naming, and confirms valid roster-backed names.
  A bounded weekly GitHub-review issue workflow now harvests authenticated Correct/Incorrect shadow
  labels into the private calibration ledger; the pyannote-vs-WeSpeaker gold-set comparator remains an
  explicit offline run because the gold references are private. The same weekly parent/sub-issue
  batch now reviews conservative transcript cues such as “Commissioner X” and “Council Member X”
  as possible golden voice references without assigning names automatically. The Denton pilot now has
  a scheduled/manual `r7-diarization.yml` lane that runs native diarization followed by identity
  projection, with a shared `HF_TOKEN` model-access preflight and cached Community-1 runtime. The
  diarization model recipe is intentionally changed content-addressably, so existing artifacts are
  retained and reprocessed gradually by the recurring lane rather than invalidated in one backfill.

- **R6 calibrated moments and shareable clips.** Added council-only free Gemini 3.6/3.5 routing,
  immutable Good/Borderline/Reject review records, background independent judges, deterministic
  admission gates, RSS soundbites, and grounded captioned MP4 clips. Clips preserve source audio,
  use a versioned face/mouth-motion speaker crop when confident, and otherwise retain a safe group
  composition. The dedicated daily R6 lane carries the v2 dispatch credentials and batches its
  shared 40-job extraction/judge allowance into one bounded ingress request; existing records stay
  unchanged until normal staged processing reaches them.

- **Run-batched v2 topic-tag and chapter dispatch (review/44 Phase 4).**
  `BatchingDispatchBackend` collects new `queue_only` tagger/prelabeler jobs across the tag lane's
  concurrent per-episode work, including recursively split chapter windows, and now also collects
  the chapter-agenda and chapter-locator lanes' jobs across their full global queues. Each chapter
  stage replays only its accepted jobs after the bounded 1,000-job `enqueue_batch`/`poll_batch`
  flush, retaining its established artifact finalizer and real durable reference; a failed batch
  submission is recorded on that episode and remains retryable next run. `poll_batch` partitions
  all v2 status requests at the same 1,000-handle limit, and the deferred sweep no longer follows
  a successful bulk poll with one singleton poll for every still-pending v2 handle. Cached results,
  direct/v1 calls, and terminal-error recovery remain unchanged. No recipe, candidate/artifact
  schema, pipeline version, or backfill behavior changes.

- **Cross-model overflow routing (`model_routing`) and a Mistral Medium → Gemini 3.5 Flash Lite
  route.** Added an optional `model_routing` map to `config/provider_limits.yml`: a job pinned to
  one model (`allowed_models=(source,)`) becomes eligible for its configured target model(s) too,
  once the source's own routes are exhausted or paused — extra daily capacity for a job without
  editing the job or caller. Compiled into both `citypods/compute/llm_routes.json` and
  `workers/llm-dispatch-proxy/src/dispatch_limits.json`; the Python scheduler
  (`llm_scheduler.select_route`) and the `llm-dispatch-proxy` Worker
  (`normalizeChatRequest`) both expand a request's allowed models the same way, so it applies
  uniformly across transports. Ties still prefer the caller's own requested model over an
  overflow target when both are equally eligible. Routed Mistral Medium (2508/2505) to Gemini 3.5
  Flash Lite's independent free-tier pool as the first use, to help drain the queued-request
  backlog built up during Mistral's monthly-quota pause (see the secondary-capacity entry above)
  without touching the queued jobs themselves.

- **Explicit LLM alternates now precede config-injected overflow routes.** The v1 dispatch Worker
  now keeps every caller-supplied `allowed_models` entry ahead of models added by `model_routing`.
  Previously, expansion interleaved Mistral Medium's Gemini overflow before its explicit Llama
  3.3 70B peer, so queued agenda extraction always selected Gemini whenever it had capacity and
  never reached SambaNova. This is a dispatch-selection fix only: no pipeline version changes and
  already-queued durable requests pick up the corrected ordering dynamically on their next tick.

- **V2 dispatch now separates job discovery from route choice.** Capacity-ranked model indexes
  remain the bounded mechanism for finding queued work, but after a job is found the Durable
  Object ranks every route explicitly allowed by that job. Previously the alphabetically first
  tied model pool (commonly Gemini) both found and claimed the job, so later Llama/SambaNova peers
  were never examined even when a cron tick returned fewer than four jobs. Equal-capacity routes
  now retain the caller's `allowed_models` order. Existing queued jobs adopt the fix on their next
  claim; there is no pipeline-version change or artifact backfill.

- **Secondary Mistral dispatch capacity and deeper v1 queue lookahead.** Added independent
  secondary-account routes for every native Mistral model, using `MISTRAL_API_KEY_SECONDARY` and
  the same RPM/TPM limits each primary route had before its temporary `rpd: 0` quota pause. The
  primary routes remain paused. Increased v1's ready-marker lookahead from 16 to 500 so a run of
  jobs blocked on the primary account is less likely to hide work eligible for another route.

- **Phase 2 of bounded bundled LLM dispatch (review/44): DO-driven paced dispatch, implemented in
  [PR #1254](https://github.com/BashfulBits/city-meeting-podcasts/pull/1254).** Brings
  `workers/llm-dispatch-v2/` online as a real dispatcher, draining jobs Phase 1 ingests. Adds to
  `src/coordinator.js`: `claimDispatchWindow` (fenced admission — bundle/active-bundle/in-flight/
  daily caps, priority-then-distinct-route-then-aging-then-size ordering, capped at
  `MAX_CONCURRENT_ROUTE_LANES` concurrent lanes), `attemptStarted`/`authorizeRetry` (fenced attempt
  tracking and bounded 429 retry authorization), `completeBatch` (settlement with calibration
  folded in — margin_tokens only ever increases), and bounded B2 cleanup RPCs
  (`purgePendingBatch`/`confirmPurge`/`confirmNeverAccepted`). Adds a route-capacity/pacing model
  in the new `src/pacing.js` (fixed-window RPM/RPD counters plus a refillable TPM token bucket,
  independently verified by 16 pure-function tests) and route-catalog selection in the new
  `src/routes.js`, both extracted from `workers/llm-dispatch-proxy`'s existing patterns per Phase
  1's own instruction to reuse rather than fork provider logic. Implements the `scheduled()`
  executor in `src/index.js`: claims one paced window per cron tick, runs each route lane
  independently and just-in-time (no B2 access before a job's own `wait_ms` elapses), and reports
  every attempt in one `completeBatch` call. Adds a from-scratch AWS SigV4 client
  (`src/b2.js`, independently cross-verified against a separate Node-crypto re-derivation of the
  same signatures) for the executor's B2 reads/writes — the ingress Worker still never touches B2.
  Adds `src/gateway.js` for AI Gateway request construction, adapted from
  `workers/llm-dispatch-proxy`'s `resolveProviderCredentials`/`upstreamRequestForRoute`.
  `scripts/compile_llm_limits.py` now also compiles `workers/llm-dispatch-v2/src/dispatch_limits.json`
  (same catalog shape v1 already gets, kept in sync automatically). The per-minute cron trigger is
  back in `wrangler.jsonc` now that `scheduled()` does real work. v2 still carries no live traffic
  in production: no GitHub workflow has been cut over to `enqueue_batch` yet (a separate deployment
  decision, tracked with Phase 1's dominant-call-site cutover) and no compiled route yet advertises
  `transport: "llm-dispatch-v2"` (Phase 4) — this phase makes the dispatch pipeline itself real and
  tested, ready for the shadow-mode validation gate Phase 2's own plan requires before any of that.

- **Phase 1 of bounded bundled LLM dispatch (review/44), implemented in
  [PR #1253](https://github.com/BashfulBits/city-meeting-podcasts/pull/1253).** Implemented the
  initial parallel `workers/llm-dispatch-v2/` deployment with SQLite-backed `LLMSchedulerDO`
  Durable Object coordinator, pure validate-then-DO pass-through with zero Worker-side B2 I/O on
  ingress, and batch ingress/polling endpoints (`/v2/jobs:enqueue-batch`, `/v2/jobs:poll-batch`,
  `/v2/jobs:resolve-unknown-batch`, `/v2/jobs/{id}:schema-retry` — the last two land as stubs;
  `schema-retry` returns `501` until Phase 2's dispatch machinery exists to back it). Added
  `enqueue_batch` and `poll_batch` methods to `LiteLLMBackend` in `citypods/compute/llm.py` with
  direct client-side B2 payload staging (the ingress Worker itself never touches B2 — see
  review/44's connection/subrequest-limit revision) and client-side throttling to self-limit
  before making HTTP requests, updated `llm_deferred_sweep.py` to batch-poll v2 handles before
  its existing per-handle reconciliation loop, and updated `citypods/compute/llm_policy.py`.
  v2 stays inert until `dispatch_v2_url` is configured (`CITYPODS_LLM_DISPATCH_V2_URL` /
  `LLM_DISPATCH_V2_URL`, alongside `CITYPODS_LLM_DISPATCH_V2_AUTH_TOKEN` /
  `LLM_DISPATCH_V2_AUTH_TOKEN` and `CITYPODS_LLM_DAILY_INGEST_CAP` / `LLM_DAILY_INGEST_CAP`), since
  `LiteLLMBackend._available_transports()` and `_enqueue_durable_policy_job` both gate on it; the
  Worker deploy itself additionally needs `CLOUDFLARE_LLM_API_TOKEN` as a deploy-time secret.

- **Batch LLM job dispatch at every `queue_only=True` call site (review/44 follow-up), implemented
  in [PR #1262](https://github.com/BashfulBits/city-meeting-podcasts/pull/1262).** Production
  Cloudflare Worker logs showed every `enqueue-batch` POST from the chapter-agenda/chapter-locator
  lane carried exactly one job — despite the v2 protocol, DO, and `LiteLLMBackend.enqueue_batch`/
  `poll_batch` all supporting up to 1000 jobs/call since Phase 1, no call site ever actually
  accumulated more than one job before submitting, so the dominant lane was still making one Worker
  request per episode. Added `dispatch_job_batch()` to `citypods/compute/llm.py` — one
  `enqueue_batch` call for a whole run's jobs (falling back to per-job retry only if the batch call
  itself raises, since `enqueue_batch` raises for the whole call on a single job's
  `idempotency_conflict`), plus one `poll_batch` reconcile pass for any still-pending v2 handles —
  and restructured `AgendaChapterCandidatesStage`/`ChapterBoundaryLocatorStage`
  (`citypods/stages.py`) and `citypods/tournament.py`'s pairwise-judge comparison phase to build
  every job first, dispatch the whole set in one call, then finalize each result against its own
  context. `citypods/tags.py`'s own model-generation dispatch (`llm_tag_suggestions`) and the
  transcribe/align call sites remain one-job-at-a-time, deferred to review/44 Phase 4 — not because
  structured-output validation is hard (that's ordinary finalize-step work, same as the sites
  above), but because `llm_tag_suggestions` recursively splits one episode into a variable number
  of jobs internally and `TagsStage` runs episodes through a worker-thread pool sharing a live,
  incrementally updated per-run dispatch budget; see review/44 Phase 4 for the detail.

- **Read-only v1 dispatch queue-order report (`scripts/report_pending_dispatch_queue.py`,
  `Report LLM dispatch queue` workflow).** Operator diagnostic for the Mistral pause above: lists
  the v1 Worker's pending `ready/` markers in their real R2 lexicographic dispatch order, resolves
  each job's candidate routes via the same `model_aliases`/`model_routes_map` lookup
  `workers/llm-dispatch-proxy/src/index.js` uses, and checks each candidate against
  `state/dispatch_budget.json` and its compiled `rpd` to flag routes paused (`rpd: 0`),
  reactively blocked (`blocked_until`), or reporting capacity. Never writes to R2 — no marker
  relocation, requeue, or ledger mutation. Flags whether a job is only reachable through
  currently-paused routes ("STUCK") vs. has an open alternative ("ELIGIBLE"), and separately
  whether it sits within the Worker's 500-marker (`DEFAULT_READY_LOOKAHEAD`) lookahead window —
  since `dispatchBatch`'s per-tick scan already skips a `no_capacity` head in place (or relocates
  it once blocked past `DEFER_IN_PLACE_SECONDS`) rather than stalling on it, a run of STUCK jobs
  at the queue head only actually blocks a later job once it fills that whole lookahead window.

- **Configurable global token estimate buffer (`token_estimate_buffer`).** Added a new top-level
  setting `token_estimate_buffer` (e.g. `0.90`) in `config/provider_limits.yml` that applies a
  scaling multiplier to all compiled token rate budgets (route `tpm`, provider `monthly_tpm`,
  and provider `tpm`) across `llm_routes.json` and `dispatch_limits.json`. This provides a
  zero-runtime-overhead calibration knob against token estimation drift and rate limit 429s.

### Fixed

- **Transient provider HTTP error handling in sharded enrich lanes.** Updated
  `is_transient_provider_error` and `ProviderError` to recognize retryable HTTP status codes
  (`500..599`, `429`, `408`, `425`) across exception attributes, responses, causes, and status
  messages. Prevents transient upstream provider 5xx outages (e.g. Granicus archive index 500s)
  from failing sharded matrix jobs when all other assigned sources and audio materialization work
  succeeded.

- **Downstream enrich lane error recovery and thread-safe contract registration (run #313 fix).**
  Fixed two issues that caused Chapter Agenda extraction (workflow run 313) to exit with code 1.
  First, `_run_enrich_global_queue` now treats all record-backed downstream enrichment lanes
  (`transcribe`, `align`, `diarize`, `speaker-identity`, `tag`, `moments`, `chapter-agenda`,
  `chapter-locator`, `chapter`) as secondary enrichers: when an upstream provider fetch fails
  (such as an external Granicus HTTP 500 outage), the lane falls back to
  `pipeline.fetch_merge_from_records` to continue processing existing locally persisted records,
  and reports unrecoverable source fetch failures as `skipped` rather than `error`. Second,
  `citypods.compute.structured` contract registration was made thread-safe and idempotent with a
  global lock, eliminating race conditions in multi-threaded worker pools where concurrent initial
  invocations caused `ValueError: duplicate or empty structured-output contract`. Incompatible
  schemas still fail closed, rather than silently reusing the wrong response contract.

- **ASR Quality Eval MMS_FA model caching and dependency cascade.** Added
  `scripts/prepare_mms_fa.py` to provide a robust local cache → B2 mirror → upstream Meta CDN
  download cascade for the L2 CTC aligner checkpoint (`model.pt`), eliminating CI failures on
  Actions cache misses. The existing MMS_FA bytes are now SHA256-verified and all model cache/B2
  identities are exact, so a future model revision cannot reuse old bytes. This verifies the
  already-used model and does not change the H15 evaluation recipe or trigger re-scoring.
  Hardened `.github/workflows/asr-bench.yml` to use the project's SHA256-verified static ffmpeg
  pin (replacing unpinned `apt-get install ffmpeg`), prepare models after installing its storage
  dependency, and preserve its selected model matrix. Added aligner model caching to the `align`
  matrix lane in `.github/workflows/asr.yml`, and updated
  `review/22-dependency-and-reproducibility-policy.md`.

- **Separate per-lane chapter maintenance leases and key-by-key candidate merge.** Separated the
  shared chapter maintenance mutex into independent per-lane R2 CAS objects
  (`maintenance-leases/chapter-agenda.json` for `chapter-agenda.yml` and
  `maintenance-leases/chapter-locator.json` for `chapter-locator.yml`), and made
  `generated_agenda_candidates` a composite field merged key-by-key in `merge_preserving_foreign`.
  Previously, both workflows shared `maintenance-leases/agenda-chapter-reset.json`, causing the
  chapter locator workflow to fail with `MaintenanceLeaseBusy` whenever schedule delays or longer
  extraction runs overlapped their execution times. `scripts/reset_agenda_chapter_state.py` now
  claims both leases as a composite transaction before mutating state during manual recovery. A
  short shared `maintenance-leases/chapter-record-write.json` lease now serializes only the
  non-CAS B2 read/merge/upload commit, preventing overlapping lanes from losing each other's
  changes while preserving concurrent extraction work. The merge also honors the chapter reset's
  explicit deletion of stale `generated_agenda_candidates` state.

- **Free-model alternates for jobs that dispatched only to Mistral (2026-08-18 follow-up to the
  Mistral pause below).** Agenda-chapter extraction (`chapter_titles.AGENDA_PRODUCTION_MODEL`) now
  has `meta-llama/llama-3.3-70b-instruct` as a same-priority alternate
  (`AGENDA_PRODUCTION_MODELS`), with `finalize_agenda_job`/`ChapterAgendaCandidatesStage` now
  recording whichever model the scheduler actually dispatched to (`result.model`) instead of
  always labeling the artifact with the pinned constant. The shadow-only locator/title-equivalence
  selector (`chapter_locator.select_locator_model`) is now `select_locator_models`, returning every
  same-priority candidate for a request's size instead of one: Mistral is supplemented with the
  free `deepseek/deepseek-v4-flash` (OpenCode Zen tier) and `nvidia/nemotron-3-ultra-550b-a55b:free`
  routes below their respective context ceilings, with Gemini kept as a last-resort escalation
  beyond every free tier (its free quota is tiny). `LocatorRequest`/`AgendaItemExtractionRequest`/
  `TitleEquivalenceRequest` gained an additive `models: tuple[str, ...]` field alongside the
  existing single `model: str` (still the primary candidate), so the research scripts that build a
  direct single-model backend from `.model` are unaffected. The weekly topic-tag tournament
  (`tournament.py`, `.github/workflows/llm-tournament.yml`) replaced its Mistral contestant with
  `zai/glm-4.7-flash` and added `google/gemma-4-26b-a4b-it` as a 4th contestant, growing
  `CONTESTS` to the full 6-pair round robin. Removed the now-dead `mistral/mistral-small-2603`
  entries from `r5_benchmark.OPTIONAL_TAGGER_MODEL` and `audit_remedy.REMEDY_MODELS`.

- **Mistral provider paused: monthly token budget exhausted (2026-08-18 hotfix).** Mistral moved
  to account-wide monthly token metering; the current cycle's allowance is used up (resets
  2026-08-31). Pinned `rpd: 0` on all seven Mistral routes in `config/provider_limits.yml`
  (`mistral_codestral_2508_primary`, `mistral_devstral_2512_primary`,
  `mistral_small_2603_primary`, `mistral_medium_2508_primary`, `mistral_medium_2505_primary`,
  `mistral_large_2512_primary`, `mistral_large_3_primary`,
  `mistral_labs_leanstral_1_5_1_primary`), recompiled via `scripts/compile_llm_limits.py`. This
  routes through the existing quota-exhaustion path (`LLMBudget.available()`/`select_route()`)
  rather than the route's `rpm`/`tpm` fields, so dispatch is deferred and retried (at each local
  midnight, via `_next_quota_reset`) instead of hard-failing callers like
  `AgendaChapterCandidatesStage` that dispatch to Mistral (`AGENDA_PRODUCTION_MODEL`)
  unconditionally, and avoids the `ZeroDivisionError` a literal `rpm`/`tpm` of `0` would hit in
  `LLMBudget.reserve()`'s rate-schedule math. `providers.mistral.monthly_tpm` was also set to `0`
  as a documentation-of-record value, though it is not read by the scheduler or Worker today.
  Remove the `rpd: 0` overrides once the monthly allowance resets and a real budget is sized.

- **LLM dispatch v2's `enqueue_batch`/`poll_batch` payload I/O against production storage
  (2026-08-18 incident follow-up).** Production wires `LiteLLMBackend`'s `storage=` to
  `citypods.storage.routing.RoutingStorage` (B2 primary + R2 coordination), whose
  `COORDINATION_PREFIXES` deliberately excludes `payloads/`/`results/` — v2 job payloads are
  B2-resident by design (see `workers/llm-dispatch-v2`'s own SigV4 client), not R2 coordination
  state. `_storage_client()` (used by both `enqueue_batch`'s payload write and `poll_batch`'s
  result read, `citypods/compute/llm.py`) previously returned the router itself, so every
  `payloads/…` `put_cas`/`get_bytes` call routed to the B2 primary and then correctly hit
  `RoutingStorage`'s own safety gate — B2 is deliberately marked non-`cas_capable` there, since it
  doesn't enforce real If-Match/If-None-Match — raising `NotImplementedError` before the batch
  ever reached the dispatch Worker over HTTP. This is why wiring `LLM_DISPATCH_V2_URL`/
  `LLM_DISPATCH_V2_AUTH_TOKEN` into the six GitHub workflows alone did not stop the ingest flood:
  `citypods-llm-dispatch-v2`/its Durable Object never saw a single request, while the exception
  was swallowed per-item by `TagsStage`'s existing error handling and every call kept falling
  through to `llm-dispatch-proxy` (v1). Fixed by having `_storage_client()` reach past the router
  to its `.primary` B2 backend directly when `self.storage` is a `RoutingStorage` (whose own
  `put_cas`/`get_bytes` never gated on the `cas_capable` flag to begin with — only the router did)
  — an unconditional write is exactly right here, since `enqueue_batch` already only ever calls
  `put_cas` with no `if_match`/`if_none_match` (`job_id` is a fresh UUID per call, so there is no
  CAS race to protect). Added a regression test in `tests/test_compute_llm_dispatch_v2.py` using
  the real `RoutingStorage` (not the flat mock the rest of the suite uses, which doesn't
  reproduce the prefix-routing gate and is why this shipped untested against the real topology).

- **Stale v1-backlog reconcile storm in `_chapter_job_result` (2026-08-18 incident, continued).**
  `citypods/stages.py`'s `_chapter_job_result` called `backend.reconcile()` on every `JobHandle`
  `run_inference` returned, including a pre-existing deferred handle from before
  `LLM_DISPATCH_V2_URL` was configured (`backend != "llm-dispatch-v2"`). v1 never had a
  poll-batch endpoint, so reconciling one meant one `GET /v1/requests/{id}` Worker invocation per
  stale episode on every chapter-agenda/chapter-locator run — measured at ~1980 such polls in
  under 10 minutes, all returning `202`, zero progress. Fixed by only reconciling v2-backed
  handles; a stale v1 handle is now left untouched and still reported pending. Also declares
  `"observability": { "enabled": true }` in `workers/llm-dispatch-v2/wrangler.jsonc` — Workers
  Logs, enabled by hand in the dashboard to diagnose this incident, kept reverting to disabled on
  the next deploy because nothing in source declared the setting.

- **`dispatch_v2_url`/`dispatch_v2_auth_token` never wired into the tag/tournament/r5-benchmark
  backends (2026-08-18 incident, continued).** `LLMBackendConfig` has no env-reading
  `__post_init__`, so a field omitted from a manual construction is `None` regardless of the
  environment. `citypods/run.py`'s `tag_backend` (the tag lane's actual backend) and
  `citypods/tournament.py`'s `_backend()` hand-rolled only `dispatch_url`/`dispatch_auth_token`
  and were never updated when v2 shipped — every `queue_only=True` policy from those two fell
  straight through to the legacy v1 branch no matter what was configured. Fixed by building all
  three from `LLMBackendConfig.from_env()` via `dataclasses.replace()` instead of hand-copying
  env vars, closing the bug class for any future field added there too.

- **`console.error`'s second argument silently dropped by Cloudflare Workers Logs (2026-08-18
  incident, continued).** `console.error("x failed", err)` in `workers/llm-dispatch-v2/src/index.js`
  never surfaced the actual `Error` in exported logs — only the literal call-site string did,
  even with a custom Logs field added in the dashboard. Added `describeError()`, rendering any
  thrown value into a string used both in `console.error` and the HTTP response body's `detail`
  field (previously a generic `"Coordinator request failed"`), so the real cause now also shows
  up in the Python client's own error output.

- **`LLMSchedulerDO` never extended `DurableObject` — the actual root cause of the whole 2026-08-18
  incident.** `workers/llm-dispatch-v2/src/index.js`'s `getCoordinator()` calls
  `env.LLM_SCHEDULER.getByName("global-v2")`, Cloudflare's named-Durable-Object RPC binding style,
  which requires the class itself to `extend DurableObject` (from `"cloudflare:workers"`) to
  support RPC calls at all. `LLMSchedulerDO` never did, from Phase 1's first deploy — every
  `enqueueBatch`/`pollBatch`/`resolveUnknownBatch` call failed with `TypeError: The receiving
  Durable Object does not support RPC, ...`, invisible to this repo's test suite because it
  constructs `new LLMSchedulerDO(...)` directly and calls its methods directly, bypassing the
  real binding/RPC layer entirely. None of the four fixes above could ever have mattered until a
  request reached a working RPC call, and none of them ever did. Fixed with a dynamic
  `import("cloudflare:workers")` (falling back to a plain class under the Node-based test suite,
  where that module doesn't exist) and a regression test guarding the `extends` clause. Full
  retrospective with guards for Phase 2–4 work in review/44's "Rollout incident retrospective
  (2026-08-18)".

- **Legacy agenda records with partial state can now be reset and rebuilt safely.** Added the
  dry-run-first `reset-agenda-chapter-state.yml` recovery workflow and
  `scripts/reset_agenda_chapter_state.py`, which targets only records missing
  `links["agenda_text_artifact_key"]`, preserves official provider links, clears stale derived
  agenda/chapter state, and pushes audio/chapter-owned blocks through the race-safe merge path.
  The repair and chapter lanes now share a CAS-backed R2 maintenance mutex, checked immediately
  before durable chapter pushes so a concurrent chapter run cannot restore reset state.
  `AgendaTextStage` now requires the artifact key for its accepted-document reuse fast path, so a
  missing pointer cannot permanently prevent chapter dispatch. This is a metadata repair only:
  it does not bump the agenda pipeline version or invalidate completed agenda documents globally.

- **`/remedy` command to re-run remediation on an issue that grew new rows.** `audit.yml`
  dispatches `remedy-unexpected-bodies.yml` automatically, but only on the run that *creates* a
  consolidated `unexpected-body` issue — not on a later run that adds or changes rows on one
  still open, so nothing kicks off remediation for those newer findings by itself. Commenting
  `/remedy` on that issue re-dispatches it. `remedy-commands.yml` follows `stale-commands.yml`'s
  shape exactly: the same `citypods.github_permissions` write-or-higher check (not the possibly
  stale `author_association` alone) via `scripts/remedy_commands.py`, which also confirms the
  commented-on issue actually carries the audit's own `unexpected-body` marker before dispatching
  — so `/remedy` on an unrelated issue, or from a non-collaborator, does nothing but post an
  explanation. No `pip install` needed for the check itself: `citypods/github_permissions.py`
  has zero third-party imports.

- **Automated remediation for `unexpected-body` audit findings.** The daily audit reports provider
  labels no feed selector covers; classifying one is a taxonomy call, and this wires an LLM into
  that step under a strict trust boundary. The response schema carries no path and no YAML — the
  model returns a feed slug, an action, and provider GUIDs, and every value is re-derived from the
  audit's own evidence before anything is written: the label must have been observed for that
  source, target slugs must be feeds on that same source, GUIDs must belong to episodes carrying
  the label, and a new slug must be well-formed and unused. Anything unverifiable is rejected with
  a reason and reported rather than applied, and the applier resolves slugs to paths through a map
  built by scanning `config/feeds`, so no write path originates from model output. Feed edits are
  line-level insertions (`citypods/feed_yaml_edit.py`) that preserve the hand-written comments a
  `safe_dump` round-trip would erase, each re-parsed and diffed before the write. Evidence is
  collected during the audit's existing fetch (`audit_feeds.py --unexpected-body-evidence`, reusing
  the new `collect_unexpected_bodies`), so there is no second provider fetch and no second
  definition of "unmatched". Applied changes are gated on config reload plus repo-wide Ruff lint,
  Ruff format, and the full `pytest -q`, reverting the tree on failure.

  Runs automatically: `audit.yml` dispatches `remedy-unexpected-bodies.yml` (its own
  `workflow_dispatch`, invoked via `gh workflow run` with `audit.yml`'s narrowly-scoped
  `actions: write`) the moment `reconcile()` *creates* a new consolidated `unexpected-body`
  issue — never on a later run that only updates an already-open one, so this fires once per
  fresh finding, not once per day it stays open. Deliberately not an `issues: opened` listener:
  that fires for any issue any GitHub user opens on this public repo with an attacker-controlled
  body, forcing the remedy workflow to re-verify the triggering issue's authorship and content
  before trusting it. Dispatching from `audit.yml`'s own job needs none of that — only something
  already holding `actions: write` on the repo can reach `workflow_dispatch` at all. Every
  terminal outcome (opened or reused PR, nothing to change, or verification failure) posts one
  comment back on the issue with the full classification and a link to the PR; re-runs over
  unchanged findings reuse the same digest-named branch and PR instead of erroring on a
  duplicate `gh pr create`. Still runnable manually from the Actions tab.

- **Direct LLM calls now route through the Cloudflare AI Gateway, and do so with the right URL.**
  A direct provider call is proxied through the gateway whenever it's enabled and configured, so
  runner-side requests land in the same analytics surface as the Worker's. The gateway is a
  transparent proxy, so this is an observability change, not a routing one — it is on by default,
  with `LLM_AI_GATEWAY=0` as the
  kill switch. Two things make it safe: the rewrite is scoped to the **direct** transport
  (`_provider_options(..., direct=…)`), leaving the `llm-dispatch` payload untouched — the Worker
  already applies its own gateway, and handing it an `api_base` would double-proxy the call; and
  each route's generated `ai_gateway_chat_path` now actually contributes its prefix to `api_base`.
  LiteLLM appends `/chat/completions` on its own, so a gateway `api_base` of
  `…/google-ai-studio` resolves to a 404 — Gemini's OpenAI-compat endpoint lives under
  `/v1beta/openai`, and Mistral's under `/v1`. The field was previously plumbed through
  `LLMRoute` and the compiled catalog but never read. Routing tests now assert the full request
  URL for every gateway provider rather than `api_base` alone, cover the kill switch and the
  unconfigured-gateway fallback, and pin that the dispatch payload carries neither `api_base` nor
  `cf-aig-authorization`. `AI_GATEWAY_AUTH_TOKEN` is wired into the four workflows that make
  direct provider calls, with a workflow contract test so a new one cannot silently miss it.

- **Resolve 7 unexpected meeting bodies from the feed-health audit (#1231).** The daily audit
  flagged seven provider labels no feed selector covered. Recurring series were unioned onto the
  owning feed's `body_any`: Addison's bare `Special Meeting` (35 rows) onto City Council, and Fort
  Worth's provider-duplicated `Audit and Finance Committee Audit and Finance Committee` (14 rows)
  onto the Audit Committee feed — the duplicated label matches by substring, so the single
  un-duplicated selector covers it. Pflugerville's bare `TIRZ` label (5 rows) got a dedicated
  `pflugerville-tx-tirz-board` feed. True one-offs were pinned by exact provider GUID under
  `body_includes`: Arlington's `Virtual Town Hall on Future Active Adult Center`, Dallas's
  `Purchasing Bids 7-23-2015` (alongside the existing `7-30-2015` row), Denton's `Joint Luncheon
  with Library Board` (Council is the only configured body of the pair), and Waco's `Texas Ranger
  Hall of Fame & Museum Advisory Board Meeting` — routed to the Boards and Commissions feed rather
  than City Council, since an advisory board is not a Council session.

- **Cross-lane `links` clobber silently dropped `agenda_text_artifact_key` (and any other
  `links` entry) on push.** `links` was the one derived field never added to `ARTIFACT_BLOCKS` —
  every other artifact (`agenda_text`, `tags`, `generated_agenda_candidates`, …) is protected
  during a scoped lane's push via `protected_blocks_for_lane`/`merge_preserving_foreign`, so a
  sibling lane's stale local snapshot can never regress it; `links` had no equivalent, so
  `chapter-agenda`/`chapter-locator`/`tag` (none of which write any `links` key, but which still
  merge the whole record for every source they touch) could push their own necessarily-stale
  `links` snapshot over a fresher key an interleaved `audio` run had just written moments earlier.
  Confirmed live via temporary diagnostic instrumentation (still on the PR branch pending
  production verification): an audio run's own post-push readback showed
  `links["agenda_text_artifact_key"]` gone again within seconds, specifically for the one source
  (Fort Worth, ~20 board feeds sharing one `source_key`) also touched by two other lanes' 15-minute
  crons — this is why `chapter_agenda`'s `missing-agenda-artifact` defer reason covered 100% of its
  pool despite `agenda_text` reporting the same episodes `accepted`.
  `merge_preserving_foreign` now merges `links` per-key, mirroring the identical pattern already
  used for `stage_completion`: start from remote, let a lane overwrite only the specific keys it
  actually owns (`_owned_link_keys` — audio owns everything except `transcript`; `transcribe`/
  `align` own only `transcript`; every other scoped lane owns nothing and may only add a key
  remote doesn't have yet), and never let an unscoped run drop a remote-only key it didn't touch.

- **`tag.yml` job timeout was cancelling `LLM topic tags` runs mid-batch.** The GH Actions job
  timeout (30m) sat just above the lane's internal wall-clock budget (`tag_run_time_budget_minutes`,
  20m), leaving almost no margin once source-prepare scraping and the graceful-stop tail were
  accounted for; two scheduled runs during the Aug-16 LLM dispatch incident were hard-cancelled by
  GitHub before the run's own budget ever got a chance to stop it cleanly, needlessly truncating a
  run's LLM dispatch submissions. `timeout-minutes` widened 30 → 180 and
  `tag_run_time_budget_minutes` 20 → 160 (site_config.yml), mirroring the margin pattern already
  used by `llm-deferred-sweep.yml`'s 240m job timeout.

- **LLM dispatch retry path R2 budget (Finding 1, audit of PR #1229).** `saveRetry` now accepts
  an optional `pendingMarkerDeletes` array; when provided by `dispatchBatch`, the old ready-marker
  DELETE is deferred into the end-of-batch `unmarkReadyBatch` call rather than fired immediately.
  This collapses the retry path from 9 R2 ops to 8 (matching the success and failure paths).
  `replaceReadyMarker` received the same `pendingDeletes` hook so the deferral is transparent to
  other callers.

- **LLM dispatch permanent-failure DELETE flood (Finding 2, audit of PR #1229).** When multiple
  heads in the ready lookahead window carry permanent failures (`no_configured_route`, `context_limit`,
  `credential_resolution_failed`), each `saveFailure` call in the candidate-prep loop previously
  issued an individual R2 DELETE for the stale marker, producing 3N ops for N failures. The
  `pendingMarkerDeletes` array is now declared before the prep loop, permanent-failure `saveFailure`
  calls push to it instead of deleting immediately, and a single `unmarkReadyBatch` flush fires in
  the early-exit path (or the existing end-of-batch flush fires when candidates were also dispatched).

- **LLM dispatch stagger sleep timing (Finding 3, audit of PR #1229).** The stagger delay for
  a second in-batch candidate was computed as `requests_available_at − now` before the CAS commit,
  then the full `delayMs` was slept *after* the commit. This meant CAS latency (~100–500 ms) was
  added to the intended inter-request gap rather than subtracted. The sleep now computes
  `remainingMs = max(0, dispatchAtMs − Date.now())` at the moment the sleep starts, so the request
  is dispatched at the absolute `dispatchAtMs` target regardless of CAS overhead. `dispatchAtMs`
  is destructured from the candidate item in the `upstreamTasks.map` closure to support this.

### Added

- **Staggered in-batch concurrency and coordinator consolidation in LLM dispatch.**
  `citypods-llm-dispatch-proxy` now supports admitting multiple requests for the same route or
  provider within a single scheduled batch (e.g. 2 Gemma-4 or 2 Mistral jobs per cron tick)
  via in-batch stagger pacing (`MAX_IN_BATCH_STAGGER_SECONDS`, default 20s). Admitted requests
  pre-load payloads into memory and compute pacing delays from RPM/TPM intervals, sleeping until
  the absolute `dispatchAtMs` target before opening upstream TCP connections. The cron lease and
  rate ledger are consolidated from `locks/cron.json` and `state/dispatch_budget.json` into a single
  object `state/dispatch_coordinator.json`, reducing R2 operations by 2 per scheduled dispatch
  invocation. Ready marker lookahead evaluates route capacity directly against metadata in V8 memory
  with zero R2 reads for deferred heads.

- **Cloudflare AI Gateway observability integration for LLM dispatch.** `citypods-llm-dispatch-proxy`
  now supports optional routing through Cloudflare AI Gateway, enabling time-series request/response
  charts, status code breakdown (200, 429, 400, 500), upstream error payload inspection, and CSV log
  export. Provider blocks in `config/provider_limits.yml` define `ai_gateway_slug` mappings (`google-ai-studio`,
  `mistral`, `groq`, `deepseek`, `openrouter`, and custom provider slugs). When `CLOUDFLARE_ACCOUNT_ID` is
  set (a one-time manual Worker secret, `wrangler secret put CLOUDFLARE_ACCOUNT_ID` — see
  `workers/llm-dispatch-proxy/README.md`) or `AI_GATEWAY_BASE_URL` is set, outbound calls route through the
  gateway; when unconfigured, calls default directly to provider endpoints with zero breaking changes.
  `.github/workflows/llm-dispatch-worker-deploy.yml`'s `accountId` input to `wrangler-action` only
  configures the deploy CLI — it does not expose `CLOUDFLARE_ACCOUNT_ID` to the deployed Worker, so an
  earlier revision of this change had the deploy workflow inject it via `wrangler-action`'s `secrets`/`env`
  inputs instead. That broke every subsequent deploy: `secrets`/`env` makes `wrangler-action` run `wrangler
  secret bulk` *before* deploying any code, and Cloudflare's secret-modification API rejects that call with
  error 10215 ("the latest version of your Worker isn't currently deployed") once this Worker's latest
  uploaded version and its currently-deployed version drift even slightly — permanently wedging the deploy
  at that step, since the plain `wrangler deploy` that would otherwise resolve the drift never gets to run.
  `CLOUDFLARE_ACCOUNT_ID` doesn't change, so it doesn't need re-uploading on every deploy: it's a one-time
  manual secret like every other credential this Worker uses. Separately, a live
  probe against the `citypods-dispatch` gateway found its "Authenticated Gateway" setting on, which
  rejects any proxied call lacking a `cf-aig-authorization` header with a non-retryable `401` — before
  this fix that would have turned "invisible in the dashboard" into "every dispatch fails outright" the
  moment `CLOUDFLARE_ACCOUNT_ID` started working. The Worker now attaches `cf-aig-authorization` from a
  new optional `AI_GATEWAY_AUTH_TOKEN` secret whenever a route is actually going through the gateway (see
  `workers/llm-dispatch-proxy/README.md`).

- **Pre-push lint verification script and explicit line-length guidance.** Added `.githooks/pre-push`
  and `scripts/pre-push.sh` to run `ruff check .`, `ruff format --check .`, and `pytest -q` before
  pushing. Updated `AGENTS.md` and `CONTRIBUTING.md` with explicit instructions on handling
  non-autofixable `E501` (line-too-long) violations so agents manually wrap long docstrings,
  comments, and literals prior to opening pull requests.

### Changed

- **The compact Worker route catalog was silently dropping `structured_output_schema_strip_keys`.**
  The catalog's fixed-position array format (`COMPACT_ROUTE_FIELDS` in `index.js`,
  `_WORKER_ROUTE_FIELDS` in `scripts/compile_llm_limits.py`) predates the Worker's structured-output
  schema relaxation and never listed that field. `routeFromCatalog` has no way to signal a missing
  field — it just reads as `undefined` — so every configured route (Gemini, Gemma, and any other
  route declaring strip keys) dispatched an *unstripped* schema against the real compiled catalog,
  while a hand-built test fixture using a full route object still passed. Both field lists now
  include it, kept in sync by a comment in each pointing at the other. Caught by a new test that
  exercises the actual compiled `dispatch_limits.json` rather than a fixture route object.

- **A no-candidate dispatch batch never persisted its ledger changes.** The guard compared
  `JSON.stringify(budget)` against a second stringify of the same object, so the strings always
  matched and the write could not fire — while still paying for two whole-ledger serializations on
  every no-capacity invocation. The write now fires when an abandoned reservation was reaped;
  minute/day window rollover is recomputed from the current time on every load and never needed
  persisting.

- **The LLM dispatch Worker now ships a compact startup catalog.** The generated Worker JSON removes
  the duplicate route list, unused direct structured-output metadata, and provider discovery data;
  fixed-position route records and numeric model indexes avoid repeating route property names and
  IDs in the bundle. Legacy selectors are folded into the model-alias map, while the richer route
  catalog used by Python remains unchanged.

- **LLM dispatch now batches R2 reservation cleanup.** A dispatch batch removes all of its route
  reservations with one conditional budget read/write cycle and overlaps that cleanup with the
  independent canonical result persistence. Existing `BATCH_CONCURRENCY` and `MAX_TOTAL_REQUESTS`
  controls and defaults are unchanged.

- **Pre-labeler dispatch now keys off its YAML-owned LLM schema version.**
  `tagging.prelabeler.llm_schema_version: "2"` is part of every pre-labeler recipe, batched
  durable-handle identity, and persisted candidate assessment. Existing version-1 assessments are
  therefore stale and the tag lane schedules fresh version-2 work gradually; it does not rewrite
  episode artifacts in place. The manual recovery action can dry-run or retire only the bounded,
  older Gemma `assessments` requests (retaining their R2 audit records), after which the deferred
  sweep clears their handles as terminal and the normal tag workflow creates the replacement jobs.

- **LLM dispatch Worker observability is now sampled at 100%.** All proxy invocations retain their
  Workers logs while the existing payload-redaction boundaries remain unchanged.

- **Resolved untracked meeting bodies and expanded feed coverage across Texas cities (#1165).**
  Addressed `unexpected-body` findings across 7 cities:
  - Added new feeds for `arlington-tx-economic-development-committee` (historical series), `waco-tx-plan-commission` (active bi-weekly meetings), and `waco-tx-boards-and-commissions-committee`.
  - Unified board aliases in `pflugerville-tx-equity-advisory-board` (`Equity Commission`, `Equity`).
  - Added one-off provider UID inclusions for date-embedded clerk typos and council special sessions in `dallas-tx-bid-purchasing` (`Purchasing Bids 7-30-2015`), `denton-tx-city-council` (`2nd Tuesday Session`), `addison-tx-city-council` (`TIRZ #1 Board Meeting`), `fort-worth-tx-city-council-worksession` & `fort-worth-tx-city-council` (`Budget Work Session Budget Work Session`), and `waco-tx-city-council` (`Budget & Audit Committee Meeting`, `Special City Council`).

- **Granicus source-cache downloads now reject truncated zero-exit responses.** The standard direct
  audio path still runs first; only a failed or locally short canonical archive fetch uses the
  authenticated Worker, where the runner assembles and byte-validates sequential ranges (with a
  verified full-GET fallback for origins that ignore `Range`). Pages, metadata, documents, and
  non-audio media retain the existing general Worker proxy behavior. This is transport validation
  only: no audio/spec pipeline version changed, no stored artifacts are invalidated, and no catalog
  backfill is required. The new `chunked-canary` Granicus probe compares the chunked bytes with a
  standard direct download when the runner permits it, otherwise with a non-ranged Worker download.

- **Topic-tag dispatch now versions its structured-output schema.** Bumping the dedicated tag LLM
  schema version invalidates old recipe/fingerprint identities, so reruns create fresh queue
  requests after a provider-compatibility schema change. Existing R2 request bodies are not
  rewritten or requeued automatically.

- **Oversized terminal LLM error bodies now retain bounded diagnostics.** The private R2 record keeps
  the first 8 KiB, observed byte count, and `truncated` marker instead of discarding the diagnostic
  entirely; retryable responses continue to avoid repeated body previews.

- **CodeRabbit automatic and incremental reviews are disabled by default.** Maintainers can request
  a review explicitly with `@coderabbitai review`, avoiding unsolicited free-tier review runs while
  preserving the repository's review configuration and guidance.

- **LLM dispatch logs now include bounded stage profiling.** Normal scheduled batch records expose
  wall-clock milliseconds for queue preparation, budget/ledger work, upstream fetch and response
  parsing, R2 persistence, reservation release, and total dispatch time. The profile stays out of
  provider-facing completion responses and contains no request or response content.

- **LLM provider diagnostics now retain bounded response shape and body previews.** Terminal private
  R2 failure records include the upstream content type, response byte length, bounded JSON field
  names, nested error path, and an 8 KiB body preview. Retryable responses retain the structural
  metadata without repeated body previews unless their retry budget is exhausted; Worker logs and
  client responses remain redacted.

- **LLM dispatch now preserves bounded provider diagnostics for non-2xx responses.** Private R2
  request records retain structured provider error code/status and a truncated JSON error message,
  while scheduled logs expose only request/route/status identifiers and never prompts, API keys, or
  raw provider bodies. This makes future Google/Gemma failures diagnosable without changing the
  asynchronous response contract.

- **LLM pricing is now effective-dated and YAML-driven.** `config/provider_limits.yml` can define
  input/output rates and UTC peak windows per physical route; the compiler carries those periods to
  both the Python scheduler and the dispatch Worker. DeepSeek V4 Flash and Pro include the August 16,
  2026 rate-card cutover. Cache-hit pricing is intentionally not modeled because its hit ratio is not
  predictable or controllable. Flexible deferred work waits for the route's next cheapest pricing
  window, while a deadline can authorize the currently active price. No batch protocol was added because
  DeepSeek does not provide a batch API. No LLM artifacts are invalidated and no backfill is required;
  this changes admission and cost accounting only.

- **Ready-marker routing metadata now travels with the R2 list result.** The dispatcher requests
  compact marker metadata during its bounded `ready/` listing and falls back to the marker body for
  legacy objects, eliminating up to 16 marker reads and JSON decodes per scheduled invocation.
  Reindex and failed-request recovery writes now populate the metadata; existing queue records and
  request payloads are unchanged.

- **Free-plan LLM dispatch now defaults to one request per scheduled run.** Production CPU
  telemetry rose above the 10 ms Cron Trigger allowance after the bounded dispatcher was increased
  to four concurrent requests; `BATCH_CONCURRENCY` and `MAX_TOTAL_REQUESTS` are back to `1` while
  the queue-index and multi-route selection behavior remain unchanged. This changes dispatch
  throughput only and does not alter stored requests, responses, or pipeline artifacts.

- **Provider-align now permits a roughly 4 GiB CTC section envelope.** The safe section limit is
  increased from five to ten minutes using the observed WhisperX allocation slope, and oversized
  sections produce a visible GitHub Actions warning before they are routed to full ASR.
  Provider-align version 7 reopens prior version-6 ineligible items for gradual recomputation;
  full-ASR artifacts are not invalidated.

- **The transcript recovery action can now requeue failed LLM dispatch records.** The new
  `requeue-failed-llm-dispatch` mode is dry-run by default, targets the Gemma 4 model prefix unless
  overridden, resets terminal request state with an R2 ETag guard, and restores the Worker’s
  compact ready marker. It uses the dedicated dispatch-bucket credentials and does not change
  unrelated failed models.

- **Groq’s Llama 3.3 route now uses JSON-object structured output.** The live endpoint accepts
  `response_format: {"type":"json_object"}` but rejects JSON Schema; the compiled route profile
  now reflects that capability.

- **LLM structured-output behavior now follows compiled capability profiles.** Provider and route
  YAML profiles select JSON Schema versus JSON-object mode, native versus Instructor handling,
  prompt-schema embedding, and provider-specific schema relaxation; direct and queued requests use
  the same materialized route capability instead of inferring behavior from model names. Google
  routes now strip the size/range keywords rejected by the live API, Gemma 4 26B uses the available
  `gemma-4-26b-a4b-it` identifier, and retired Gemini 2.5 routes are removed. No stored artifacts
  or pipeline versions change.

- **Queued Google structured-output dispatch now applies the compiled schema relaxation upstream.**
  The Worker previously forwarded the caller's full Pydantic JSON Schema despite carrying the
  route's `strip_schema_keys` profile, causing Gemma 4 requests to fail with Google's generic
  `400 INVALID_ARGUMENT`. Only the provider-bound copy is relaxed; the canonical R2 request keeps
  the original schema for local validation and schema-retry behavior. No pipeline version or
  stored catalog artifact changes; existing terminal failures can be requeued after deployment.

- **Provider-align workers now preserve bounded timing windows through the local backend.** The
  internal process previously dropped the provider's coarse served-time segments, causing
  WhisperX to feed an entire meeting into one CTC convolution and request roughly 40 GB for a
  1.7-hour recording. Timed segments now reach WhisperX on both worker paths; any remaining
  section over five minutes is rejected before inference so the item can follow the normal ASR
  route instead of exhausting runner memory. Provider-align version 6 reopens prior provider
  alignments for gradual recomputation; full-ASR artifacts are not invalidated. Per-file logs now
  report audio seconds, elapsed alignment seconds, and realtime throughput.

- **Conditional R2 coordination writes now retry transient backend errors.** CAS-backed active-lease
  index maintenance now uses the same bounded retry path as ordinary uploads, so a temporary R2
  `PutObject/InternalError` does not leave an index prune or update to a later sweep. No pipeline
  version, stored artifact, or backfill behavior changes.

- **LLM dispatch queue reindex now backs off on R2 throttling.** The one-time migration uses four
  concurrent object operations and retries transient R2 429/5xx responses with jittered exponential
  backoff, so a temporary bucket read-pressure response does not abort an otherwise healthy scan.

- **Provider-align workers now load the configured WhisperX CTC model.** The internal worker no
  longer passes the faster-whisper `large-v3-turbo` transcription model to WhisperX; alignment
  recipes and both worker backends use `asr_alignment_model` (`WAV2VEC2_ASR_BASE_960H`). The ASR
  workflow also skips faster-whisper cache/download steps for align runners. `provider-align`
  version 5 reopens all prior provider-align work for gradual recomputation; full-ASR artifacts are
  not invalidated.

- **Free-plan LLM dispatch cron now has a queue-depth-independent ready index and bounded parallel
  routing.** Pending R2 requests write date-ordered compact `ready/` markers, so a scheduled
  invocation inspects a fixed lookahead of 16 marker bodies and reads canonical prompts only for
  viable candidates instead of scanning and parsing up to 1,000 queue records. A provider/model at
  capacity no longer blocks a later eligible route, and up to four independently paced requests are
  dispatched concurrently (`BATCH_CONCURRENCY=4`, `MAX_TOTAL_REQUESTS=4`). Provider/account ledgers
  remain authoritative. The historical Worker reindex and exact-estimate endpoints are retired to
  prevent unbounded scans. Existing R2 pending requests require the one-time
  `scripts/reindex_llm_dispatch_queue.py` marker migration, available as a dry-run-first manual
  GitHub Action; canonical prompts/results are unchanged, and no Citypods pipeline version or
  artifact backfill is involved.

- **Durable state restores now retry B2 ETag races.** `s3transfer`'s protective `If-Match` check can
  observe an object changing between its metadata request and ranged download; that specific
  download failure is now treated as transient and retried with a fresh ETag. No pipeline version,
  stored artifact, or backfill behavior changes.

- **Known-text provider alignment now uses WhisperX with a separate artifact lane.** Untimed Swagit
  and similar provider documents are cleaned of bracketed source-time markers, remapped to served
  time, and aligned with the configurable `WAV2VEC2_ASR_BASE_960H` model. The 90% gate is measured
  before interpolation; below-gate candidates are marked ineligible and deferred to full
  `large-v3-turbo` ASR on a later pass. Provider-aligned VTT/word sidecars no longer share full-ASR
  keys, and the existing H15 provider-align/asr-challenger evaluation records now measure the new
  output with the independent CTC judge. `provider-align` version 4 causes existing provider
  alignments to be reprocessed gradually; full-ASR artifacts are not invalidated by this change.
  Terminal work leases now carry the provider-align recipe version and reopen automatically on a
  later provider-align version, so the promised gradual backfill is not blocked by an earlier
  stable-ts success or failure; active unexpired claims remain protected.

- **Topic tagging lane now optimizes candidate scheduling and removes dispatch deadlines.** In the
  dedicated `tag` lane (`enrich --lane tag`, `tag.yml`), `_run_enrich_global_queue` pre-filters candidate
  episodes in memory so the thread pool only evaluates items that genuinely need rules derivation or LLM
  tagging, while preserving the full retained episode list for append-only records persistence. Tag LLM
  dispatches are submitted without an artificial wall-clock deadline (`deadline_at=None`), eliminating
  runner-side sleep pacing and ensuring queued jobs do not timeout while waiting on the Cloudflare Worker.
  A configurable per-run dispatch cap (`max_dispatches_per_run: 2000`) prevents worker queue flooding,
  and the tag workflow budget is reduced to 20 minutes (30-minute job timeout). This changes only runner
  orchestration and scheduling: no stored artifacts are invalidated, and no catalog backfill is required.

- **Swagit plain-text transcripts now use coarse constrained alignment when possible.** Standalone
  ``[HH:MM:SS]`` anchors are parsed into monotonic source-time windows, structural bracket labels
  are excluded from the alignment text, and the windows are remapped to served time before
  stable-ts ``align_words()`` runs. Files with too few, invalid, or unmappable anchors retain the
  full-alignment fallback. ``PROVIDER_ALIGN_PIPELINE_VERSION`` is bumped from 2 to 3; existing
  TXT provider-align artifacts without the new recipe marker are re-evaluated gradually, while
  existing VTT/SRT provider-align artifacts are not invalidated.

- **Swagit transcript discovery now fills the provider-link gap.** For Swagit episodes whose video
  page does not advertise a transcript, the transcript lane derives and probes
  `/videos/{id}/transcript`, stores non-empty VTT/SRT/TXT responses in the provider registry, and
  attaches the discovered link to the episode. Probe state is persisted: available endpoints are
  rechecked after 30 days, confirmed misses use 7-day-to-90-day exponential backoff, transient
  failures use 1-day-to-7-day backoff, and no more than 500 Swagit transcript requests are made per
  source per run. This is metadata/provider-source backfill only; no ASR or provider-align pipeline
  version changed and no stored transcript artifacts are invalidated.

- **Hosted-audio ASR downloads now retry HTTP 429 responses with a capped `Retry-After` delay.**
  The scheduled ASR matrix is also reduced to three transcribe workers and two provider-align
  workers to lower concurrent CDN pressure. This changes transport behavior and worker capacity
  only; no ASR or provider-align pipeline version changed, and no stored artifacts are invalidated
  or backfilled. Exhausted 429 attempts now defer rather than terminally wedge a lease; reconcile
  covers all transcript work classes, and an explicit class-scoped recovery command reopens failed
  leases left by earlier incidents. The manual Transcript Recovery workflow exposes that command
  with the same B2/R2 credentials used by production Actions.

- **Feed-health stale alerts now allow five median cadence intervals with a 45-day floor.**
  This replaces the previous 3×/30-day rule, reducing alerts during ordinary multi-week recesses
  while still flagging prolonged outages. It changes audit classification only; no catalog
  artifacts, pipeline versions, or backfill behavior are changed.

- **Provider transcript alignment now preserves word-boundary provenance.** Provider endpoints are
  probed for every discovered episode. A VTT with inline word timestamps is served as
  `provider-native`; cue-only VTT/SRT/TXT is aligned with stable-ts and served as
  `provider-aligned`; episodes without provider text use fresh ASR. Active records and the H15
  report now distinguish provider text/provider timing, provider text/computed timing, and ASR.
  H15 routing is source/body policy rather than an episode-level publication gate, so a changed
  route dynamically changes the served transcript. `PROVIDER_ALIGN_PIPELINE_VERSION` was bumped
  from 1 to 2; existing provider-align artifacts are re-evaluated/adopted under the new semantics,
  while ASR artifacts are not invalidated. Provider-selected episodes then enter a separate
  `transcript-asr-comparison` queue only after the ordinary ASR queue drains; it retains full ASR
  artifacts for H15 without replacing the served provider route.
- **Equivalent provider model selectors now share canonical logical keys.** The limits compiler
  emits a `model_aliases` map, coalesces selector-only duplicates for one physical provider/account
  quota bucket, and normalizes route entries before generating the Python and Worker
  catalogs. DeepSeek V4 Flash 0731 aliases now share one logical candidate pool across DeepSeek,
  SiliconFlow, and OpenCode; the equivalent OpenRouter/Kilo/OpenCode Nemotron free routes are
  likewise unified. Physical `route_id` entries remain separate, so provider/account quotas and ledger
  reservations are not merged. Existing provider-qualified selectors remain accepted through the
  alias map; no stored LLM result or pipeline artifact is invalidated, and no backfill is required.

- **Topic tagging is now pinned to Gemini 3.1 Flash Lite only.** Gemini 3.5 Flash Lite remains
  reserved for production chapter locating, preserving its independent free-tier capacity for the
  long-context locator workload. This changes the tag route allowlist only; tag prompts, recipe
  hashes, visibility calibration, and stored artifacts are unchanged, so no pipeline-version bump
  or catalog backfill is required.

- **Topic tagging now uses the asynchronous LLM dispatch Worker.** The tag workflow enqueues Gemini
  requests instead of holding a GitHub Actions runner while waiting for local quota windows; the
  Worker owns provider credentials, pacing, retries, and completion, and the deferred sweep makes
  results available to a later tag run. This is a transport/configuration change only: prompts,
  recipe hashes, tag visibility gates, and stored artifacts are unchanged, so no pipeline-version
  bump or catalog backfill is required. Existing direct deferred records remain compatible with the
  sweep.

- **LLM TPM admission now models average throughput instead of a hard one-minute request ceiling.**
  The Python CAS ledger and LLM dispatch Worker admit requests larger than one minute's declared
  TPM and persist an oversized-request cooldown proportional to `tokens / TPM`; ordinary smaller
  requests retain their normal token-rate burst. Rollover-only RPM/RPD/token bookkeeping is now
  persisted even when selection finds no route, so quota state does not remain on an old day key.
  This changes only ephemeral coordination state (`state/llm_budget.json` and the dispatch Worker
  budget); no durable catalog artifact is invalidated or backfilled.

- **External GPU-worker memory and billing telemetry now match the deployed resource model.** Modal
  settlement uses `Workspace.from_context().billing.report()` instead of the deprecated billing
  helper, with an explicit fallback when the report cannot be queried or has no matching function
  call. Modal/Beam workers sample process RSS once per second around claims, including the final
  sample before settlement, while Beam's scheduled and canary entrypoints now request 1 CPU and 4 GiB
  RAM. Beam's configured runtime rate is correspondingly updated to include GPU, CPU, and RAM pricing
  (`$0.0002672/s`). This is an operational admission/telemetry change only: no pipeline version was
  bumped, existing artifacts were not invalidated, and no backfill is required.

- **LLM RPM limits now pace submissions continuously.** Route-level RPM values and provider-level
  RPM values are translated into persisted `requests_available_at` schedules instead of burstable
  wall-clock-minute counters. Mistral is configured at a shared provider limit of 60 RPM (one
  submission per second) across all models and accounts. This changes only ephemeral coordination
  state (`state/llm_budget.json` and the dispatch Worker budget); no durable catalog artifact is
  invalidated or backfilled.

- **Dallas City Council feed now includes special-called full-council sessions** (GH#1121). A
  source may now declare `body_any` for explicit alternative provider labels; the shared selector
  is applied consistently by feed rendering, audits, reports, build validation, and search. The
  Dallas feed keeps `City Council Agenda Meetings` as its primary label and adds
  `Special Called City Council Meeting`, while continuing to exclude `Council Briefing` and
  committee bodies. This changes feed membership only: existing audio/transcript artifacts and
  stable episode UIDs are reused, with no pipeline-version bump or forced artifact backfill.

- **Addison City Council feed now includes Swagit's recurring `Work Session` and `Work Session and
  Regular Meeting` labels.** These rows were previously excluded by the `City Council` selector,
  causing the feed to appear stale despite recent council recordings. This changes feed membership
  only: newly matching rows enter normal discovery/materialization, with no pipeline-version bump or
  global artifact invalidation.

- **One-off body naming drift now has an exact exception path and audit coverage.** A feed may use
  `source.body_includes` for provider-GUID-specific rows without permanently broadening its body
  selector. Feed-health audits suppress historical excluded labels, flag recurrence of a known
  one-off label with its prior inclusion GUID, and flag newly observed excluded labels so city
  configurations can stay current. Fort Worth's single `Work Session` recording is covered this
  way (GH#1005); no pipeline-version bump or artifact backfill is required.

### Added

- **Durable resumable-LLM dispatch queue recovery.** Topic tagger/pre-labeler, production chapter
  agenda extraction/location, and the persisted R5 benchmark/tournament evaluator now enter the
  Cloudflare Worker queue without consuming the runner-side provider-quota ledger or inheriting a
  producer-run submit deadline. The deferred sweep upgrades their legacy pre-dispatch handles to
  the same queue-only path rather than retrying them directly through LiteLLM. City onboarding
  discovery remains explicitly direct because its caller must act on the response in that pass.
  The Worker now maintains a pending-only R2 index so retained terminal request history cannot hide
  ready work behind its bounded scan; authenticated `POST /v1/queue/reindex` repairs pre-index
  queue entries after the rollout. No public tag output or calibration policy changes; existing B2
  deferred handles and R2 queue records are retained and re-enqueued/reindexed in place.
  The Worker request cap is now 8 MiB (up from 512 KiB). Chapter tagging uses deterministic
  token-and-byte-bounded batches under a 7 MiB producer guard, excludes episode-wide unmapped
  backup packets, and records per-batch context telemetry; a single oversized chapter remains a
  distinct deferred condition rather than being silently truncated. `TAG_PROMPT_VERSION` is bumped
  to `3`, so existing LLM tag candidates are gradually re-run through the new chapter-only recipe;
  deterministic candidates, prior ledger evidence, and visible output remain available until each
  replacement completes.
  Each physical provider route now compiles separate input and output context limits from
  `config/provider_limits.yml`; queue and direct selection compare the two request estimates before
  quota admission, so a batch fitting only a larger allowed route cannot be sent to a smaller route.
  Terminal Worker failures now clear their unusable deferred handle and retain one bounded per-recipe
  failure audit record, tolerating up to three terminal failures in total before pausing that unchanged
  recipe for investigation. A locally detected malformed structured reply instead gets one immediate
  schema-correction clone through the Worker; a second malformed reply exhausts that recipe. Transient
  dispatch/transport failures remain pending for Worker-owned retry; no existing public tags are invalidated.

- **R5 unified tag calibration and evaluator overlay.** ([`review/42`](review/42-unified-tag-calibration-and-evaluator-overlay.md))
  Deterministic rule matches and chapter-only LLM candidates now share the existing persisted candidate
  ledger. The tagger keeps its 12-review/90% admission gate; an independent Gemma 4 31B pre-labeler runs
  in shadow mode and can qualify at 50 reviewed examples with 95% precision for likely-correct and
  likely-incorrect decisions, suppressing display without deleting evidence. Weekly review defaults to 80
  stratified candidates and reports distance to both gates. Stored candidates are re-projected after policy
  changes; the TagsStage version bump backfills the ledger/projection, retains superseded rows as hidden
  historical evidence, and lazily migrates usable chapters without a blanket catalog recall.
  Added the manual shadow benchmark workflow (`r5-benchmark.yml`) and separate
  `r5_tag_benchmark.json` artifact for 200–300 frozen chapters, human ground-truth labels, model
  disagreement, per-source pre-labeler metrics, evidence fidelity, and call/quota telemetry; an
  explicit maintainer approval is required before a route recommendation is eligible, and it cannot
  modify public tags or calibration state.

- **Multi-Provider Cloudflare Worker Dispatch Proxy & Per-Route Ledger.** ([`review/41`](review/41-multi-provider-llm-dispatch.md))
  Extended `workers/llm-dispatch-proxy/` and the Python compute layer to route Gemini/Mistral/DeepSeek/
  OpenRouter through one Worker with real multi-account API key rotation, replacing R10's original
  single-Mistral design. An initial pass of this work shipped with several bugs (a credential-disclosure
  risk, a double-reservation bug, and a silent default that routed Gemini through the Worker instead of
  calling it directly, breaking city discovery's synchronous design) — all fixed in this same change; see
  review/41 §2 for the full account and §3 for the corrected design:
  - `config/provider_limits.yml` (replacing `config/mistral_model_limits.yml`) gives every provider its
    own `api_base`/`chat_path`/accounts, compiled by `scripts/compile_llm_limits.py` into
    `workers/llm-dispatch-proxy/src/dispatch_limits.json`. The default compile is pure YAML→JSON, no
    network call; a provider's live model/pricing discovery endpoint (OpenRouter today) is fetched only
    via an explicit, maintainer-run `--discover` flag, never from the deploy workflow.
  - `workers/llm-dispatch-proxy/src/index.js` gained a per-route/per-account R2 ledger
    (`state/dispatch_budget.json`) that actually enforces each route's compiled `rpm`/`rpd`/`tpm` and
    rotates onto a sibling account once one is exhausted, a `GET /v1/queue/estimate` endpoint, an
    owner-tokened cron lease, and an upstream fetch timeout sized under the lease duration.
  - `LLMRequestPolicy` gained `allow_paid`, `allow_batch` (plumbed through, currently inert — no provider
    batch endpoint exists yet), `submit_next`, `deadline_at`, `require_direct`, and
    `allow_dispatch_overflow` (a dual-transport route like Gemini only dispatches over the Worker on this
    explicit opt-in; it otherwise always goes direct).
  - Refactored `mistral/mistral-large-latest` alias to canonical `mistral/mistral-large-2512`. **Backfill:**
    no durable artifact is invalidated — only ephemeral coordination-state entries
    (`state/llm_budget.json` inflight rows, `state/llm_deferred/*.json`) keyed on the old model string
    become unreachable post-deploy, which is already documented as loss-tolerant (review/33 §10.4/§10.6).

- **Multi-provider dispatch follow-up corrections** (same PR, review pass):
  - Worker `routeAvailable` now supports paid routes declaring only `concurrency` and enforces
    their `inflight` slots; concurrency reservations are released with CAS after each task.
  - `delete_dispatched_ref` now normalises path-style refs (`/v1/requests/chatcmpl-…`) and full URLs,
    not just bare `chatcmpl-…` IDs — handles store the `location` header, which is always a path.
  - Worker CAS-retry loop re-checks `routeAvailable` against the freshly loaded ledger before
    reserving, preventing oversubscription after a concurrent write.
  - Idempotency collision check now compares policy fields (`allow_paid`, `deadline_at`, …) alongside
    the chat payload, catching policy-only mismatches that were previously silent.
  - `reconcile` releases the inflight reservation when a handle's model has been removed from `ROUTES`,
    instead of silently leaking quota until the ledger entry ages out.
  - `select_and_reserve` guards against returning a `None` transport when reusing an in-flight
    reservation whose dispatch transport has been removed from the backend config.
  - Deploy workflow gains a `dispatch_limits.json` drift check to catch uncommitted recompilations.

- **Direct provider catalog and bounded dispatch execution.** The provider-limits compiler now emits
  the Python LiteLLM route catalog as well as the Worker catalog: all 52 physical account routes are
  deduplicated into 38 logical models, each with direct and dispatch transports, direct LiteLLM
  selector/base/key metadata, and a physical `route_id`. Python and the Worker use the same
  versioned `routes[route_id]` ledger shape, including optional cost and `inflight` fields, so a
  future shared R2/B2 CAS ledger does not require a format migration. The Worker now renews its cron
  lease with CAS, computes an effective run deadline with a 20-second finalization reserve, prioritizes fast
  requests while reserving a first-batch long-lane slot, bounds long-context requests to the long lane, reaps expired reservations, retains all
  sibling task outcomes with `Promise.allSettled`, and sanitizes upstream error details. **Backfill:**
  no catalog/artifact invalidation; existing ephemeral ledgers with logical keys remain readable,
  while new reservations use physical route IDs.
  Operators configure the lane/run bounds with `FAST_UPSTREAM_TIMEOUT_SECONDS`,
  `UPSTREAM_TIMEOUT_SECONDS`, `FINALIZATION_RESERVE_SECONDS`, `MAX_EXECUTION_SECONDS`,
  `BATCH_CONCURRENCY`, and `MAX_TOTAL_REQUESTS`; the Worker emits `deadline_guard` when queued
  work cannot safely fit. See the Worker README's [Scheduling lanes](workers/llm-dispatch-proxy/README.md#scheduling-lanes).

### Fixed

- **H15/R5 ingest workflows could double-comment or leave a persisted decision unconfirmed on retry.**
  `asr-quality-ingest.yml` and `llm-tag-review-ingest.yml` each persist a review decision, then separately `gh issue comment` and `gh issue close` the source issue. A GitHub API failure between those steps left a durable decision recorded with no confirmation posted, and a retry re-ran the comment/close pair unconditionally — double-posting the comment if it had actually succeeded before the close call failed. The persist step was already safe to re-run (`record_review()` / `ingest_review_decision()` overwrite by candidate/sample identity, not append), so the fix is confined to the comment/close step: check existing comments for a stable `<!-- h15-ingest:N -->` / `<!-- llm-ingest:N -->` marker before commenting, and check the issue's current state before closing, mirroring the find-or-update comment pattern already used in `dep-bump-smoke.yml`.

- **Ingest workflows failed on scheduled runs and unreviewed issues.**
  The `asr-quality-ingest.yml` and `llm-tag-review-ingest.yml` workflows unconditionally ran `gh issue comment` and `gh issue close` inside a subshell with error trapping. When processing unreviewed open issues on scheduled fallback sweeps, `parse_issue_decision` and `parse_review` raised `ValueError`, causing subshells to fail with exit code 1, which marked `failed=1` and failed the entire scheduled workflow run in GitHub Actions.
  Fixed by:
  - Returning `{"stored": false, "reason": "no_decision_checked"}` with exit code 0 from `citypods transcript-quality ingest-review` and `citypods llm-evaluation ingest` when no decision checkbox is selected.
  - Adding `"stored": true` to `ingest_review_decision` results in `transcript_quality.py`.
  - Guarding `gh issue comment` and `gh issue close` behind `if jq -e '.stored == true' ingest.json` in both ingest workflows so unreviewed open issues are cleanly skipped without failing CI.

  The `llm-tag-review-ingest.yml` workflow was configured to ingest all open calibration issues on its scheduled run, but if triggered manually (`workflow_dispatch`) without an explicit issue number, it skipped the ingest block entirely instead of falling back to the same open-issue sweep. It now performs the full open-issue sweep on manual runs when no issue number is provided.

- **Calibration ingest job stuck per-issue due to full state snapshot sync.**
  `llm_tag_review.py` `ingest()` (and `package()`) called `push_state()` with no scope, causing a full upload of the entire state snapshot after recording each single review decision. Additionally, `ingest()` called `pull_state()` with no scope, downloading all episode records for all cities despite only needing `llm_evaluation.json`. `tournament.py` had the same bug — it called `push_state()` unscoped inside the per-episode loop (one full catalog upload per episode processed) and again at the end.

  Fixed by:
  - Adding `only_paths` support to `pull_state()` (mirroring `push_state()`'s existing API), so callers can fetch a single file instead of the full snapshot.
  - Scoping `ingest()`'s `pull_state()` call to `only_paths=[config.state_path]` (i.e. just `llm_evaluation.json`).
  - Scoping `ingest()`, `package()`, and both `tournament.py` `push_state()` calls to `only_paths=[<state file>]`.
  - Redirecting `pull_state` and `push_state` logging to `stderr` in `ingest()` (and `package()`) so each stage (pull, parse, push) is visible in Actions logs without polluting `stdout` (which is redirected to `ingest.json` and parsed as JSON by `jq`).

- **Tag calibration ingest failed when marking checkboxes on the digest issue.**
  The `llm-tag-review-ingest.yml` workflow was missing a title check for the `issues` (edited) trigger. When a maintainer checked a progress-tracking checkbox on the parent digest issue (`R5 LLM tag calibration digest`), the workflow attempted to parse it as a review decision, failing with `ValueError` and exiting without commenting or closing anything. Added a `grep -q '^R5 LLM tag sample '` check to the `issues` event branch so the workflow only processes edits to the child issues where the actual review decisions live.

- **Provider chapter starts inside removed silence now snap to the next kept served boundary.**
  This preserves markers for the next agenda item after a removed recess/silence span while still
  dropping markers with no later kept audio. Chapter/tag source-index alignment and remap regression
  coverage were updated; canonical provider chapter records remain unchanged.

- **ASR runs failing intermittently from two unrelated causes, mixed together in CI's "failure" verdict.**
  Auditing recent `asr.yml` runs (workflow history + job logs, not just code review) showed the
  reconcile-step `NotImplementedError: backend 'b2' is not cas_capable` crash was already fixed
  (see the `work-leases-index/` routing entry below) but two other causes were still live and
  distinct from it and from each other:
  - **Hosted-audio download connection drops.** `ChunkedEncodingError`/`IncompleteRead` while
    streaming the multi-hundred-MB audio file from B2/R2 killed the claim with zero retries —
    `_download_audio_file()` (`citypods/stages.py`) did a single `requests` GET with no
    retry around the `iter_content()` read loop. Now retries up to 4 attempts with exponential
    backoff (2s/4s/8s) on `ChunkedEncodingError`/`ConnectionError`, re-downloading the whole file
    from scratch each attempt. The stream is also capped at 1 GiB per attempt
    (`HostedAudioTooLargeError`, not retried) — hosted audio is our own ≤96 kbps mono AAC encode,
    so a legitimate file is well under that, and the cap bounds disk use if a response is
    malformed or hangs open across the retry attempts.
  - **Media-decode quarantine silently skipped on the GitHub Actions/local-subprocess ASR path.**
    `_is_deterministic_media_decode_error()` (`citypods/compute/external_worker.py`) is supposed to
    quarantine a recording whose audio can't be decoded (`IndexError: tuple index out of range`,
    etc.) instead of leaving it to fail and re-fail every run. The killable local-subprocess ASR
    backend (`ProcessLocalBackend.run_inference`, `citypods/compute/local_process.py`) re-raises
    worker-side exceptions as a plain `RuntimeError` whose message embeds the original type name
    (`"local inference worker IndexError: tuple index out of range"`), which the classifier's
    `isinstance(exc, IndexError)`/`type(exc).__name__` checks never matched — so on-runner decode
    failures kept hitting the generic failure path (and CI's exit code 1) forever instead of being
    quarantined. Added `LocalInferenceWorkerError`, which preserves the worker's original exception
    name/message as attributes, and taught the classifier to unwrap it.

  Both were confirmed against real failed runs (workflow IDs 226/221/214 for the download drops,
  227/213 for the decode errors) rather than reproduced synthetically. Neither one actually failed
  the whole batch — GitHub Actions marks a job `failure` on exit code 1 even when e.g. 7 of 8
  claimed episodes in that worker's batch succeeded — but both are worth fixing so a transient
  network blip or an already-known-bad recording stop consuming a "failed" run and, in the decode
  case, stop re-attempting a recording that can never succeed until its audio changes.

- **`LLM Tag Calibration Ingest` / `ASR Quality Ingest` failed on every run, silently.** Both
  workflows' `resolve`/`finalize` jobs passed `token: ""` to `actions/checkout@v6` intending an
  anonymous, no-token sparse checkout; the pinned checkout version's bundled code calls
  `core.getInput('token', { required: true })` unconditionally, and `@actions/core`'s `getInput`
  treats an explicitly empty string the same as "not supplied" regardless of the action.yml
  schema's default — so the checkout step threw `Input required and not supplied: token` on every
  invocation, before the `ingest` job's own `set +e` failure-tolerance even ran. Every reviewer
  checkbox on an `R5 LLM tag sample …` / `H15 sample …` issue this week was therefore never
  ingested, regardless of how it was filled in. Fixed by dropping `token: ""` and letting checkout
  default to `github.token`, already scoped down to `issues: read`/`issues: write` by each job's
  own `permissions:` block, with `persist-credentials: false` unchanged.

- **`zoning-reform` fired on individual-property rezoning cases instead of code-wide zoning
  reform** (confirmed on real open calibration issues: GH #1057/#1062/#1072/#1076 — "PUBLIC
  HEARING FOR ZONING CASES," individual PD/SUP/replat/variance items). Split into `zoning-reform`
  (citywide/district-wide text amendments, code rewrites) and a new `rezoning` tag (individual
  parcel rezonings, planned-development cases, specific/special use permits, replats, variances),
  each with a description that explicitly cross-references the other to disambiguate them for the
  LLM path. `config/taxonomy.yml` bumped to `version: 2`.

- **`neighborhood-engagement` fired on standard, every-meeting hearing sign-up boilerplate**
  (confirmed on real GH #1068 — a phone-number sign-up instruction, not an engagement
  opportunity). Tightened the tag's description (the LLM path's only signal — it never sees the
  keyword lists) to explicitly exclude recurring procedural notices, removed the overly generic
  `public meeting` keyword from the rule path, and added a small defense-in-depth exclude list of
  common hearing-procedure phrases. The load-bearing fix is structural, not keyword-based — see
  the agenda-text-preamble-stripping entry below.

### Added

- **Source-grounded agenda chapter research contracts.** Agenda extraction now preserves immutable
  source evidence and identifier references, with pure timed-transcript locator request contracts
  and offline validation tests. These contracts are not wired into episode materialization yet.
- **Reusable chapter-locator research toolkit.** The repository now contains read-only cohort
  builders, retrieval/scorer evaluators, packet runners, and localhost adjudication tools under
  `scripts/research/agenda_chapters/`, isolated behind the offline `chapter-research` dependency
  profile. The tools never pass provider labels to models and never mutate episode records.

- **Audio existence checks now use persisted trust with a bounded audit backstop** ([GH#1024](https://github.com/BashfulBits/city-meeting-podcasts/issues/1024), child of [GH#1012](https://github.com/BashfulBits/city-meeting-podcasts/issues/1012)). Successful audio reuse, credit, and upload paths persist the immutable key/spec verification marker, which is also invalidated by a storage-backend generation/epoch change (e.g. bucket replacement or restore), not just a key/spec mismatch. Matching trusted pointers skip routine storage probes; small dirty sets use direct existence checks and larger batches escalate to the existing single-prefix cache. A daily rotating audit sweeps every trusted pointer in one of 32 stable hash-based partitions (concurrent HEAD checks, no per-run item cap), so the whole catalog gets a full sweep monthly regardless of size; a wall-clock budget bounds run time instead, skipping (not failing) remaining sources once spent, and clears missing audio pointers and the Audio completion marker so the normal lane rebuilds them. Legacy, changed, and repaired pointers remain fail-closed. No audio pipeline-version bump or encoded-byte backfill is required.
- **Body-aware three-tier retention and gradual archive backfill** ([review/39](review/39-body-aware-tiered-retention.md)). All feeds now inherit 500 RSS-visible episodes per body, retain hosted audio and every artifact through 2,000 per body, and retain metadata plus non-audio artifacts through 10,000 per body. The shared source record store contains the union of body windows, preventing active boards from evicting quieter ones; audio is removed only from the metadata-only tier and reclaimed through normal orphan GC. Feed-visible work is prioritized before bounded 501–2,000 backfill under the existing wall-clock budget. No pipeline-version bump or forced re-encode is introduced; pre-existing artifacts remain valid and the deeper cohort fills gradually.
- **Agenda backup/attachment document text is now used for tagging, and its discovery no longer
  depends on English keyword matching.** Backup documents were already fetched and text-extracted
  (`AgendaTextStage`) but silently unused by both the rule and LLM taggers; `episode_tag_inputs()`
  now folds this text in. Getting there required generalizing the backup-document pipeline itself,
  validated against real, currently-live agendas from two independent platforms (Legistar,
  Granicus) fetched during investigation, not synthetic fixtures:
  - Discovery no longer requires an English keyword (`agenda`/`packet`/`backup`/`attachment`/
    `supporting`) in a link's label or URL — a real gap, since a different city's agenda platform
    may label these links entirely differently, or not with words at all (confirmed on Legistar's
    bare "File #" links).
  - New content-based chapter/item attribution (`attribute_links_by_content`,
    `citypods/agenda_text.py`) matches a backup document to its agenda item via an embedded case
    identifier or the item's title — confirmed live on both a real Granicus agenda (backup
    filenames embed the case number, e.g. `PD20-25`) and a real Legistar attachment page (the
    per-item detail page repeats the file number and title verbatim). Replaces
    `attribute_links_to_chapters`'s page-position-proportional guess as the primary mechanism
    (kept as a documented fallback) — that function and `extract_backup_item()` were designed in
    [review/29](review/29-agenda-text-extraction.md) §6a but had zero call sites until now.
  - A bounded second hop (one extra fetch per originally-discovered link) follows a linked page
    when its own fetched content confirms — by the same content-match, not a page-shape guess tied
    to any one provider — that it's an item's own detail/attachment-enumeration page (the real
    shape of Legistar's `MeetingDetail.aspx` → `LegislationDetail.aspx` → Attachments chain).
  - Meeting-notice/hearing-procedure boilerplate that precedes an agenda's first resolved chapter
    title is now excluded from tagging input entirely, at both the rule and LLM path
    (`resolve_chapter_spans`/`_strip_preamble`, `citypods/tags.py`) — validated directly against
    the real document behind the GH #1068 false positive above, not a synthetic approximation.
  - The material sent to the tagging LLM is no longer truncated to a small fixed character count;
    a pre-flight check (`llm_tag_suggestions()`) instead compares the real estimated token count
    against half of every allowed `tpm`-capped route's budget (accounting for the structured-call
    worst-case double-attempt reservation, `citypods/compute/llm.py`) and only distinctly flags/
    defers the rare payload that could never fit any window at all — an ordinary "fits, but not
    this minute" case is already handled correctly by the existing token-aware reservation ledger
    (`citypods/compute/llm_budget.py`), which was previously undermined by an unrelated fixed
    truncation. If this new signal fires only occasionally in production, the intended next step
    is routing those calls to a route with no `tpm` cap (Mistral, DeepSeek); if it fires
    frequently, truncation is the more appropriate fix — neither is implemented yet, this just
    makes the decision measurable.
  - `TAGGER_VERSION` bumped `"1"` → `"2"` so already-tagged episodes reprocess under the new logic.

- **ASR transcript-record commits are now batched per source, not pushed once per episode**
  ([GH#1019](https://github.com/BashfulBits/city-meeting-podcasts/issues/1019), child of
  [GH#1012](https://github.com/BashfulBits/city-meeting-podcasts/issues/1012)). Every successful
  transcript previously called `push_records_merged()` — a whole-source fetch+merge+put of
  `sources/<src>/episodes.json` — immediately; on the largest inspected source (~5,480 records) 59
  of one run's 93 successes each paid that full-file round-trip for a single uid's delta.
  `ExternalTranscribeWorker` (shared by external Modal/Beam and internal ASR workers) now queues a
  successful commit into an in-memory per-run batch and flushes one `owned_uids`-scoped
  `push_records_merged()` call per 5 queued records, 1800 seconds, or end of run — whichever comes
  first — cutting the number of whole-source round-trips from one per episode to roughly one per
  batch. (The age bound shipped at 120s first; raised to 1800s after finding every backend's own
  `min_runtime_seconds` floor — 180–240s, `config/site_config.yml` — already exceeded 120s, which
  had capped real-world batches at ~2 instead of 5 regardless of the item-count bound. A regression
  test now locks in a realistic per-item gap across a full batch.) Lease liveness needed no new
  keepalive thread: `lease_ttl_seconds` (6–20h) already dwarfs the batch window given the existing
  per-item renewal thread's minutes-fresh refresh at queue time. A failed flush remains queued for
  another in-process attempt (the owned-block merge is idempotent); if the process exits before a
  later attempt succeeds, the in-memory batch does not survive it — the durable artifact is instead
  re-adopted and its record re-queued by a later run. Media-decode-quarantine/timeout-backoff paths
  are unchanged (still immediate, single-item pushes). Each flush now logs its `sources`/`records`/`payload_bytes`/`elapsed_s` for real
  production measurement. This is the "same-source commit batching" option from the two the issue
  proposed; the sidecar/per-uid-object alternative was investigated directly against R6/R7's actual
  record-shape additions and Backblaze B2's real pricing (transactions are entirely free; egress is
  free up to 3× average monthly storage) and found not currently justified — worked numbers and
  concrete re-open triggers in the design doc, not "once R6/R7 ship." Design:
  [review/18 §4.8–§4.9](review/18-work-distribution-sharding.md#48-batched-transcript-record-commits-gh1019--implemented).

- **`compute reconcile`'s Stage-2 work-lease sweep now costs `O(active leases)`, not `O(backlog)`**
  ([GH#1018](https://github.com/BashfulBits/city-meeting-podcasts/issues/1018), child of
  [GH#1012](https://github.com/BashfulBits/city-meeting-podcasts/issues/1012)). The prior
  candidate-probe `reap()` GETted every pending `transcript-asr` item's lease key regardless of
  how many were claimed — live runs measured ~9–11 minutes probing 6,034 keys for zero active
  leases. `ops/work_leases.py` adds a fixed/sharded CAS-managed active-lease index (64 buckets,
  `work-leases-index/bucket-<n>.json`) that `claim`/`renew`/`release`/`abandon` optionally
  maintain (`update_index=True`, on for both external and internal ASR workers); `reap_indexed()`
  sweeps only the bounded bucket set, re-validating every entry against the real lease object
  (still claim authority) before applying the same settle/requeue/leave decision as before. A
  rotating one-partition-per-run integrity sweep recovers a lease whose index write raced a crash.
  `reconcile_compute(..., use_lease_index=False)` (`work_lease_index_enabled: false` under
  `defaults:`) reverts to the original candidate-probe sweep with no code change. Design:
  [review/18 §4.7](review/18-work-distribution-sharding.md#47-active-lease-index-gh1018--implemented).

### Fixed

- **`ASR Quality Eval` silently produced zero H15 samples for 3 consecutive weekly runs**
  (2026-07-13, 07-20, 07-27) while reporting green. `asr-quality-eval.yml` never had an `ffmpeg`
  install step; `citypods transcript-quality evaluate` clips each sampled candidate's audio with
  `ffmpeg` before scoring, so every one of the 8 samples found each week failed with
  `FileNotFoundError: 'ffmpeg'`. That error is caught per-sample by design (one bad sample
  shouldn't sink the whole batch), so `evaluate` finished with 0 rows written to the rollups
  ledger and the job's own exit code stayed 0 throughout — `ASR Quality Review` then correctly
  found nothing to package, leaving the weekly parent issue empty with no signal that anything
  was wrong. Added the same checksum-pinned static-ffmpeg install (`FFMPEG_URL`/`FFMPEG_SHA256` →
  `scripts/install_static_ffmpeg.py`, prepended to `PATH`) already used by `asr.yml`/`audio.yml`.

- **`compute reconcile` failed every run since the GH#1018 active-lease index shipped**, crashing
  with `NotImplementedError: backend 'b2' is not cas_capable; get_bytes unavailable`. The index's
  `work-leases-index/bucket-<n>.json` CAS objects were never added to `RoutingStorage`'s
  `COORDINATION_PREFIXES` (`citypods/storage/routing.py`), so every bucket read/write fell through
  to the B2 primary backend, which doesn't implement compare-and-swap, instead of routing to R2.
  `work-leases-index/` is now registered alongside `work-leases/` and `provider-leases/`, with the
  matching ephemeral-prefix declaration (a lost bucket is re-derived from the lease objects, which
  remain claim authority, via the integrity sweep).

- **An authenticated Cloudflare Worker fallback covers Swagit list-page `403`s from GitHub-hosted
  runners.** Paired local/GitHub-Actions probes ([PR #1011](https://github.com/BashfulBits/city-meeting-podcasts/pull/1011)),
  plus production Audio #257-#259 and the LLM tag-lane enrich, showed every known Swagit tenant's
  list/view page (`SwagitProvider.fetch_episodes`) returning `403` (`server: awselb/2.0`, an AWS
  load balancer) from GitHub Actions egress while the same requests succeeded cleanly from a
  residential network under heavier load — the same shared-egress-reputation signature already
  diagnosed and fixed for Granicus media (GH#300/#353), on a different host class
  (`<tenant>.new.swagit.com` list pages, not the `archive-video.granicus.com` media CDN).
  `workers/swagit-list-proxy` is a sibling Cloudflare Worker to `granicus-media-proxy`, narrowly
  scoped to `/views/...` list pages: bearer authentication, tenant-hostname allowlist, a single
  bounded `page` query parameter, no upstream redirects. `citypods/swagit_proxy.py` wraps the
  list-page GET with the same direct-first, single-Worker-attempt-on-403 shape production already
  uses for Granicus; unset `SWAGIT_PROXY_BASE_URL`/`SWAGIT_PROXY_TOKEN` is a no-op. Both the direct
  and Worker-proxied requests refuse redirects outright and re-validate their target through the
  SSRF gate immediately before the request, rather than relying on validation from an earlier point
  in the call chain. Deployed and confirmed working end-to-end (a direct authenticated request from
  a residential network returned `200`). Not yet covered: per-tenant transport telemetry (would
  need a broader `SwagitProvider` interface change to thread `ctx` through) and
  `fetch_chapters`/video-page fetches (not observed failing; the Worker doesn't accept that path
  shape yet).

### Fixed

- **Every Dallas Swagit feed (35 sources, one shared list page) failed every Audio run for days
  with `GET https://dallastx.new.swagit.com/views/default/city-council returned 502`.** Not a new
  GitHub-egress block: Swagit now resolves that legacy `views/default/...` alias with a same-tenant
  `302` to its canonical numeric view (`views/113/city-council`), confirmed live. GitHub Actions
  still gets denied direct access to the Dallas tenant (the `403` shape above), so the request
  correctly fell through to `workers/swagit-list-proxy` -- which then blanket-refused *any*
  non-`/download` `3xx` from upstream as a synthetic `502` (a guard against redirect-based SSRF),
  turning Swagit's own benign alias resolution into a permanent failure with no further fallback.
  Fixed both ends: `config/feeds/dallas-tx-*.yml` now point directly at the canonical
  `views/113/city-council` URL, sidestepping the alias; and `workers/swagit-list-proxy` now follows
  exactly one redirect hop when the target is still an allowed host and accepted path shape (mirrors
  the granicus-media-proxy `304` fix, [CR-WK-04](review/19-coderabbit-findings-audit.md)) instead of
  refusing every `3xx` outright, so the next alias/renumbering Swagit does doesn't reproduce this.

### Changed

- **Production Pages deploys now render without provider refresh (GH#1023).** `deploy.yml` invokes
  the existing records-only `build --phase render --no-refresh` path, so a provider outage cannot
  block publication of the last-known catalog. The build log reports canonical-state age, oldest
  source-refresh age, due sources, and refresh errors; the later discovery-centralization design in
  [`review/38`](review/38-discovery-centralization.md) remains separate. No pipeline version or
  artifact backfill changed.
- **Deferred LLM reconciliation now uses a route-partitioned B2 pointer index (GH#1022).** Pending
  `tag` and `classify-civic-platforms` records are indexed under the existing `ROUTES` model keys
  (one small pointer object per record, no shared aggregate file and no time-bucket layer -- no
  code path persists a genuine future retry time for these records, so bucketing by day would
  only add LIST calls with nothing to skip). The sweep lists only the route partitions for models
  with current ledger capacity, then re-verifies canonical records before acting; stale or missing
  pointers are safe. Migration is dual-read until `scripts/llm_deferred_sweep.py --repair-index`
  rebuilds the index. This is metadata-only: no model-output pipeline bump, retry-semantic change,
  or automatic backfill is required; rollback is to omit the repair marker and use the canonical
  full listing.
- **Audio now skips empty matrix shards.** GH#1021 adds a canonical preflight that restores the
  durable state once, emits a fingerprinted source-atomic plan and a dynamic matrix containing only
  positive-load shards, then packages that snapshot for workers. A fully idle Audio cycle produces a
  visible successful no-op; no artifact or pipeline version is invalidated.

- **Granicus sustained-probe parsing is offline-safe.** Custom `--clip` arguments now perform
  syntax/allowlist validation during argparse without DNS; the probe still performs the full
  resolving SSRF check immediately before ffmpeg runs. This prevents unit tests and local offline
  validation from depending on DNS availability.

- **B2 durable state sync is now manifest- and dirty-path-driven (GH#1015).** A versioned
  `state/catalog/manifest.json` lets warm workers GET only new or changed JSON/JSONL objects;
  central state writers register exact dirty paths, and explicit tombstones are required for
  removals. Manifest publication uses conditional CAS when the backend supports it and otherwise
  retains the existing safe full-sync/list fallback. No pipeline-version bump or artifact backfill
  is required.

- **Conditional source refresh and dirty episode planning now form the S1 efficiency foundation (GH#1014).** `SourcePipeline` invokes each adapter's `detect_change()` probe, persists validator/content-digest state in `state/source_refresh.json`, and compares a canonical normalized input fingerprint per stable episode UID. Unchanged validator-backed sources skip full list parsing; validator-less adapters use the safe fetch-and-digest path (with configurable TTL/full-refresh bounds), and only new/materially edited UIDs enter heavy-stage planning. Append-only archives, stable provider-migration UIDs, SSRF validation, and all content-addressed artifact hashes remain unchanged; no pipeline-version bump or automatic artifact backfill is required.

- **Swagit's Worker fallback now covers all tenant-page requests used by enrichment.** A recurring
  LLM topic-tag failure showed that the initial fallback covered only archive lists and its secrets
  were not wired into the tag workflow. The tag and Audio lanes now receive the proxy configuration;
  `/videos/{id}` chapter/legacy-segment pages and `/videos/{id}/download` resolution use the same
  direct-first fallback as lists. The Worker remains narrowly allowlisted and never follows a
  download redirect; the Python provider validates its returned target before media use. Because
  redirects are disabled on these fetches, `fetch_chapters`/`_page_segment_objects` now require a
  2xx response rather than merely rejecting `>=400`, so a bare 3xx is rejected instead of being
  silently parsed as an empty page. This is a transport-only correction with no pipeline-version
  bump or artifact backfill.

- **Unchanged episodes now use durable dirty-stage completion markers (GH#1013).** Each episode
  records a versioned input fingerprint and terminal state for enrichment stages, including
  complete-empty and identity results. Legacy records are classified lazily from their existing
  artifacts, and subsequent runs omit clean episodes from stage invocation; relevant URL/hash,
  repair, or pipeline-version changes invalidate only the affected stage. This is metadata-only
  scheduling state: no output-affecting pipeline version was bumped and no artifact backfill is
  required.
- **ASR claim admission now respects the scheduled handoff while draining admitted work (GH#1017).**
  Internal workers use the existing runtime estimator against the earlier of the 5-hour handoff
  (with a 10-minute upload/commit reserve) and the hard backstop, so work that cannot finish in the
  current window is not downloaded or started. A queued successor now stops admission only; it no
  longer terminates healthy native inference already in progress. Lease renewal and hard/explicit
  termination behavior remain intact. No ASR pipeline version or artifact backfill changed.

- **The daily deferred-LLM sweep now reuses one registry snapshot per run (GH#1020).** Selection,
  expiry pruning, and the final pending count share one ordered B2 listing and one decode per
  record instead of independently traversing the registry three times. Completed records and
  pruned entries are applied to the in-memory view, while the existing public one-off helpers keep
  their behavior. No schema, model-output, pipeline-version, or artifact backfill change is
  required.

- **The LLM scheduler now spreads load across equally-eligible free routes instead of always
  favoring whichever sorts first alphabetically, and the deferred sweep's ledger accounting and
  ordering got a further round of fixes.** `select_route` picks among tied free/equal-cost/
  simultaneously-eligible candidates by *current utilization* (remaining RPM/RPD headroom on
  whichever axis is tightest), not just model name -- previously `gemini-3.1-flash-lite` won
  every tie against `gemini-3.5-flash-lite` regardless of how close it was to its own ceiling, so
  the second route's independent free-tier pool sat almost entirely unused. A rejected (429)
  attempt no longer counts against the proactive request ledger -- only the specific attempt that
  was turned away is excluded from settlement, not the whole call, so a structured retry's real
  first attempt (which reached the model and merely failed validation) still stays billed. The
  deferred sweep's capacity-exhaustion cache is now keyed on the resolved candidate route pool
  (the model set + paid gate `select_route` actually evaluates) instead of
  `(task, structured_output, purpose)`, so two different features drawing on the same underlying
  quota pools benefit from a single exhaustion determination instead of each independently
  re-discovering it. The registry stream is now ordered oldest-`last_modified`-first (free from
  the listing, no extra reads) instead of arbitrary key order, and the sweep logs a per-pool
  breakdown of how many records were skipped once a pool proved exhausted.

### Fixed

- **`tag.yml` runs still got hard-cancelled by GitHub's job timeout with nothing persisted, even
  after several rounds of narrowing specific in-pass cost sinks (state restore parallelization,
  duration-heal gating, input-fingerprint short-circuiting, the wall-clock check ordering inside
  `TagsStage` -- see the entries below).** None of those touch `_run_enrich_global_queue`'s
  source-prepare pass (step 1: a `ThreadPoolExecutor` running `fetch_merge` over every unique
  source in scope) -- it runs to completion unconditionally, with no `ctx.stop()` check anywhere
  in that loop, *before* any of the stage processing the tag lane's graceful-yield deadline governs
  even starts. A slow-fetching backlog (cities with many committee/board sources, plus the added
  latency of the new Swagit Worker fallback relay above) can alone exceed a tight job timeout
  regardless of how well-tuned `tag_run_time_budget_minutes` is. Rather than chase another specific
  cost sink, `tag.yml`'s job `timeout-minutes` is now 240 (was 25), mirroring
  `llm-deferred-sweep.yml`'s existing headroom -- not a completion guarantee (source-prepare still
  has no bound of its own, see below), but real additional room for it to finish in practice;
  `tag_run_time_budget_minutes` (`config/site_config.yml`) is now 240 to match (window = 204m via
  the existing `budget_safety`, leaving the same ~36m tail `run_time_budget_minutes` already uses)
  so the stage-processing budget that was already correctly implemented gets a real amount of time
  to do LLM work once prepare completes, instead of inheriting whatever scraps were left under the
  old 25-minute cap. The source-prepare pass itself still has no time bound of its own -- if it
  ever needs one, it needs its own `ctx.stop()` check inside that loop, which this change does not
  add.

- **Swagit and Granicus requests now share one denial-recovery transport.** Provider adapters use a
  single SSRF-gated request API that retries denied-access responses (especially HTTP 403) and
  exhausted transport errors once through each provider's narrowly allow-listed, authenticated
  Cloudflare Worker. Audio, render, tag, audit, contracts, and availability workflows receive both
  Worker configurations, and the Granicus Worker now supports bounded metadata/player endpoints in
  addition to native archive media. Direct success still costs one request and clean dirty-stage
  skips remain untouched: no pipeline version changed and no artifact backfill or extra B2/R2 read
  is introduced.

- **Scoped lanes now upload only the run-event file created by the current run (GH#1016).** The
  append-only `run_events/` push uses an exact relative path returned by the run-history writer,
  so retained historical events are not rescanned and re-uploaded on every Audio/ASR shard. The
  general prefix-scoped state sync API remains unchanged for source ownership; no pipeline-version
  bump or artifact backfill is required.

- **Archive rows that the source retention cap will immediately prune no longer consume document,
  timeline, audio, or ASR work ([GH#1025](https://github.com/BashfulBits/city-meeting-podcasts/issues/1025)).**
  Planning and final persistence now share one deterministic prospective-retention helper
  (`merge_records` → `prune_archive`): the full provider observation set still reaches the
  authoritative append/prune write, but only surviving stable UIDs enter enrichment. This breaks
  the Granicus archive-expansion loop in which Fort Worth repeatedly downloaded/decoded old MP4s,
  rediscovered existing content-addressed M4As as hundreds of audio “credits,” then discarded those
  pointers under the 5,000-record cap and repeated the work next run. Bounded per-source logs report
  fetched, retained, and suppressed counts without new B2 telemetry. Retained rows missing a real
  pointer still use the existing credit path; repair flags do not bypass retention. There is no
  pipeline-version bump and no artifact backfill.

- **`select_route`'s pacing retry-time prediction could busy-retry a genuinely daily-exhausted
  route for hours instead of correctly waiting for the real reset, discovered live in the first
  production run of the deferred-sweep changes above.** `_next_quota_reset` offered "next minute"
  as a candidate reset time whenever the ledger's per-minute window had merely been *checked*
  during the current minute -- true on nearly every call, since checking availability itself
  stamps that key -- regardless of whether RPM/TPM were anywhere near their cap. When the real
  (and only) blocker was the daily quota, `min()` still picked that bogus near-immediate time over
  the correct tomorrow reset, so `LiteLLMBackend._run_policy_job_paced` (which never gives up on a
  non-`None` `retry_at`) would sleep ~0s, recheck, see the same "exhausted" result, and repeat --
  burning the caller's entire deadline on one route (observed live as an unbroken stream of
  `llm rate limit: ... pacing 0s` log lines) instead of reaching whatever else was queued behind
  it. `_next_quota_reset` now only offers a reset-time candidate for the axis (RPM/TPM/RPD/a
  reactive block) actually responsible for the current `available()` failure.

- **The `_next_quota_reset` fix above was incomplete: a stale `blocked_until` timestamp reproduced
  the identical busy-retry-forever symptom it was meant to fix, confirmed live on the very next
  sweep run after that fix merged.** `LLMBudget.block()` only ever extends `blocked_until` forward
  and never clears it, so a route blocked earlier by a real 429 keeps that (now past) timestamp in
  its ledger entry long after the block itself expired. `_next_quota_reset` added it to the reset
  candidates unconditionally, so once the daily quota was *also* exhausted, the stale past
  timestamp always won `min()` over the correctly-computed future "tomorrow" reset -- `retry_at`
  came back in the past, `_pacing_wait_seconds` computed `wait <= 0` and returned `0.0` rather than
  giving up, and the pacing loop spun forever. `_next_quota_reset` now mirrors the same in-effect
  check `LLMBudget.available()` already uses (`now < blocked_until`) before offering it as a
  candidate at all. Traced the full pacing chain to confirm no other axis can reintroduce the same
  failure: `_pacing_wait_seconds` itself has no independent defense against a past `retry_at` --
  it gives up only on `retry_at is None` or `retry_at >= deadline_at`, so correctness rests
  entirely on `select_route`/`_next_quota_reset` upstream never handing it a stale one. Pinned
  that contract with direct unit tests on `_pacing_wait_seconds` (give-up, wait-and-cap, and a
  test documenting the no-independent-defense behavior explicitly) so a future change to either
  layer can't quietly reintroduce this. Of the two remaining unmodeled axes in `available()`,
  `daily_cost_cap` (live today on `deepseek/deepseek-v4-flash`'s $0.10/day cap) now gets the same
  real reset-time treatment as RPD -- it resets on the identical daily boundary
  (`daily_reset_key`), so `_next_quota_reset` predicts tomorrow's reset for it too instead of
  falling into the "next minute" fallback (extracted the shared "next local midnight" computation
  into `_next_local_midnight` so RPD and `daily_cost_cap` can't drift out of sync with each
  other). `concurrency` and the monthly `cost_cap` are left on the fallback: `concurrency` frees on
  an arbitrary future settle/release rather than a clock boundary, so there is no reset time to
  compute -- periodic polling *is* the correct strategy there, not an approximation of one; the
  monthly `cost_cap` has no route configuring it today, so there's nothing live to get right yet.

- **`llm-deferred-sweep.yml` now gives the deferred LLM tag backlog a long graceful drain window
  instead of a short hard cancel.** The GitHub Actions job timeout is 240 minutes, and the backing
  script gets an explicit 235-minute internal wall-clock budget; deferred-direct retries use that
  sweep deadline (not the stale short deadline from the original tag lane) so they can pace through
  provider minute windows and stop only after the remaining pending items cannot fit before the
  deadline. The sweep records each completed result as `backend.reconcile()` returns, treats
  SIGTERM/SIGINT as a signal-safe stop flag checked between records (rather than interrupting a
  storage write), streams pending records rather than materializing the whole registry, and once a
  cohort of same-capacity records proves it can't fit, skips further *reconcile attempts* for the
  rest of that cohort (each record is still read from storage to check which cohort it belongs to
  -- see above for the follow-up that keys that skip on the resolved route pool rather than the
  originating feature -- reconciliation, not the read, is what's avoided), and still prunes expired
  registry records at the end. The LLM quota ledger also settles structured calls back from their
  worst-case two-request reservation to the actual request count on success, so proactive daily
  accounting no longer reports route exhaustion at roughly half of the provider dashboard's request
  allowance when most calls succeed on the first attempt.

- **Gemini structured-output calls now use native JSON-schema mode via a direct LiteLLM call,
  bypassing Instructor entirely for `gemini/*` routes.** The `litellm` bump below did not fix the
  `Mode Mode.JSON_SCHEMA is not registered for provider Provider.OPENAI` error: two live `tag.yml`
  runs on two different `litellm` versions (`1.83.0` and, after the bump, `1.95.0.dev1`) produced the
  *identical* error, including the identical "available modes" list — `Provider.GEMINI` and
  `Provider.VERTEXAI` have no `Mode.JSON_SCHEMA` entry at all in `instructor==1.15.4` (confirmed its
  own latest release), only `MD_JSON`/`TOOLS`. This is Instructor's own (provider, mode)
  compatibility gate, not a LiteLLM provider-auto-detection bug — no LiteLLM version changes it.
  Gemini's REST API genuinely supports native schema-constrained JSON (`responseJsonSchema`,
  confirmed against the live API by `citypods/llm_compat_probe.py`'s `_native()` check, which calls
  it directly with no LiteLLM/Instructor involved), so rather than switch to a different Instructor
  mode or add runtime fallback/re-probing logic, `LiteLLMBackend._run_gemini_structured_direct()`
  (`citypods/compute/llm.py`) calls `litellm.completion()` directly with the same OpenAI-shaped
  `response_format` LiteLLM already translates into Gemini's native mechanism, and replicates
  Instructor's own "parse, validate, one corrective retry on failure" contract by hand. Every other
  route (DeepSeek, Mistral) is unaffected — still routed through Instructor exactly as before.

- **`push_state()` (the tag lane's finalization-tail write) now uploads across a bounded worker pool
  instead of one file at a time.** A real `tag.yml` run — with the finalization-tail logging below
  already in place — was caught pushing only 1,503 of 3,554 state files (42%) serially in the ~9
  minutes of tail budget it had left before GitHub's `timeout-minutes: 25` hard-cancelled it
  mid-upload; the pass itself had finished cleanly (`run end: wall-clock window spent`) well inside
  its own deadline. Same latency-bound-not-bandwidth-bound cost `pull_state()` was already fixed on
  the download side (`_PULL_STATE_MAX_WORKERS`, ~11 min serial → well under a minute parallelized, for
  the same ~3.5k-object scale) — `push_state()` just never got the symmetric fix. Renamed the shared
  constant to `_STATE_SYNC_MAX_WORKERS` and applied the same `ThreadPoolExecutor(max_workers=16)`
  pattern to the upload side (`citypods/statesync.py`); each upload writes its own distinct remote
  key, so there's no shared mutable state to guard, same as the restore side.

- **`TagsStage`'s live LLM dispatch call now registers with `PROGRESS`, the process-wide
  stall-diagnostic registry `citypods.run`'s heartbeat already reads every tick.** Every other
  lane's heavy per-item work (`TimelineStage`, ASR, audio-encode) already tracks itself this way;
  the tag lane's dispatch call (which can pace/sleep waiting out a per-minute quota window) never
  did, so the heartbeat printed `active work: no tracked work active` for the tag lane's entire run
  regardless of whether a real dispatch was in flight — making a genuinely slow-but-healthy pass
  indistinguishable from a stuck one in the GitHub Actions log. `llm_tag_suggestions()`'s call site in
  `TagsStage.process()` (`citypods/stages.py`) now wraps that one call in
  `PROGRESS.track(source=city.slug, uid=episode_uid, phase="tag-llm-dispatch")`.

- **Static ffmpeg switched from BtbN/FFmpeg-Builds to johnvansickle.com; `7.1.4` → `7.1.5`
  (output-affecting, smoke-gated — see `review/22`).** `audio-runner-image.yml` (and every other
  workflow sharing the same `FFMPEG_URL`/`FFMPEG_SHA256` pin: `audio.yml`, `asr.yml`, `ci.yml`,
  `dep-bump-smoke.yml`, `duration-normalize.yml`, `granicus-probe.yml`) started failing with
  `HTTP Error 404: Not Found` downloading the pinned BtbN release asset
  (`autobuild-2026-06-18-14-21`) — BtbN only retains a rolling ~1-month window of dated autobuild
  tags and had pruned it. Re-pinning the *same* BtbN build wasn't possible (the exact asset is
  gone), and BtbN's rolling retention means any tag pinned there will eventually 404 again by
  design — not a one-off fluke. Switched to johnvansickle.com's per-version archives, which keep
  every past release available indefinitely (the standard long-lived static-ffmpeg source used
  broadly across the ecosystem), landing on `7.1.5` (the current release at that source; `7.1.4`
  is no longer published there either). The new SHA256 is a trust-on-first-use pin, not an
  independently verified one: it was read back from the pipeline's own checksum-mismatch error
  after a real download (johnvansickle does not publish its own checksums/signatures to verify
  against). `scripts/install_static_ffmpeg.py` refuses to proceed if a *later* download doesn't
  match this exact digest, which catches drift after the fact but doesn't authenticate the initial
  pin. Also updates the Renovate custom regex manager (`.github/renovate.json5`) to match the new
  URL shape and track real upstream `FFmpeg/FFmpeg` tags as the "is there a newer release" source
  of truth (the old regex was BtbN-URL-shaped and would have silently stopped matching anything).
  Licensing note: johnvansickle's build is GPLv3 (vs. BtbN's LGPL variant previously used).
  citypods only invokes `ffmpeg`/`ffprobe` as a subprocess, never linking against them, so
  citypods' own source isn't brought under GPL/LGPL copyleft — but that's a separate question from
  GPLv3's *distribution* obligations for the binary itself: `audio-runner-image.yml` publishes a
  GHCR image containing this GPL binary, which is a conveyance under GPLv3 and needs its own
  accompanying source offer/notice, not yet added here. Resolved below by building ffmpeg from
  the official upstream source instead of vendoring *any* third-party redistribution — LGPL-only,
  no GPL notice question to answer. Per the `review/22` contract, this is *not* a no-op re-pin (the
  version genuinely moved, forced by source availability) — deferred to `dep-bump-smoke`'s
  automated per-source before/after comparison (triggered via the `output-affecting` label) rather
  than speculatively bumping `AUDIO_PIPELINE_VERSION` without evidence of actual output drift.
  `scripts/install_static_ffmpeg.py` now tries the other path (`releases/` ↔ `old-releases/`)
  automatically when the pinned one 404s, so the exact day johnvansickle moves a version doesn't
  need a same-day pin update to keep builds working — only a real download failure (not a
  checksum mismatch, which still fails hard and never silently retries a different URL) triggers
  the fallback. **Superseded within days** (see the next entry): johnvansickle turned out to be
  just as unreliable as BtbN under this repo's real usage pattern — a verified download, then
  repeated mismatched-bytes and 404 failures on the identical URL within minutes — so re-pinning
  to it was never a durable fix, only what unblocked things immediately.

- **Static ffmpeg now built from official upstream source (`github.com/FFmpeg/FFmpeg`) and
  self-hosted, instead of pinning any third-party redistribution.** Both prior pins in this file
  (BtbN/FFmpeg-Builds' dated release tags, then johnvansickle.com) were third-party redistributors
  of ffmpeg builds and both proved unreliable as *ongoing* dependencies — re-pinning to yet another
  mirror would only relocate the same problem. `scripts/build_ffmpeg_static.sh` clones the
  requested FFmpeg git tag and configures LGPL-only (no `--enable-gpl`, ever — sidesteps the
  GPLv3 distribution-notice question raised above entirely, rather than answering it). FFmpeg's
  native decoders already cover h264/hevc/vp8/vp9/av1/aac/mp3/opus/vorbis/ac3/flac without any
  external library, which matters because citypods decodes whatever providers serve (Granicus MP4,
  Swagit HLS/mp4, CivicPlus tokenized HLS) and doesn't control their encoding. Four permissively
  licensed external libraries widen that further without needing GPL: `libopus`/`libvpx`/`libdav1d`
  (BSD) and `libmp3lame` (LGPL); network protocol support (`--enable-gnutls`, LGPLv2.1-compatible —
  `get_or_fetch` in `media.py` feeds ffmpeg remote URLs directly over http/https, so this is
  load-bearing, not optional) stays on LGPLv2.1 rather than pulling in `--enable-version3` the way
  OpenSSL ≥3.0 would require. citypods' own encode usage is exactly `-c:a aac` and `-c:a flac`
  (both native, no external library at all). The enabled-libs list lives in the build script
  itself, so adding an encode codec is a normal reviewable diff.
  `.github/workflows/build-ffmpeg.yml` is the dispatch-only "dependency change prep" workflow —
  build, then `scripts/vendor_pinned_binary.py --local-file` uploads the result to
  `deps/ffmpeg/<version>/...` in B2, served through the existing Cloudflare-fronted
  `B2_PUBLIC_BASE_URL` (never the metered B2 API). `vendor_pinned_binary.py` (new, generalized
  for any future pinned external binary, not ffmpeg-specific) refuses to overwrite an existing
  `deps/` key — vendored objects are immutable — and gates any `--source-url` fetch through
  `validate_source_url` (SSRF/private-network guard); `--local-file` skips that gate since it's
  this job's own build output, not a caller-supplied URL. No workflow fetches from an upstream or
  mirror host on every run anymore, and no third-party redistributor is a runtime dependency.

- **Self-built ffmpeg `7.1.5` vendored to B2 and wired into all seven consuming workflows;
  external codec/TLS libraries link dynamically instead of statically.** `build-ffmpeg.yml`'s
  first real dispatch failed configure twice before producing a working archive: first with
  `PKG_CONFIG_PATH` not covering apt's `.pc` location (`actions/setup-python` overrides it),
  then — after that fix — with the same `gnutls not found using pkg-config` error even though a
  bare `pkg-config --exists gnutls` succeeded, because `--pkg-config-flags="--static"` makes
  configure query gnutls with `--static`, which additionally requires gnutls's entire transitive
  dependency chain (nettle/hogweed/gmp/p11-kit/tasn1/idn2/unistring) to resolve statically — at
  least one link in that chain doesn't, via Ubuntu's apt packages. Fix: drop
  `--pkg-config-flags="--static"` entirely. FFmpeg's own libraries (libavcodec etc.) still link
  statically (`--enable-static --disable-shared`); the external codec/TLS libraries (gnutls,
  opus, vpx, dav1d, mp3lame) now link dynamically, so wherever the binary runs needs the matching
  runtime (non-`-dev`) packages installed alongside it — a real, permanent change to the
  deployment story, not a workaround to later undo. The third dispatch succeeded
  (`sha256=30d8f18138393081d7fdf95f7006fa132e7b063fd87c0e955652c64a4bc0d52d`, uploaded to
  `deps/ffmpeg/7.1.5/ffmpeg-7.1.5-linux64-static.tar.xz` in B2), and that pin now replaces the
  prior johnvansickle URL/SHA256 in `ci.yml`, `asr.yml`, `audio.yml`, `audio-runner-image.yml`,
  `dep-bump-smoke.yml`, `duration-normalize.yml`, and `granicus-probe.yml`, each building
  `FFMPEG_URL` from the `B2_PUBLIC_BASE_URL` secret at the step that needs it (CR-GH-07/23/25 —
  secrets scoped to the consuming step, not the whole job) rather than hardcoding the CDN domain
  the secret happens to hold. This dynamic-linking switch is a **permanent deployment contract**,
  not a one-off fixup: every place this ffmpeg binary runs must have the matching runtime
  (non-`-dev`) packages installed, forever, not just at the moment of this pin's introduction.
  `.github/audio-runner/Dockerfile`'s base image was switched from the official
  `python:3.12-slim-bookworm` to `ubuntu:24.04` for exactly this reason: CodeRabbit caught (PR
  #1003 review) that the bookworm image's `libvpx7`/`libdav1d6` packages ship different SONAMEs
  (`libvpx.so.7`/`libdav1d.so.6`) than what the binary is actually linked against
  (`libvpx.so.9`/`libdav1d.so.7`, from Ubuntu noble — the `ubuntu-latest` distro
  `build-ffmpeg.yml` builds on) — the binary would fail to load in the container, not just warn.
  Matching the base image to the build host, rather than publishing a second Debian-targeted
  archive, keeps this to one ffmpeg build/pin shared by every consumer (GH Actions host-fallback
  paths already run on noble). A real `audio-runner-image.yml` dispatch against this change
  confirmed the noble packages install cleanly (Docker Hub pulls aren't reachable from the
  sandbox this was authored in, so this couldn't be checked ahead of time) but surfaced a second,
  unrelated bug on the same dispatch: `install_static_ffmpeg.py` imports `scripts._pinned_fetch`
  as a sibling module, and the Dockerfile only ever `COPY`'d the single file, not the `scripts/`
  directory it depends on — `ModuleNotFoundError: No module named 'scripts'`, since this is the
  first dispatch to ever get past the checksum/404 failures that blocked every earlier one before
  reaching this step. Fixed by copying the whole `scripts/` directory in. A clean re-dispatch
  (run `30064762550`) then built and smoke-tested successfully — `ffmpeg -version`/
  `ffprobe -version` printed real output (proving the SONAME fix: a mismatch would have failed to
  load the binary at all, not just warned) and `python -c "import boto3, citypods"` succeeded.
  The base image is now pinned to the exact digest that dispatch resolved
  (`ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90`, read
  from that build's provenance metadata — `review/22`'s base-image-immutability convention).
  Not an `AUDIO_PIPELINE_VERSION` bump: same ffmpeg version, same build flags/codecs as already
  shipped: only *how* its external libraries are linked (and therefore which container they run
  in) changed, not what bytes a correctly-running binary produces — CI's `dep-bump-smoke` table
  is expected to show no diffs, which is itself part of what closes this out.
  `.github/renovate.json5`'s ffmpeg-specific custom regex manager was removed (a URL-pattern
  version bump doesn't apply to a self-built, vendored pin — bumping now means dispatching
  `build-ffmpeg.yml` and manually updating the seven workflows' `FFMPEG_SHA256` and `FFMPEG_URL`
  version segment, still smoke-gated per `review/22`).

- **`litellm` bumped to `1.95.0.dev1` (pre-release), and `instructor`'s `[litellm]` extra dropped, to
  unblock `gemini-3.5-flash-lite`.** A real manually-triggered `tag.yml` run showed the second Gemini
  route added below got **zero** live requests despite `gemini-3.1-flash-lite` repeatedly hitting its
  15 rpm cap — the smoking gun was a captured error: `Mode Mode.JSON_SCHEMA is not registered for
  provider Provider.OPENAI`. Root cause: `litellm==1.83.0` (the prior pin) doesn't recognize
  `gemini-3.5-flash-lite` in its model registry, so its provider auto-detection fell through to a
  generic default (`Provider.OPENAI`) and Instructor rejected the `(mode, provider)` pair before any
  request reached Gemini — every dispatch attempt onto the second route failed client-side and landed
  in the error count instead of contributing throughput. Confirmed via litellm's own upstream history
  (`BerriAI/litellm@59ebe043c2`, "day-0 pricing for gemini-3.6-flash and gemini-3.5-flash-lite",
  2026-07-21): no *stable* litellm release contains this fix yet (`v1.93.0`, 2026-07-19, predates it
  by two days), so `pyproject.toml`'s floor is pinned to the first pre-release that has it
  (`litellm>=1.94.0rc3` — a prerelease lower bound opts pip-compile into prerelease space for just
  this package per PEP 440, without a blanket `--pre`). That floor conflicted with
  `instructor==1.15.4` (its own latest release)'s `[litellm]` extra, which caps `litellm<=1.83.7`;
  since `litellm` is already declared as our own top-level dependency, the extra was redundant and got
  dropped instead of blocking the bump. Revisit and relax the floor once litellm cuts a stable release
  containing the fix.

- **The tag lane's finalization tail (per-stage tally through `push_state`/`reconcile_state`) now
  flushes its output and logs LLM rate-limit pacing/429s.** The same manually-triggered run above
  showed the job's `stop()` budget tripping correctly and the dispatch loop winding down cleanly
  (`tags: 142 ran, 708 reused, 15034 queued, 5 errors`), then **7.5 minutes of complete silence**
  before GitHub's `timeout-minutes: 25` hard-cancelled the job with no trailing output — no
  `run end:`, no `state: pushed N file(s)`, nothing. Root cause: unlike almost every other `print()`
  in `run.py`, this block never passed `flush=True`; stdout is block-buffered (not line-buffered)
  when redirected in CI, so the unflushed output sat in memory and was silently discarded when the
  job was SIGKILLed, making genuine (possibly slow) finalization work indistinguishable from an
  actual hang. Fixed: `flush=True` throughout the tally/finalization block plus a print at each major
  step (run history, manifest rebuild, budget flush, state push, state reconcile);
  `push_state()`/`reconcile_state()` (`citypods/statesync.py`) take an optional `log` callback
  (matching `push_records_merged`'s existing pattern) and report a start count plus one line per
  file/reclaim instead of running silent end-to-end. Separately, the paced LLM dispatch loop
  (`LiteLLMBackend._run_policy_job_paced`) now logs when it's rate-limited (which route(s) were
  rejected and why, and whether it's waiting or giving up) and when a live `429` blocks a route —
  both were previously invisible, matching the "3 flash lite: 0 requests" / "3.1 flash lite: 15/min
  cap reached" confusion this same run surfaced on the Gemini side.

- **The `tag` lane's `tag.yml` job logs are no longer silent.** Diagnosing why a real scheduled run
  made almost no live LLM calls required inferring everything from external evidence (the provider's
  own request log, wall-clock timing) and could not be read from the GitHub Actions log at all —
  `run_stages()` was called with `quiet=True` for every lane in the global queue's per-episode
  invocation, since audio/ASR's much larger passes would otherwise emit thousands of "ran=0 reused=1"
  lines. The `tag` lane now passes `quiet=False` (`quiet=ctx.lane != "tag"` in `_run_for`), so it logs
  a `[enrich] stage start/done ... ran=X reused=Y queued=Z errors=W` line per episode; other lanes are
  unaffected. This does add real volume to the tag lane's own log (its backlog is large too), but
  visibility into what's actually happening matters more than log size while this lane's throughput is
  still being tuned.

- **`TagsStage` no longer re-parses the taxonomy YAML and calibration-state JSON from local disk on
  every episode — it loads each at most once per run.** A real scheduled `tag.yml` run with every
  prior fix in place (parallel state restore, budget-gated fetch, in-memory triage, quota pacing)
  still made only 2 live LLM calls across a ~13k-episode backlog before exhausting its wall-clock
  budget — essentially no tagging. Root cause: the global queue invokes `TagsStage.process()` once
  **per episode**, and it re-read + re-parsed `config/taxonomy.yml` (`yaml.safe_load`) and
  `llm_evaluation.json` (calibration state) at the top of every single call, even for episodes that
  hit the new no-fetch triage fast paths. Measured against the real taxonomy file: ~28ms/call —
  ~6.3 minutes of pure YAML parsing alone across the backlog, before `taxonomy_from_dict`
  construction, the evaluation-state JSON parse, or the admission-policy hash, and before dispatch
  logic ever ran for most episodes. Both are read-only, unchanged loads for the whole run, so they're
  now cached on `StageContext.tag_taxonomy_cache` (the same `ctx` object is shared across every
  per-episode call in one build) — a load failure is cached too, so a broken taxonomy/state file
  still reports on every call without re-attempting the same failing read thousands of times.
  Measured effect: ~28ms/call → ~0.6ms/call (cache hit) for the fixed per-call cost, ~48x; projected
  total for a 13k-episode backlog drops from minutes to under 8 seconds. Two follow-up fixes from
  code review, both real: (1) `yaml.YAMLError` is not a `ValueError` subclass, and PyYAML is
  documented to leak raw `ValueError`/`KeyError`/`IndexError` for some malformed explicit-tag
  scalars instead of wrapping them — the original `except (OSError, ValueError)` around
  `load_taxonomy()` missed all of these, so a genuinely corrupt `taxonomy.yml` would propagate
  uncaught instead of degrading gracefully via the new cached-error path; broadened to catch all of
  them. (2) The global queue calls `TagsStage.process()` from a worker thread pool sharing one
  `ctx`, and the cache bundle is written as three separate, non-atomic dict assignments — a second
  thread could observe `evaluation_state` already cached but `admission_policy` not yet written and
  KeyError, or (the case a barrier-synchronized regression test actually reproduces) every
  concurrently-arriving thread could see an empty cache at once and each perform its own duplicate
  load. Both check-then-populate paths are now serialized under a new `tag_taxonomy_cache_lock`.

- **LLM topic tagging now drives its real free-tier throughput: a second Gemini route, the true
  per-model quotas, and within-run rate pacing.** Three connected changes on top of the tag lane's
  in-memory triage. (1) **Two routes.** `gemini/gemini-3.5-flash-lite` joins `gemini-3.1-flash-lite`
  in the route table (each an independent free-tier pool: 500 req/day, 15 rpm, 250k tpm), and the
  tag policy now allows both (`tagging.llm_models`, primary first) so a run spills onto the second
  model once the first's window fills — ~1000 tags/day at ~30 rpm combined. The primary stays the
  single stable route string for the recipe hash and calibration key; each candidate still records
  the model that actually answered, so calibration keys on real usage without fragmenting the cache.
  (2) **Real quotas.** `gemini-3.1-flash-lite` is raised from its initial `rpd=20`/`rpm=10` safety
  ceiling to the real `rpd=500`/`rpm=15`/`tpm=250k`. (3) **Within-run pacing.** The scheduler
  (`select_route`) now reports `retry_at` — the soonest an allowed route frees up (per-minute
  rollover, daily reset, or the end of a real-429 block) — and `LiteLLMBackend._run_policy_job_paced`
  waits that out and retries, bounded by the request's `deadline_at`, so a run **drains its full
  daily quota across successive minute windows** instead of bursting one window's ~15 and stopping.
  It respects a token-per-minute (or request-per-minute) limit and a real `429` identically: both
  surface as a near-future `retry_at`, so the loop backs off and retries at the next reset; it only
  gives up (deferring to the sweep / a later run) when the sole remaining reset is a daily one past
  the run's wall-clock budget. The tag lane passes that budget through as `ctx.tag_llm_deadline`
  (`StageContext`), a UTC twin of its graceful-yield deadline. Pacing is gated on `deadline_at`, so
  any caller without one (discovery) keeps the exact single-attempt-then-defer behavior; the LLM
  tournament, which already sets a 20-minute deadline, now paces within it too. Reservations still
  settle/release per attempt and no intermediate deferred record is written between paced retries.

- **Dormant-resumption review is now actionable and issue commands verify real repository
  permission.** A `dormant-resumed` child offers `/stale activate`, which creates a review PR that
  removes the dormant lifecycle block and restores normal freshness monitoring; an unhandled child
  may still age out after the recent-publication window. Stale lifecycle children now show whether
  the provider fetch responded on the current conclusive/inconclusive audit. `/stale` and `/r12`
  command workflows share one fail-closed permission policy backed by GitHub's repository-permission
  endpoint and require write, maintain, or admin access instead of trusting comment association.
  Expected `/r12` authorization denials post generic issue feedback as a successful no-op, while
  malformed permission data and unexpected errors still fail the workflow. No pipeline version or
  artifact backfill is involved.

- **Stale-cohort parents now document the complete operator workflow.** The generated parent and each
  child show the exact `/stale pause`, `/stale dormant`, and `/stale retire` syntax, collaborator-only
  authorization, review-PR approval semantics, manual feed-YAML source-repair/provider-migration path,
  and automatic recovery closure. Because this guidance lives inside the automation-owned generated
  section, future audits keep it current without overwriting maintainer notes. No pipeline version or
  artifact backfill is involved.

- **Stale feeds now have a complete lifecycle instead of one permanent warning table (H4,
  GH#970–#975).** Optional stable `source_id` and reviewed UID overrides preserve the append-only
  archive and provider-independent episode identity across both historical-copy and forward-only
  provider cutovers. Feed YAML supports `active`, finite `paused`, polling `dormant`, and non-polling
  archive-preserving `retired` states. Stale and dormant-resumed findings reconcile as capped native
  per-feed sub-issues; collaborator-authorized `/stale pause|dormant|retire` comments create validated,
  deterministic lifecycle PRs, while manual source repair/migration starts from the child issue's YAML
  link. The dry-run-first, resumable rollout converted all 11 rows of legacy GH#774 to native children
  #979–#989, preserving exact `first_seen` timestamps and changing the parent marker only after every
  child was attached. No pipeline version changed, so existing audio, transcript, feed, and artifact
  state is not invalidated or backfilled.

- **Initial three-model tag tournament is enabled.** The weekly runner compares the same bounded
  real-meeting tag input through Gemini Flash-Lite, DeepSeek V4 Flash, and Mistral Large Latest;
  every provider pair is judged by the third provider in both display orders. Results are durable
  in `state/llm_tournament.json`; incomplete/deferred contests resume idempotently. It records
  quality information only and never changes the R5 production route automatically.

- **R5 topic-tag production is now scheduled conservatively.** A dedicated daily `tag.yml` lane
  runs `enrich --lane tag`, creating the persisted LLM candidates that the calibration workflow
  scores. The initial default is `gemini/gemini-3.1-flash-lite`, rather than Gemini 3 Flash
  Preview. Its route, Mistral Large Latest, and DeepSeek V4 Flash are limited to 20 actual
  provider attempts per reset day; DeepSeek has an additional $0.10/day CAS-backed spend cap.
  The Mistral dispatch Worker now permits only one upstream attempt per queued request, so its
  retry loop cannot turn a single ledger reservation into multiple API calls. Existing stored
  artifacts are not invalidated: only tag candidates without the new model-specific recipe run.

- **Human-scoring batches now use native GitHub sub-issues.** R5 LLM-tag calibration and H15
  transcript-quality review publishers attach each candidate/sample issue to its digest parent through
  GitHub's parent/sub-issue relationship, rather than relying on a `Parent issue: #…` body convention.
  This makes hierarchy and progress visible in Issues and Projects; both completion finalizers now query
  the native relationship directly, and R5 starts a fresh digest after a completed batch to remain below
  GitHub's 100-sub-issue limit. Existing review artifacts and scoring state are unchanged.

- **LLM calibration review CLI is now packaged.** The scheduled tag-review workflow previously failed
  before processing candidates because the `citypods llm-evaluation` console command imported its R5
  adapter from the un-packaged top-level `scripts/` directory. The adapter now lives in `citypods/`,
  so the installed command works from a clean GitHub Actions environment; a regression test executes
  the CLI from outside the checkout under isolated Python imports.

- **Local-source concat now honors `audio_ffmpeg_threads`.** `_concat_local_sources` (the
  `filter_complex` decode/concat of already-downloaded multi-source segments, driven by
  `SourceCache.get_or_fetch_concat`) built its ffmpeg command with no thread-pinning flags, unlike
  every other ffmpeg invocation in `media.py`, which goes through `CommandFfmpeg`'s
  `-threads`/`-filter_threads`/`-filter_complex_threads` helpers. It now takes the same thread pin
  (wired from `run.py`'s existing `ffmpeg_threads`), keeping it inside the documented
  one-core-per-lane discipline instead of falling back to ffmpeg's auto-detected thread count on a
  shared runner. No artifact-identity or output change.

- **Audio concat stall fixes (root-caused via the phase diagnostics below).** Found and fixed the
  cause of a recurring `audio` shard hang: a real 2009 Austin archive segment with a malformed AAC
  stream sailed through the stream-copy segment fetch undetected and then stalled ffmpeg's decoder
  inside the multi-segment concat filtergraph for hours, silently consuming an entire shard's job
  budget every run until GitHub's hard 6h ceiling force-killed it (an undiagnosable `cancelled`
  job, not a clean encode error). Each concat segment is now decode-validated (`ffmpeg -xerror`)
  immediately after download; a corrupted segment now fails fast into the normal #120 backoff as
  `CorruptSourceSegmentError` (code `corrupt-segment`) instead of ever reaching the filtergraph.
  The validation call itself runs through the same guarded ffmpeg path (memory-floor termination +
  `stop()` preemption) as every other ffmpeg invocation, rather than a bare unguarded subprocess
  call. The local concat step also gets its own much shorter timeout
  (`audio_concat_timeout_minutes`, default 20min) independent of the network-fetch budget
  (`audio_encode_timeout_minutes`, up to 6h) — real concats measured seconds-to-minutes even for
  multi-hour meetings, so inheriting the network budget gave a pathological concat far more silent
  runway than it needed. Separately, the ffmpeg process-monitor loop (`_run_ffmpeg_popen_monitored`)
  now also honors the run's wall-clock `stop()` signal, terminating an in-flight child (network or
  local) the same way not-yet-started work already yields gracefully — previously a thread already
  inside a monitored ffmpeg call was blind to the run running out of time and kept polling toward
  its own much longer per-operation timeout instead. `.github/workflows/audio.yml`'s `audio` job
  now sets `timeout-minutes: 360` explicitly (GitHub's existing hosted-runner default, made
  visible rather than implicit) so the relationship to the internal timeouts above is documented
  in-repo. `SourceCache.concat_timeout_seconds` now distinguishes "caller didn't pass this
  parameter" (inherits the parent network-fetch budget, unchanged) from an explicit `None`
  (genuinely uncapped, matching `audio_concat_timeout_minutes: 0`'s documented "0 = no cap") — a
  configured zero/negative value previously fell back to the parent budget instead of disabling
  the cap. No artifact output or pipeline-version change.

- **Audio encode phase diagnostics.** Audio materialization now logs bounded phase markers and
  elapsed time for media resolution, source-cache fetch, rendering, duration probing, and storage
  upload, without logging signed media URLs. This makes long-running or cancelled audio items
  diagnosable without changing artifact output or retry behavior.

- **Beam deploy CLI maintenance.** Updated the reproducibly pinned GitHub Actions `beam-client`
  install from `0.2.198` to Beam's required minimum `0.2.202`; no worker runtime or pipeline
  output changes are introduced.

- **LLM quota and cost scheduling (R13).** Added provider-neutral route policy, Gemini RPM/RPD/TPM
  accounting with Pacific-midnight resets, DeepSeek off-peak preference, exact allowlists, and a
  CAS-backed `state/llm_budget.json` ledger. Reservations are released only before a provider call
  and settled for every post-call outcome. A real provider 429 now reactively blocks that route until
  its `Retry-After` hint. A caller that can't complete synchronously (nothing eligible yet, a real
  rate limit, or a genuine in-flight Mistral dispatch) gets the same portable `JobHandle` back either
  way, completed later via `reconcile()`; a new B2-backed deferred-request registry
  (`state/llm_deferred/`) and a once-daily `llm-deferred-sweep` workflow (timed to DeepSeek's off-peak
  window) let a caller with no retry cadence of its own eventually get a result without rebuilding the
  request. City discovery (the only current caller) requires a free, immediate result — no deadline.
  See [`review/33`](review/33-llm-quota-cost-scheduler.md) §13 for the full revision history. This
  adds no LLM artifact backfill or pipeline-version bump. Found while migrating R5 onto these
  adapters: the sweep never registered any feature's structured-output contract in its own process,
  so a pending "tag" or "classify-civic-platforms" record could never actually reconcile (it failed
  silently, per-record, forever, until its 38-day TTL expired) — fixed by registering both known
  contracts before the sweep reconciles anything.

- **Topic taxonomy and calibrated chapter-scoped tagging (R5).** Added a 37-tag Strong Towns/livability
  taxonomy, deterministic evidence-backed episode/chapter annotations, taxonomy-ordered episode
  rollups with a no-chapter fallback, chapter-aware meeting/search payloads, and an Instructor/Pydantic
  structured LLM path running through dispatch. Validated model suggestions are retained as shadow
  candidates with quoted, source-checked evidence; a reusable sparse calibration matrix and weekly
  human-review digest control automatic admission. The initial feature/provider fallback is 100%
  confidence, so unquantified candidates remain hidden. Policy changes reproject stored candidates
  without re-running vendor jobs. No manual override field or automatic taxonomy web crawl is
  introduced; annual taxonomy review and future moderated community proposals are documented in
  `review/14`. A pre-merge review pass then closed a set of correctness/integrity gaps: episode
  records now correctly restore persisted tag state on every normal run (previously every episode was
  silently re-tagged and re-dispatched to the LLM each run), chapter identity survives a dropped
  chapter, exactly-100%-confidence suggestions can no longer bypass calibration, evidence timestamps
  no longer span the whole episode on a common word, and the weekly review workflow now authenticates
  its comment-triggered ingestion and serializes its matrix jobs against a shared state race. See
  `review/14` for the full list. The LLM dispatch path now runs through R13's
  `LLMRequestPolicy`/scheduler/budget adapters instead of a static single-model call — see `review/14`
  and `review/33` for the migration.

- **Audio source-cache failure cleanup.** Failed source downloads and multi-part concatenations now
  remove partial `.mka` outputs immediately, and failed concat attempts release already-downloaded
  episode parts before falling back to remote rendering. This prevents temporary audio artifacts
  from accumulating across a shard's rolling queue; successful audio identity and content-addressed
  outputs are unchanged.

- **ASR worker failure handling.** Transient remote-record read failures now requeue the owned
  transcript claim instead of marking it terminally failed. Deterministic audio decoder failures
  are durably quarantined against the current hosted-audio identity and retried only after that
  identity changes. ASR claim logs now include duration, runtime estimate, outcome, and actual
  elapsed time for per-item diagnosis. Existing records and successful artifacts are unchanged;
  the new quarantine fields are additive and do not invalidate stored transcripts.

- **Withheld recordings no longer enter the ASR queue.** The shared transcription-work planner now
  excludes `media_availability`-withheld episodes, matching `AudioStage`'s gate. This prevents
  legacy hosted artifacts for confirmed empty, missing, or invalid recordings from being sent to
  Whisper; it changes queue admission only and does not invalidate existing transcripts.

- **Provider transport retry hardening.** The shared HTTP retry engine now explicitly retries
  connect and response-read failures in addition to its existing 403/429/5xx policy. An exhausted
  requests transport timeout is recorded as deferred work so a temporary endpoint outage does not
  redden the audio lane.
- **Bounded audio source retention.** The global audio queue now admits work through a rolling
  submission window and releases each episode's downloaded source files as soon as its audio stages
  finish. Multi-source segment files are removed only after concatenation has captured durations and
  timeline metadata, preventing the run from retaining the full eligible backlog on runner disk.

- **Static meeting search (R4).** Render builds now publish deterministic per-source search shards and
  a global `/search/` page using a vendored MiniSearch bundle. Results search durable metadata, chapter
  titles, available transcript segments, agenda/backup/minutes text, vote and roster names, and future
  tags; unavailable recordings remain discoverable without playback controls. The first build after
  deployment backfills every retained episode from the append-only record store; unchanged sources
  then skip sidecar reads and stale shards are pruned. Available transcript text is always indexed,
  while the search page discloses exact transcript coverage for the selected city/body scope;
  missing sidecars remain partial text coverage and do not block the rest of the index.

- **Runner reliability fixes.** Content-addressed S3 uploads now retry transient transfer-manager
  failures after boto's per-part retry budget is exhausted. Internal ASR workers first receive a
  catchable interrupt before terminate/kill escalation so native semaphore resources can unregister
  cleanly; failed claims now log their exception type and redacted message for diagnosis. Beam and
  Modal deploy workflows retain their protected GitHub environments so environment-scoped provider
  credentials are available during deployment.

- **Agenda/minutes document enrichment (R3).** Added bounded agenda/packet text and backup-link
  extraction, agenda-derived minutes candidates for the immediately preceding same-body meeting,
  and a separate minutes text stage with conservative per-member vote and roster sidecars. A
  provider-supplied minutes URL always overrides an agenda-derived candidate; document artifacts are
  content-addressed and do not affect audio specifications.

- **LiteLLM LLM backend (R2).** Added `citypods.compute.llm.LiteLLMBackend` with direct provider
  completion and asynchronous R10 Worker enqueue/poll transports. The adapter validates the
  provider-qualified model route, keeps per-task prompt/version registries, maps both transports to
  the shared `JobResult`/`JobHandle` contract, and never logs or persists provider secrets. Install
  the optional `llm` extra; no LLM backfill or pipeline-version bump is performed by this change.

- **Waco now has a PrimeGov/OneMeeting agenda companion.** The new API-first auxiliary adapter
  walks the configured year range at `wacotexas.primegov.com`, preserving official agenda, packet,
  and minutes document links for meetings while Swagit remains the recording provider. It is
  auxiliary-only: PrimeGov rows remain calendar records; Swagit supplies any podcast episodes.
- **Gainesville CivicEngage Archive Center enrichment (R11).** Gainesville's CivicMedia recording
  feed now composes with its official CivicEngage City Council agenda and minutes archives. The
  auxiliary adapter joins dated archive rows without creating document-only podcast episodes; links
  remain additive and existing CivicMedia media/audio identities are unchanged.

- **Swagit archive pagination and Austin aggregate coverage (R11).** Swagit view fetches now follow
  every advertised archive page instead of only the first 20 rows. Austin retains its dedicated body
  feeds and adds a city-wide all-boards-and-commissions projection; overlapping recordings reconcile
  by stable Swagit video GUID, enrich the canonical dedicated record, and reuse its UID/audio artifact
  rather than creating a duplicate public episode. This is metadata/discovery behavior only: no audio
  pipeline version changed and existing hosted audio is not invalidated.

- **Granicus episode discovery is now archive-first (R11 phase 1).** The provider derives each native
  `ViewPublisher.php` archive from the configured `ViewPublisherRSS.php` view ID, removing the
  100-item RSS cap without changing an existing Granicus source key or clip-based episode identity.
  Archive rows add official Agenda and Minutes links when published. This does **not** bump an audio or
  stage pipeline version: existing audio specifications remain valid, while newly discovered historical
  recordings enter the normal restartable backlog and are materialized gradually under the existing
  budgets. RSS is no longer fetched as a discovery source or fallback; verified calendar companions are
  a subsequent R11 phase for archive-missing recordings and agenda-only meetings.

- **Verified calendar companions compose history without replacing video discovery (R11 phase 2).** A
  city can inherit an explicit `aux_provider` / `aux_source` from its entity configuration. Legistar
  supplies a full calendar index: video-linked rows merge with the native Granicus archive by normalized
  Granicus clip ID/GUID, while every no-video row is retained append-only in `calendar.json` and shown as a
  Calendar-only meeting in the city archive—not as an RSS item or an audio/transcript job. Pflugerville
  now uses its official calendar alongside the archive, covering 2,402 calendar rows and a 788-clip
  native-plus-calendar union (560 calendar-only recordings). This adds historical work gradually under
  existing budgets; it does not change a stage or audio pipeline version, invalidate prior audio, or
  re-encode existing clips. A companion failure leaves the primary archive and last-known calendar
  metadata available.

- **Swagit retains first-party agenda and minutes links (R11 phase 3).** Its archive-list parser now
  preserves a recording row's official `/videos/{id}/agenda` and `/videos/{id}/minutes` links when
  present, including when duplicate videos appear in overlapping views. Swagit remains the video
  discovery and media-resolution provider; this adds feed metadata only, with no pipeline-version
  bump or audio backfill.

### Fixed

- **Compute-budget stale-cycle reset now actually fires (previous fix didn't take).** The prior
  "ASR worker report no longer prints stale compute-budget totals" fix (below) added a reset check
  but the check itself had two holes that let both Modal and Beam's fossils survive it untouched:
  (1) `Budget._ledger` skipped the reset entirely whenever a backend's persisted `cycle_key` was
  blank — true for any ledger untouched since before day-keyed cycles existed, whose `used_units`
  can still carry a schema-v2 `used_gpu_seconds` total silently reinterpreted as dollars by the v3
  migration; (2) the legacy `"YYYY-MM"` compat added by that same v3 migration matched *any* read
  in the same calendar month as the persisted bare-month key, not just the one-time migration read
  it was meant for, so a backend untouched since before the migration kept re-validating as
  "current" all month long. Together these left Modal frozen at `$17810.2` and Beam at `$75.9`
  used — both far past their `$24` cap — since the migration, silently blocking all real dispatch
  to both (`available()` never saw room). Both holes are fixed: a blank `cycle_key` now resets like
  any other mismatch (harmless for a genuinely fresh ledger, since `used_units` is already `0`
  there), and the legacy month-key compat is gone now that the migration it bridged is long past.
  `external_worker.py`'s `_effective_max_claims` had the same blank-`cycle_key` hole duplicated
  inline; it now delegates to `Budget.current_ledger` instead of re-implementing the check.

- **The daily `tag.yml` workflow no longer reliably burns its full 25-minute job timeout and gets
  hard-cancelled with nothing persisted.** A scheduled run was observed spending ~14 of its 25
  minutes in a per-episode audio-duration ffprobe/heal pass
  (`_normalize_episode_durations_for_dispatch`) across the *entire* backlog before it could even
  build its candidate queue, even though the `tag` lane never runs `TranscriptStage` and has no
  audio dependency at all — `_run_enrich_global_queue()` gated that pass on `transcript_stages`
  being non-empty, and the `tag` lane's own `TagsStage` counts as one. The remaining time went
  into `TagsStage` re-fetching and re-hashing each episode's full agenda/transcript text just to
  discover most of the backlog hadn't changed since the last run. Both are fixed: the
  duration-normalization pass is now gated on an actual `TranscriptStage` being present, and
  `TagsStage` first computes a cheap, storage-I/O-free `tag_input_fingerprint()` (built from the
  content-addressed agenda/transcript artifact keys and chapter boundaries already on the
  episode, rather than their decoded text) — an unchanged episode short-circuits before any
  storage fetch or SHA-hash bookkeeping at all. The `tag` lane also gets its own
  `tag_run_time_budget_minutes` (default 18m, well inside the job's 25-minute `timeout-minutes`)
  wired into `ctx.stop()`, so a run that is still slow for some other reason yields and persists
  whatever it finished instead of being SIGTERM'd by GitHub with nothing written — the generic
  `run_time_budget_minutes` default (240m, sized for the 4h audio/ASR cron) never tripped inside
  this lane's much shorter job. New episode field `tags_input_fingerprint` is additive and
  lane-owned by `tag` (`_LANE_OWNED_BLOCKS`); nothing about existing `tags`/`tags_spec_hash`
  semantics changes. **A hard kill can still happen for other reasons, though** (infra outage,
  an unexpectedly large new backlog), and previously that meant losing the *entire* run's tag
  work — the only persist call for this lane's pass sat at the very end, and even that was only a
  local write; the durable bucket push happens once, later still, at the very end of the whole
  build. `_run_bounded()` now takes an optional `on_progress` hook, and the `tag` lane wires one
  up (`mid_run_checkpoint` in `_run_enrich_global_queue()`) that locally persists and pushes
  completed records to durable storage (the same foreign-block-preserving `push_records_merged`/
  `push_state` the end-of-run push already uses) every 3 minutes of wall clock during the
  transcript/tags-only passes. A checkpoint push failure is logged and swallowed rather than
  aborting the run — the end-of-run push still gets a chance. Other lanes are unaffected
  (`mid_run_checkpoint` defaults to `None`).

- **The `tag.yml` workflow kept hard-timing out even after the fix above landed, because the
  cheap `tag_input_fingerprint()` pre-check could never fire for the pre-existing backlog.**
  `TagsStage` had a second, older reuse check below the new pre-check —
  `ep.tags_spec_hash == projection_hash` — that already required the storage fetch and full hash
  recompute the pre-check exists to skip, and it `continue`d without ever writing
  `tags_input_fingerprint`. Every episode resolved before that field existed (i.e. the entire
  backlog, the first time the pre-check shipped) has `tags_spec_hash` set but
  `tags_input_fingerprint` permanently `None`, so it can never satisfy the pre-check and instead
  falls through to this older branch — paying the full storage-fetch-and-hash cost again on
  *every* run, forever, not just once. A live run confirmed it: the transcript pass never even
  finished walking the ~13k with-audio candidates before `stop: wall-clock window spent` fired.
  Fixed by backfilling `ep.tags_input_fingerprint` in this branch too before continuing — exactly
  the same terminal-state condition the bottom-of-loop `fingerprint_after` assignment already
  covers, just reached without a `tags`/`tags_spec_hash` diff to persist alongside it. Only the
  run that first sees a given legacy episode still pays the storage cost; every run after that
  hits the cheap pre-check like the rest of the backlog.

- **The `tag.yml` timeout is finally root-caused: durable-state restore, not per-episode tagging,
  was eating the budget.** Both fixes above optimized the per-episode tagging loop — work that only
  begins *after* build start-up. A run with all of them still burned the full 25 minutes and was
  hard-cancelled. The job logs showed why: **~11 minutes of silence at the very start**, before the
  first line of output, restoring the durable state snapshot from the bucket. `pull_state()`
  downloaded every one of ~3,500 small state objects (`state/sources/<src>/episodes.json` and
  sidecars) **serially** — one latency-bound round trip each — and this runs *before* the
  wall-clock `stop()` window even opens. At ~44% of the `tag` lane's 25-minute job spent before any
  tagging, and with the graceful-yield deadline anchored *after* the restore, a slow restore
  (11 min vs the prior run's 9) slid that deadline past GitHub's hard job timeout and the run was
  cancelled outright with no candidates produced. The 4h audio/ASR lanes pay the same restore cost
  but hide it inside a 240-minute budget (and warm an `actions/cache` state blob the `tag` lane
  never had). Fixed at the source: `pull_state()` now fans the per-object downloads across a bounded
  thread pool (`_PULL_STATE_MAX_WORKERS`), overlapping their latency and collapsing the ~11-minute
  restore to well under a minute — every lane benefits, the short-budget `tag` lane most. The
  listing, CAS-managed-key skip, and per-key transient-error fail-soft (`is_transient_storage_error`
  keeps its existing local copy and continues; a real error still propagates) are all preserved. As
  belt-and-suspenders, the `tag` lane's graceful-yield deadline is now anchored to a wall-clock mark
  captured *before* the restore (`enrich_phase_start`) and clamped at `>= 0`, so start-up time
  counts against the window and a slow start can never again outlast the hard cap — it yields and
  persists (via the existing mid-run checkpoints) instead of being SIGKILLed.

- **`TagsStage` now honours the wall-clock budget *before* its per-episode storage fetch, so a spent
  budget actually ends the pass instead of grinding the whole backlog to a hard-cancel.** With the
  restore fixed and the graceful stop finally firing (both above), a run *still* burned to GitHub's
  25-minute hard cancel — ~8 minutes of it **after** `stop: wall-clock window spent` had already
  printed. The cause: `stop()` was only checked at the LLM-dispatch point, which sits *past* the two
  per-episode storage round trips (`episode_tag_inputs` + `chapter_tag_inputs`). Those fetches — not
  the LLM calls — are the real cost of walking this lane's backlog, and most of that backlog is
  episodes that need a tag but are parked behind the daily provider quota, so they never reach a
  terminal state, never cache a `tags_input_fingerprint`, and are re-fetched on *every* run. A spent
  budget stopped new LLM calls but let the fetch-walk grind on through thousands of remaining
  episodes until the job was killed mid-pass, with essentially no tagging accomplished. `TagsStage`
  now checks `ctx.stop()` at the top of each episode, right after the cheap fingerprint pre-check and
  **before** the storage fetch: once the window is spent, every remaining episode is deferred
  untouched (retried next run) and the pass drains in seconds to its end-of-run persist. Non-time-
  bounded runs (`ctx.stop is None`, e.g. local `all` builds) are unaffected. Note the separate,
  non-timeout throughput limit this exposes: with the provider capped at ~20 tag calls/day, working
  through a multi-thousand-episode untagged backlog is inherently many runs — the fix makes each run
  fast, bounded, and green, spending its budget newest-first, not a single run tag everything.

- **The `tag` lane no longer re-fetches the entire backlog's agenda/transcript text every run — it
  triages in memory first and fetches only episodes it will actually tag.** The timeout fixes above
  made the run *bounded*, but it was still doing the wrong work: a live run spent its whole budget
  re-reading agenda + transcript text for ~13k episodes and made no visible tag progress. The reason
  was structural — `tags_input_fingerprint`, the storage-free "have these inputs changed?" proxy, was
  cached only after a **fully resolved** LLM tag. With the provider quota far below the backlog size,
  virtually every episode was permanently non-terminal, so the cheap pre-check never matched and each
  episode fell through to the two-round-trip storage fetch, every run, purely to re-derive "still
  waiting on the LLM." `TagsStage` now decides what to do for each episode **entirely from the record
  already in memory** before any fetch: (1) inputs unchanged **and** an LLM tag already resolved (or
  LLM disabled) → *done*, skip with no fetch; (2) inputs unchanged, rules tags cached, only the
  quota-limited LLM tag outstanding, and the backend already out of dispatch capacity this run →
  *defer with no fetch*, retried when quota frees; (3) new/changed inputs, or capacity still available
  → fetch and tag. The enabling change: the input fingerprint is now cached as soon as a run captures
  an episode's inputs — **including while its LLM dispatch is still pending** (`tags_llm_recipe_hash`
  stays the sole "LLM resolved" signal, so a pending episode is never mistaken for done). A new
  run-scoped `StageContext.tag_llm_dispatch_exhausted` event, set the first time a *fresh* dispatch
  attempt comes back deferred, is what lets case (2) skip the fetch — gated on a pre-dispatch peek at
  the deferred registry so a stale, still-pending entry left over from a prior run (the daily deferred
  sweep just hasn't reconciled it yet) is never mistaken for live quota exhaustion and doesn't
  prematurely skip the rest of the backlog. Net effect: once warm, a run does an in-memory scan of the
  catalog and fetches only the handful of episodes it will actually tag (new meetings + up to the
  remaining quota, newest-first), instead of thousands of storage round trips. This in-memory triage
  is also what makes the quota/routing work above actually reachable within the job — the wasted
  fetches, not tag throughput, were the bottleneck.

- **The daily `tag.yml` workflow (`enrich --lane tag`) no longer fails immediately with
  "unknown lane 'tag'".** The `"tag"` lane was already fully wired everywhere it needed to be —
  the CLI's `--lane` choices, `LANE_STAGES` (which stages a lane runs), and
  `_LANE_OWNED_BLOCKS`/`protected_blocks_for_lane` (cross-lane write isolation) — except
  `citypods/run.py`'s `_build_impl()`, which still validated `lane` against only
  `("audio", "transcribe", "align")` and rejected everything else, including `"tag"`, before
  `TagsStage` ever ran. Also stopped the tag lane from needlessly pre-loading the multi-GB
  Whisper ASR model on every run — it never runs `TranscriptStage` (per `LANE_STAGES`), so it
  never needed one; the pre-load condition previously only excluded the `audio` lane.

- **Direct Gemini structured-output calls no longer 400 on the R5 tag contract, and the LLM
  tournament no longer crashes when one does.** `citypods/llm_compat_probe.py`'s new diagnostic
  runs (the `llm-safe-diagnostic` event, then an additive bisection, then a subtractive
  bisection that strips one JSON Schema construct at a time from the real contract's own
  schema) isolated the actual cause: Gemini's native schema-constrained mode rejects only the
  `minLength`/`maxLength`/`minimum`/`maximum`/`minItems`/`maxItems` keywords Pydantic emits for
  `Field(min_length=..., max_length=..., ge=..., le=...)` constraints — `$defs`/`$ref` (even
  through the contract's real two-level `Suggestion`/`Evidence` reference chain), `anyOf` for
  `Optional` fields, default values, `additionalProperties: false`, and `enum` are all fine on
  their own and in combination. Direct Gemini calls keep Instructor's native `JSON_SCHEMA` mode;
  the request schema Instructor derives is now built from a same-named subclass of the response
  contract whose `model_json_schema()` strips just that keyword family before the request is
  sent, so Gemini keeps enforcing everything else server-side. Local Pydantic validation of the
  actual reply is unaffected — the real contract's fields and constraints are unchanged, so a
  reply that violates one of those bounds still fails validation and still gets Instructor's one
  corrective retry, exactly as before; only Gemini's copy of the *request* schema lost
  server-side enforcement of this one keyword family it was already silently rejecting outright.
  Separately, `citypods/tournament.py`'s `run()` previously let any `LLMBackendError` (a
  malformed reply, a scheduler guard, ...) from either a contestant or a judge call propagate
  uncaught, crashing the whole scheduled run instead of skipping just the affected episode for a
  later attempt — the same `LLMBackendError`-catching pattern `scripts/city_discovery.py`
  already uses. The probe's own `_native()` check also now catches a request-level failure (e.g.
  a read timeout) instead of letting it abort the rest of the diagnostic matrix, and its
  `_safe_error()` now captures the provider's `error.details` field-violation payload when one
  is present.

- **ASR worker report no longer prints stale compute-budget totals.** `asr-worker-report` loaded
  the Modal/Beam dollar ledger straight off storage and printed it as-is, but the per-backend
  stale-cycle reset only ever fired as a side effect of a real dispatch attempt
  (`Budget.available`/`reserve`/`settle`/`release`) — something the report never calls. A backend
  dispatched only rarely (Modal's even-day, 4h+-only schedule in particular) could go a long time
  between touches, so the report kept reprinting whatever total was left over from its last touch,
  mislabeled as the current cycle — observed as Modal showing `$17810.2` used against a `$24`
  budget. `Budget` gains a public `current_ledger()` read path that applies the same reset check
  without granting a reservation; the report now calls it (and `roll_month()`) for Modal/Beam
  before serializing, so it always reflects the current cycle. Also fixed Beam's
  `rollover_day_of_month` (was `1`, matching Modal; Beam's free credits actually reset on the
  18th), which was compounding the same staleness for Beam specifically.

- **City discovery now uses Instructor/Pydantic for structured output.** LLM tasks name one typed
  response contract rather than hand-maintaining JSON Schema dictionaries. Direct Gemini/Mistral and
  DeepSeek calls use Instructor's provider modes, Pydantic validation, and one corrective retry;
  DeepSeek remains in JSON-object mode because its public chat route does not enforce a schema. The
  asynchronous Worker now carries the Pydantic-derived response format and validates a completed result
  during reconciliation, while a validation re-ask remains safely deferred pending a durable queue
  transition. An idempotent re-submit now consumes a completed Worker result; malformed structured output
  defers without exposing completion text in Actions logs, while other per-city failures complete the
  remaining queue and then fail the workflow visibly. This changes no stored meeting artifacts or audio/ASR
  pipeline version.

- **S3-compatible state and coordination reads now survive transient boto failures.** Shared storage
  reads retry transient transport errors, throttling/5xx responses, and the botocore
  `StreamingChecksumBody.strip` parser failure seen in GH#887. Missing objects, credentials,
  permission errors, malformed requests, and other non-transient failures still surface normally;
  no audio or ASR pipeline version changed and stored artifacts are not invalidated.

- **`ASR Quality Ingest` no longer fails on unrelated issue comments, and its parent-close pass
  now works without a checkout.** The workflow still listens to `issue_comment`, but the
  `finalize` job now skips runs where `resolve` found no H15 child issue to ingest, so routine PR
  automation comments stop generating red Xs. When `finalize` does run, it now passes
  `GH_REPO=${{ github.repository }}` to `gh`, avoiding the regression where the job intentionally
  skipped checkout and then failed with "not a git repository" while listing/closing parent
  issues.
- **Feed-health stale-body triage is quieter and easier to audit.** Feed YAMLs can now carry an
  operator-stamped `audit.lifecycle.status` of `inactive` or `superseded`; the feed-health audit
  suppresses `empty`/`stale` findings for those verified retired feeds while leaving structural
  checks like `view-cap`, dead enclosures, and meetings-URL verification intact. The GitHub
  feed-health reconciler also stops opening/refreshing standalone `empty` issues, closing existing
  ones on the next run instead of keeping low-volume or temporary bodies like GH#843 in the issue
  list forever. Remaining `stale` issues now include direct audit links back to the feed config,
  city config, official meetings page, and provider source, so the manual verification loop for
  "did this body die, rename, or keep meeting?" is a quick YAML-backed check instead of a search
  exercise.
- **Chapters now auto-heal after a later timeline correction instead of fossilizing served-time
  offsets (GH#775).** Provider chapter markers are now persisted separately as durable
  `source_chapters`, while `chapters` remains the current served-time/feed-facing projection.
  `ChaptersStage` backfills old single-source records into that shape automatically: source-basis
  records copy their existing chapter list into `source_chapters` with no network call, and older
  served-only records re-fetch provider chapters once to repopulate the source-time copy. With
  that durable raw copy available, `RemapStage` now reprojects chapters whenever a stored
  `served:<timeline-version>` no longer matches the episode's current timeline version, instead of
  reusing stale served offsets forever. Synthetic served-only chapter sets (currently Swagit
  concat's one-chapter-per-segment construction) remain intentionally write-once: they clear
  `source_chapters` and are skipped by the new backfill/remap logic because there is no safe
  single-source source-time representation to reproject. Cross-source planning reconciliation
  now treats `source_chapters` as part of the canonical planning state too, so split record stores
  cannot heal `chapters`/`timeline` while leaving the raw chapter copy stale.
- **Internal ASR worker teardown no longer flips graceful yielded runs into failures.** The
  killable spawned inference backend now calls `multiprocessing.Process.close()` after the child
  has been joined/terminated, releasing tracked process resources so Python's
  `resource_tracker` warning about a leaked semaphore does not turn a successfully-yielded
  `citypods compute run-internal-worker` job into exit code 1 at interpreter shutdown. Added a
  focused regression assertion in `tests/test_compute_local_process.py` proving teardown closes
  the process object as well as terminating it.

### Added

- **Rate-limited LLM dispatch Worker (R10).** Added a private, R2-backed Cloudflare Worker at
  `workers/llm-dispatch-proxy/` with bearer-authenticated OpenAI-shaped asynchronous queue/poll
  endpoints, a per-minute Cron dispatcher, R2 conditional request claims and rate-slot CAS,
  provider-qualified model routing, configurable HTTPS upstream/model settings, bounded exponential
  retry, idempotency keys, and redacted failure handling. It is an async transport for the future
  ROADMAP R2 LiteLLM backend's `JobHandle` path—not a replacement for LiteLLM or a synchronous
  LiteLLM endpoint;
  the configured upstream may be a provider's OpenAI-compatible API or a LiteLLM Proxy. The Worker
  stores queued prompts and generated results in its dedicated R2 bucket so scheduled
  pipeline work can pick up results later without keeping a GitHub Actions runner idle between
  tightly rate-limited provider calls. Deployment is path-scoped and uses the existing Cloudflare
  credentials. This is new infrastructure; it does not backfill existing records or change any
  pipeline version.

- **H15 `/admin/status` transcript-quality panel** ([#885](https://github.com/BashfulBits/city-meeting-podcasts/issues/885)).
  `/admin/status` now surfaces H15's existing trust-routing state as a first-class dashboard
  section instead of requiring operators to inspect raw JSON ledgers. The static status snapshot
  reads local H15 routes, raw-sample timestamps, rollup evidence, and calibration trend history to
  render: a per-source/body route table (route mode, calibrated yes/no, agreement rate, automatic
  margin, reviewed count, L2 coverage, last-sampled age), aggregate trust/calibration
  distribution, a capped needs-attention list for rows with review/calibration gaps, and a global
  L3 gold/calibration summary with the latest trend snapshot. This is reporting-only — no H15
  schema or routing changes — and fulfills the fast-follow admin surface called out in
  [review/12 §H15](review/12-hardening-and-efficiency.md#h15--transcript-quality-metric-periodic-caption-trust-scoring).
- **H15 Layer 3 — human-gold calibration anchor** ([#884](https://github.com/BashfulBits/city-meeting-podcasts/issues/884)).
  Harvests gold-reference text opportunistically from the existing weekly blind A/B review loop
  instead of a separate collection exercise. Redesigned the outcome model (no production review
  data existed yet, so it was a clean redesign, not a migration): `A is better` / `B is better` /
  **`Both fully correct`** (new, replaces the old ambiguous `Tie` option) / `Neither usable`. A
  `both_correct` verdict makes either candidate's already-stored text gold, no typing required,
  gated by a dedicated `gold_agreement_floor` (default 0.92) on the two candidates'
  `text_agreement`; a `neither` verdict's optional correction box is now pre-filled with the
  higher-`auto_score` candidate's text as an editable draft rather than left blank, and only an
  actual edit (diffed against the original draft carried in the hidden metadata) counts as gold.
  `package_reviews` also deliberately pulls `gold_coverage_good_limit`/`gold_coverage_bad_limit`
  (default 1 each) already-evaluated, not-yet-reviewed samples the automatic scorer was already
  confident about into each weekly batch — preferring L2-scored candidates and
  under-represented sources, but never letting source-balance override genuine score extremity —
  so gold coverage isn't limited to the ambiguous band `needs_review` already selects for. New
  `citypods transcript-quality calibrate` subcommand (folded into the existing weekly
  `asr-quality-review.yml`, installing a new lean `wer` extra rather than the full `asr` stack)
  computes real WER/CER (`citypods/text_metrics.py`, extracted from `asr-bench`'s own jiwer usage)
  against each gold-bearing sample, correlates it with `auto_score`/`l2_mean_score`, and writes a
  plain-language calibration report — an `auto_score` coverage histogram, a Pearson correlation,
  agreement-floor accept/reject counts, and a persistent trend log
  (`state/transcript_quality_calibration_trend.json`) — opened/updated as a standing GitHub issue
  each week. New `citypods transcript-quality check-gold-corrections` subcommand (run from
  `asr-quality-eval.yml`, which already has the torch/torchaudio stack) sanity-checks
  reviewer-typed corrections against their audio with the same independent CTC aligner L2 uses,
  flagging low-fit corrections in the report rather than auto-excluding them. Deliberately a
  reporting mechanism, not an auto-tuning one: with ~20-50 gold points expected,
  `agreement_threshold`/`trust_margin_threshold` stay a human-reviewed follow-up. Multi-language
  support stays out of scope, same boundary as L2. See
  [review/12 §H15](review/12-hardening-and-efficiency.md#h15--transcript-quality-metric-periodic-caption-trust-scoring)
  for the full design.

- **H15 Layer 2 — independent CTC forced-alignment judge** ([#883](https://github.com/BashfulBits/city-meeting-podcasts/issues/883)).
  Added `citypods/ctc_align.py::ctc_fit()`, wrapping `torchaudio.pipelines.MMS_FA` (a wav2vec2
  model trained purely for forced alignment — not Whisper, so it cannot share either candidate
  generator's bias) to score the provider-align and ASR-challenger candidates' clipped text
  against the same clipped audio, independently of both. `evaluate_samples` blends `ctc_fit()`'s
  score into `auto_score` (80% weight, with Layer 1's coverage/word-logprob as a 20% smoothing
  term) whenever it succeeds, bounded to `QualityConfig.l2_sample_limit` (default 2) samples per
  `evaluate()` run — combined with the sampler's existing already-sampled exclusion, this gives a
  rotating, oldest-checked-first subset without new cross-run state. Any failure (the
  `asr-align2` extra not installed, a non-English source, model-download failure) falls back to
  the pre-existing Layer-1-only `auto_score` for that candidate, the same per-sample resilience
  pattern used elsewhere in H15 — `TranscriptQualityRoute`'s calibration-gate mechanism
  (bootstrap → agreement check → continuous margin) is otherwise unchanged, per the acceptance
  criterion that L2 only replace what feeds `auto_margin_avg`, not the routing state machine
  itself. English only in v1 (`UnsupportedLanguageError` on other languages — MMS_FA's public
  bundle needs a G2P/uroman preprocessing step this PR doesn't implement). New optional
  `asr-align2` extra (`torch`/`torchaudio`/`torchcodec`) folded into the existing
  `constraints/asr.txt` lock rather than a separate file, since `torch`/`torchaudio` are already
  a transitive pin there via `stable-ts[fw]`'s own dependency on `openai-whisper` — `torchcodec`
  (the `torchaudio.load()` decoder backend as of torchaudio 2.9+) is the only genuinely new
  package. `asr-quality-eval.yml` installs the extra and caches the ~1.2 GB MMS_FA checkpoint via
  `actions/cache`. See [review/12 §H15](review/12-hardening-and-efficiency.md#h15--transcript-quality-metric-periodic-caption-trust-scoring)
  for the full design (L3 human-gold calibration, above, shipped as a follow-on).

- **H15 transcript-quality workflow (L1 wired, calibration-gated routing).** Added
  `citypods transcript-quality` with four sub-commands: `sample`, `evaluate`, `package-review`, and
  `ingest-review`. H15 now persists a capped raw evaluation log
  (`state/transcript_quality_log.json`) separately from a stable, unpruned body/source evidence
  ledger (`state/transcript_quality_rollups.json`), merge-pushing both through new durable-state
  helpers so concurrent runners do not clobber each other; the rollup ledger mutates through an R2
  CAS ledger when available, with a merge-push fallback so a run without R2 CAS still lands
  remotely. The review loop renders blind randomized A/B issue bodies plus a linked static
  synced-transcript review page, and ingests exactly-one-primary task-box decisions back into the
  durable rollups. Added the GitHub Actions split for H15: `asr-quality-eval.yml`,
  `asr-quality-review.yml`, and `asr-quality-ingest.yml` (the latter's missed-event cron safety net
  scans every open child issue via a resolve → matrix-ingest → finalize job split, instead of the
  no-op it originally shipped as).
  - **Layer 1 is fully wired**: `citypods/asr.py`'s `align()`/`transcribe()` now return
    `coverage`/`word_logprob_mean`/`word_logprob_p10` (the words-JSON sidecar bumps to schema v2,
    additive-only), and every production ASR completion in `TranscriptStage` records a near-zero-cost
    L1 sample to the same capped log, independent of whether that source/body has any H15 review
    data yet.
  - **Routing is unblocked in both directions**: a trusted `route_mode` now overrides the
    site-wide `asr_alignment_enabled=false` default to schedule the align lane per source/body
    (not just force fresh transcription), via a calibration-gated mechanism — a bootstrap floor of
    2 net human-reviewed wins, then (once the automatic scorer's agreement with human decisions
    clears a threshold) a continuously-updated automatic score margin drives the ongoing decision.
    See [review/12 §H15](review/12-hardening-and-efficiency.md#h15--transcript-quality-metric-periodic-caption-trust-scoring)
    for the full mechanism and its explicitly-interim status pending L2/L3.
  - **Automatic scoring now measures acoustic fit**, not timing/density shape with a hardcoded
    confidence bias; cross-candidate text/timing comparison moved from a naive positional zip to a
    proper edit-distance alignment.
  - **Accepted-recipe policy** (`accepted_active_recipes`/`minimum_quality_rank`) now keys on the
    catalog-wide `transcript_pipeline_version` instead of the per-episode `transcript_spec_hash`,
    which could never match more than one episode by construction.
  - `evaluate_samples` now contains per-sample failures (e.g. `AlignmentQualityError` on a
    genuinely bad-caption episode) as a recorded `evaluation_error` event instead of aborting the
    whole batch and losing every other sample's work.
  - **Human review decisions are now permanent once ingested.** An independent review caught
    `_normalize_rollups` doing a plain per-`sample_id` dict replace when merging evidence rows —
    because `sample_id` is deterministic, a later periodic re-evaluation of the same episode
    (the common case, since weekly sampling has no reason not to resample recent episodes) would
    silently overwrite a recorded `manual_decision` with a fresh, unreviewed entry. The merge now
    refuses to let an unreviewed entry clobber one that already has a decision, and
    `build_sample_manifest` excludes `sample_id`s that already have any rollup evidence so the
    sampler reaches new episodes over time instead of re-grinding the same recent ones forever.
  - **Calibration bootstrap now requires net human wins, not raw wins.** The gate that decides
    whether a `(source_key, body_key)` row is eligible for calibration checked
    `provider_wins >= 2 or challenger_wins >= 2` — a 2-2 split panel (no net human preference)
    satisfied it. Now reuses `_bootstrap_route_mode`'s own net-margin check, so a split panel
    can't be calibrated into letting the same-generator-biased automatic margin decide routing.
  - Fixed a substring-match bug in `asr-quality-ingest.yml`'s parent-issue-closing check
    (`contains("Parent issue: #5")` also matched "#50"/"#500") with an anchored regex, and raised
    its issue-listing limit so a >200-open-issue backlog can't undercount a parent's true open
    children.
  - The later H15 follow-ups all shipped: L2 in
    [#883](https://github.com/BashfulBits/city-meeting-podcasts/issues/883), L3 in
    [#884](https://github.com/BashfulBits/city-meeting-podcasts/issues/884), and the
    `/admin/status` trust panel in [#885](https://github.com/BashfulBits/city-meeting-podcasts/issues/885)
    via [PR #891](https://github.com/BashfulBits/city-meeting-podcasts/pull/891).

- **H19 internal ASR pull workers now use the same lease ledger as external workers.**
  `asr.yml` no longer consumes a static transcribe shard plan; its reconcile job rebuilds the work
  manifest from canonical records and reaps expired leases, then the matrix runs identical
  `citypods compute run-internal-worker` jobs against the shared Stage-2 pull/claim contract.
  The internal worker now layers local-only supervision on top of the shared claim loop: it uses a
  persistent killable inference subprocess, carries forward timeout/backstop behavior as reusable
  worker-side supervision instead of stage-local threading, prefers shorter known-duration items,
  enforces the hard 4-hour local-duration cap, and admits a claim only when its estimated runtime
  still fits before the 350-minute job backstop. The same runtime-estimate substrate external
  workers use (`state/compute_budget.json` runtime coefficients) now learns a separate
  `github-actions` ASR coefficient from completed local claims, so the start-admission limit can
  shrink automatically as wall-clock time runs down. A locally timed-out claim terminates the child
  process, records ASR timeout backoff on that episode, and abandons the lease back to the queue
  rather than failing it terminally; a superseded claim (a newer run queued behind it) terminates
  and abandons the same way but records no backoff, since the item itself wasn't at fault. That
  backoff is now enforced, not just recorded: every worker's claim admission (Modal/Beam included)
  refuses a still-backing-off item, closing the gap where `abandon()`'s instant no-TTL requeue let
  any worker immediately re-claim and re-time-out the same poisoned recording every run. The daily
  `asr-worker-report` also now opens/updates a tracking issue when a recording has timed out 3+
  times in a row (`asr_timeout_notify_threshold`), and closes it once the backlog clears.

- **H21 duration canonicalization and repair surfaces.** Persisted episode records now treat
  `source_duration_seconds` and `served_duration_seconds` as the canonical scalar duration fields.
  Hot consumers (workqueue ordering, external-worker telemetry, feeds, reports, and dispatch
  planning) now read duration through shared helpers instead of raw legacy fields. The enrich path
  gained a bounded pre-dispatch normalization pass that probes hosted audio via object-key range
  reads when `served_duration_seconds` is missing and emits explicit warning telemetry for probe,
  failure, and still-missing cases. If no canonical probe is available, served duration now stays
  missing rather than being inferred from timeline or source metadata. Added a manual
  `Normalize durations` workflow plus
  `scripts/normalize_durations.py` for one-off catalog repair with dry-run by default, bounded
  `max_items`, JSONL/summary artifacts, and scoped safe writes that only persist canonically probed
  served duration values. New records stop re-emitting legacy `duration` and
  `audio.duration_served` fields, while compatibility reads remain for historical state.

- **Swagit provider gains `list_urls` (multi-view merge), and Austin's three City Council feeds
  are combined into one.** Swagit's `list_url` was always a single view page; Austin splits City
  Council business across three dedicated views (regular meetings, work sessions,
  special-called/budget work sessions), so there was no way to publish one feed covering all
  three. `citypods/providers/swagit.py` now accepts `source.list_urls` (a list), fetched and
  deduped by video id — mirrors the existing Granicus `feed_url`/`feed_urls` pattern. `body` is
  no longer a hard-required key (only `list_url`/`list_urls` is), so a combined feed can omit it
  and take every row across its merged views. `config/feeds/austin-tx-city-council.yml` now lists
  all three views with no `body` filter and carries `aliases` for the two retired feed slugs
  (`austin-tx-city-council-work-session`, `austin-tx-special-called-meetings-budget-work-sessions`)
  so old subscribers get a redirect stub instead of a dead feed.
- **H14d provider-cycle dollar ledger + learned runtime estimator for external ASR workers.**
  `citypods/compute/budget.py` now stores per-backend cycle keys and a persisted runtime-estimate
  model keyed by backend/task/GPU/model/compute profile, while `citypods/compute/policy.py` parses
  provider-cycle dollar caps (`monthly_dollars`, `reserve_dollars`, `rollover_day_of_month`) plus
  backend hardware (`hardware.gpu_type`) and task-level runtime-estimate knobs from
  `config/site_config.yml`. `external_worker.py` now reserves budget in provider dollars, settles
  completed claims with per-run provider spend allocated back to claim owners, and feeds actual
  runtime back into the learned coefficient after each completion so estimates drift with real
  workload behavior instead of fossilizing. Beam wrappers now pass through the provider task id for
  runtime-based settlement and default their GPU target from YAML, while Modal wrappers capture the
  function call/input ids so the worker can attempt billing-report settlement before falling back to
  runtime-rate pricing and also default GPU choice from YAML. Worker telemetry/reporting now surface
  dollar estimates rather than only generic units.
- **H14d policy substrate for external-worker pacing and characterization.** `citypods/compute/policy.py`
  now parses a richer per-backend YAML policy shape from `config/site_config.yml`: generic budget
  units + soft reserve, per-backend preferred run days (`all` / `even` / `odd`), long-meeting
  preference, freshness windows, and fixed-per-run / fixed-per-claim planning knobs.
  `citypods/compute/budget.py` remains backward-compatible with the old `used_gpu_seconds` ledger field
  but now stores generic `used_units`, so future Beam/Modal/diarize cost models are not forced to
  pretend billing is pure elapsed GPU-seconds. `external_worker.py` consumes the parsed policy to pace
  **sequential** claims per invocation against remaining monthly budget and remaining preferred run
  slots. Off-days now stay deliberately conservative while backlog still exists: they admit only fresh
  work and cap that freshness maintenance to one claim, then reopen full pacing once the long-meeting
  backlog is actually cleared. `config/site_config.yml` now carries the first empirical production
  defaults from the H14d benchmark loop: Modal tuned for `L4`, Beam tuned for `RTX4090`, both using
  `effective-runtime-second` budget units with monthly caps conservatively scaled down from raw GPU
  credits to absorb CPU/RAM billing, plus much higher sequential `max_claims_per_run` ceilings so the
  preferred-day planner can actually spend the monthly budget. The current production cap remains one
  active transcription at a time per container; the backlog lever here is sequential multi-claim
  throughput, not in-container GPU concurrency. Also adds `scripts/compute/beam_canary.py` and
  `scripts/compute/modal_canary.py`, one-off characterization wrappers used to collect live Beam and
  Modal telemetry without touching the production schedule path.
- **Incomplete-source (short-media) quarantine lifecycle: publish with a disclaimer instead of
  churning findings or excluding real content
  ([GH#851](https://github.com/BashfulBits/city-meeting-podcasts/issues/851)).** Some cities publish
  a recording genuinely shorter than the meeting; this extends the GH#795 withheld/dead lifecycle
  with a sibling `suspected_partial`/`confirmed_partial` verdict for media that is real and playable
  but short, rather than empty/dead. The trigger is deliberately pre-trim and probe-only — the
  decoded audio-stream end vs. `min(container_duration, ep.duration)` in `SilencePlanner.plan()` —
  never the EDL or `audio_duration_served` (both were the buggy/fossilizing side of GH#702/#849) and
  never the post-silence-trim served duration (which would conflate legitimate trimming, like
  Arlington's real 13550s→6681s cut, with a truncated fetch). Confirmation reuses the existing
  two-independent-fetch discriminator (`CONFIRM_THRESHOLD`) via its own `partial_confirmations`
  counter; an unconfirmed observation withholds a "done" timeline exactly like a degenerate/
  near-silent decode does today, so the retry loop itself proves reproducibility with no new bypass
  logic anywhere. Once confirmed, planning proceeds normally (the EDL is already decoded-length-
  bounded) and a stale `chapters_basis` is reset so `RemapStage` drops any provider-agenda chapters
  beyond the real content on its next pass. `check_timeline_integrity` treats `confirmed_partial` as
  terminal for repair (`media-partial`, mirroring `media-withheld`) and `TimelineStage` gates it on
  the same flat 30-day recheck as confirmed-dead media. The feed keeps publishing the episode
  (deliberately never added to `WITHHELD_STATES`) with a factual disclaimer prepended to its show
  notes, linked to the source watch page when known.
- **Unified storage-reclaim policy with a data-loss recovery backstop
  ([GH#496](https://github.com/BashfulBits/city-meeting-podcasts/issues/496)).** The weekly `audio-gc`
  workflow is now **"Storage reclaim"** and runs three backstops on its existing cron. (1) **Bucket
  lifecycle as-code** (`scripts/apply_bucket_lifecycle.py`): idempotently expires the control-plane
  validator's R2 scratch prefixes (`work-leases/__validate__/`, `provider-leases/validate-`) after 1
  day — the infrastructure fix for CR-SC-15, since a killed runner can't run the validator's
  best-effort cleanup — through Cloudflare's dedicated R2 lifecycle API credential rather than the
  normal object-access key — and configures B2's noncurrent-version retention window
  (`defaults.b2_retention_days`, default 30d) so a mistaken delete stays restorable without expiring
  live current objects. A hard guardrail refuses any R2 rule broader than
  a scratch prefix (an over-broad `work-leases/` rule would expire live leases). (2) **Double-confirmed
  auto-apply orphan GC** (`gc_audio.py --auto-confirm`): a scheduled run now deletes the provably-safe
  subset without a human — orphans seen unreferenced across ≥2 runs past `defaults.orphan_quarantine_days`
  (default 21d), tracked in `state/orphan-ledger.json`; a key that reappears in the live set drops from
  the ledger, so a GH#421 flip-flop never matures. Manual `apply=true` (main only) still deletes
  everything reported. (3) **Resurrection watchdog** (`check_reclaim_resurrection.py`): every delete is
  logged to the append-only `state/reclaim-log.jsonl` with a `recover_by` deadline; if a live record
  comes to reference a reaped key while it is still restorable, a HIGH-priority (`priority:high`) issue
  is opened in time to restore the B2 version before it purges. Also promotes **"R2 holds only
  ephemeral/derivable objects"** to a test-enforced invariant (`routing.py` `_EPHEMERAL_R2_PREFIXES`):
  adding a coordination prefix without declaring it ephemeral now fails at import and in tests, so a
  canonical (backup-less) record can't be routed to R2 by accident. **The rolling GC issue's
  open/update/close lifecycle moved from workflow-YAML `if:` conditions into Python**
  (`reconcile_gc_issue` in `gc_audio.py`, gated behind `--reconcile-issue`), mirroring
  `scripts/audit_feeds.py`'s established `reconcile()`/`_gh()` pattern instead of a second, less
  testable variant — this also fixed a real gap where a scheduled auto-confirm run that fully
  cleared the backlog matched neither the old open nor close step, leaving the ticket open forever.

- **`.coderabbit.yaml` settings-as-code for CodeRabbit reviews.** A measurement of the last 100 PRs
  showed the repo already runs near the review floor (~1.65 review-runs/PR; ~97% of runs are the
  unavoidable first review plus fix-response re-reviews), so this config's real value is review
  **quality**, not a cut in review volume — and backoff is a per-hour **burst** problem best handled
  by agent behavior (batch all fixes for a review round into one push; space out PR openings; check
  `@coderabbitai reviews remaining?` when near the limit), which the docs now spell out. On quality:
  sets `profile: assertive` (more precise findings, no extra review-event cost) and preloads
  `AGENTS.md`/`ARCHITECTURE.md`/`CONTRIBUTING.md` as knowledge-base context plus per-path
  instructions covering this repo's documented invariants (append-only records, split hashes, stage
  ordering, the wall-clock budget, untrusted LLM output, the SSRF gate) so they aren't flagged as
  bugs. Excludes only genuinely non-reviewable paths (per-city/feed data under `config/`, compiled
  `constraints/*.txt`, generated `docs/**`, lockfiles) — docs (`**/*.md`) stay in scope for a single
  sanity pass since ARCHITECTURE/review/AGENTS/CHANGELOG are load-bearing here; skips
  Renovate-authored PRs; suggests `type:*`/`area:*` labels without auto-applying them
  (`auto_apply_labels: false`), keeping CONTRIBUTING.md's "Project fields" table as the single
  taxonomy source (ingested via `code_guidelines`) rather than a duplicate list in the YAML; and adds
  an advisory (`warning`-mode, non-blocking) custom pre-merge check that flags source-changing PRs
  missing a `CHANGELOG.md`/`ARCHITECTURE.md`/`review/*.md` update per the doc-update contract. Draft
  PRs (`drafts: false`, CR's default) are documented as a **conditional** tool — worth it only for
  genuinely iterative/long-churn PRs, since measurement put their saving at ~1–2%. AGENTS.md gained a
  "Working with CodeRabbit on a PR" section (burst-avoidance habits; doc-only PRs get one review then
  stop): agents must triage findings with a strong-reasoning model (Opus/GPT-5.5, not the fast
  default), push back/fix/fix-and-expand per comment, resolve CI, and report a summary — now also a
  `PULL_REQUEST_TEMPLATE.md` checklist item.
- **Austin, TX coverage via Swagit.** Added Austin entity config plus City Council, work session,
  special/budget, Austin Housing Finance Corporation, and active board/commission feeds whose official
  Austin boards list has a matching non-empty Swagit historical subcategory.
- **`citypods compute reclaim-transcript --source-key SK --episode-uid UID [--write]`.** Recovery
  tool for the class of loss #833 fixed: an ASR artifact (VTT + words JSON) already uploaded to
  storage, but the record's `transcript` block never got updated to reference it — the lease
  reaper infers `done` from artifact presence, so nothing else would ever retry it. Recomputes the
  same recipe hash the original transcribing worker used (`_asr_recipe_hash`, deterministic from
  the current city config + episode fields) and re-attaches the existing keys if present — it
  never re-transcribes. Dry-run by default (reports what it found); `--write` pushes the fix
  through the same owned-block-scoped `push_records_merged` path a real worker uses.

### Fixed

- **Audit-backlog paydown: review/24's Critical/High/Medium findings, plus the bulk of review/23
  (100 rows) and review/21 (17 rows), fixed across a themed 11-batch sweep on
  `fix/repository-code-review-2`.** review/24's own S1 observation was that the audit trail had
  accumulated a "growing tail of small, individually-minor, already-catalogued correctness/security
  gaps" with no forcing function to pay it down; this sweep is that paydown, following review/24's
  Critical → High → Medium → Low remediation order and then closing out the remaining review/23/
  review/21 rows by theme. Full per-row disposition lives in each doc (review/24's new "Disposition
  (2026-07-10)" section; review/23's Status column; review/21's inline notes) — summary by theme:
  - **CI/CD script-injection + secrets scoping (C1/C2/H6, MR-GH-01/02, CR2-GH-*):**
    `clear-materialization.yml`/`reset-backoff.yml` no longer splice `workflow_dispatch` inputs
    directly into shell text (script injection) or pipe a uid filter through an env var literally
    named `UID` (silently shadowed by bash's own readonly builtin, so `--uid` filtering never
    worked); both gained a default-branch guard before any destructive `apply`/`delete_objects`.
    Job-level secrets moved to step-level `env:` in `deploy.yml`, `availability-digest.yml`, and
    `asr.yml`'s reconcile job. `contracts.yml`'s wait loop now polls both `audio.yml` and
    `granicus-probe.yml` and retries a `gh` failure instead of masking it as `"[]"`; `ci.yml`/
    `spike-r2-cas.yml` gained `concurrency` groups. The mixed-SHA-pinning half of H6 is deferred to
    review/22, the separate dependency-pinning effort.
  - **SSRF gate completion (C3, H1, H3, MR-CP-01/02):** `concat.py`'s legacy multi-segment Swagit
    duration probe, CivicPlus's HLS-manifest resolver, and Swagit's redirect/scraped media URLs all
    now call `validate_source_url` explicitly instead of relying on an incidental size-cap side
    effect; `security._is_blocked_ip` now blocks the RFC 6598 shared address space
    (`100.64.0.0/10`, used by CGNAT and some cloud-internal routing) that every other private/
    reserved-range check missed.
  - **Presigned-URL redaction sweep (H5, MR-CP-03/04, CR2-CP-07/28):** every "detail becomes a
    public GitHub issue" call site (`audit.py`'s self-heal note, `contracts.py`'s media check,
    `availability_digest.py`'s issue table) now routes through the existing
    `redact_subprocess_text`/`_media_fetch_detail`-style redaction instead of raw truncation or
    partial pipe-only escaping.
  - **CAS-capability + timeout backstop (H2/M2, CR2-CP-53/09):** `RoutingStorage.put_cas`/
    `get_bytes` now gate on the backend's own `cas_capable` flag instead of `hasattr`, so a
    B2-without-R2 backend raises instead of silently degrading a coordination write to
    non-atomic; `GuardedHTTPAdapter` now applies `DEFAULT_TIMEOUT` when a caller omits `timeout=`.
  - **Batch-loop resilience (M6, MR-SC-01/02/05, CR2-CP-41):** `gc_audio.py`, `probe_granicus_worker.py`,
    `stages.py`'s per-source planning, `refresh_fixtures.py`, `check_endpoints.py`, and
    `clear_run_materializations.py`/`probe_granicus_sustained.py` now record-and-continue (or
    persist output in a `finally`) instead of letting one item's failure abort the whole run.
  - **Availability & rendering correctness (M3/M4/M5, MR-TM-01, CR2-CP-02/03/11/12/25):**
    `with_operator_override(None, None, …)` is now a true no-op instead of fabricating an
    `AVAILABLE` verdict; an operator override no longer survives a source-fingerprint reset;
    `render_city_page` now includes video-only episodes; provider-supplied RSS `<link>` values are
    scheme-validated before reaching an `href`; `admin.html` gained the same `esc()` escaping
    `status.html` already had.
  - **Pipeline/report/run correctness (M1/M7/M8/M9 + misc, CR2-CP-18/19/20/22/23/26/29/35/37/39/
    40/43/45):** `asr_workers: 0` now rejected at config load instead of a runtime
    `ZeroDivisionError`; VTT timestamps round to whole milliseconds before splitting h/m/s (no
    more invalid `SS=60.000`); the alignment quality gate no longer skips on a zero-word result;
    `h16_report` sorts shards numerically past 9; `report.py` routes through the shared UTC-aware
    ISO parser; `run.py` closes its owned `ffmpeg` process in a `finally`; `http.py`'s per-host
    concurrency slot now holds across the buffered body read, not just the initial round trip;
    `materialize_audio` no longer risks a self-deadlock when two episodes in the same call share a
    cache key; `providers.register` rejects a duplicate name instead of silently overwriting; a
    stale ASR transcript key can no longer mask a newly-arrived provider transcript as "done" in
    the workqueue planner.
  - **scripts/ cleanup (CR2-SC-01/05/06/07/08/09/10/12/15/17, MR-SC-06/07):**
    `validate_control_plane.py` now fails (instead of silently skipping) the routing check when a
    backend lacks the introspection method, and mkdir's its `--output` parent;
    `generate_board_cities.py` normalizes stored body names the same way discovery does and flags
    same-run slug collisions instead of misreporting them as pre-existing files;
    `availability_digest.py`'s provider resolve call is now bounded by `--timeout`;
    `compare_timeline_diagnostics.py`'s fixed/worsened counters are now mutually exclusive;
    `prepare_whisper.py` skips already-downloaded files on retry; `spike_r2_cas.py` scopes its CAS
    mechanism-detection to an actual 412, not any client error.
  - **tests/ + workers/ hygiene (CR2-TS-*, CR2-WK-*):** helper threads across `test_resources.py`/
    `test_http.py` are `daemon=True`; several tests now assert what their name/docstring claimed
    (`check_rehost_backlog` actually gets called, `_tick()` is directly callable instead of racing
    a background thread's timing); a shared `write_local_backend_site_config()` helper replaces 4
    copies of the same fixture text; the Cloudflare Worker's test suite gained a
    `WWW-Authenticate` assertion on the missing-bearer case and a plain-GET-without-Range
    happy-path test.
  - Deferred, with rationale recorded in the review docs: the mixed-SHA-pinning half of H6/MR-GH-03
    (→ review/22), `templates/base.html.j2`'s inlined stylesheet (CR2-TM-06, needs a build-pipeline
    change + snapshot regen), the ffmpeg `file`-protocol whitelist (CR2-CP-06, needs per-call-site
    local-vs-remote differentiation), `concat.py`'s stop-budget gating on the legacy-segment fetch
    (CR2-CP-38, reframed by the review itself as a non-urgent efficiency gap), two
    `audio-runner-image.yml`/Dockerfile rows out of this pass's scope (CR2-GH-10/12), the S3
    linearizability test harness (standalone testing-infra project), and the `fork()`
    `DeprecationWarning` in `test_compute_local_process.py` (S5, minor test-only hygiene).

- **The Stage-2 work-lease reaper never actually ran in production, despite `config/site_config.yml`
  saying `work_lease_reaper_enabled: true` since H14b/H14c went live
  ([GH#706](https://github.com/BashfulBits/city-meeting-podcasts/issues/706) §6(b)).** `citypods
  compute reconcile`'s CLI wiring read `site_config.get("work_lease_reaper_enabled", False)` at the
  document root, but the key lives nested under `defaults:` (sibling to `compute_backend`/
  `compute_backends`) — the lookup silently fell back to `False` every run, so the `if cas and
  sweep_work_leases:` gate in `reconcile_compute()` never engaged and `reap_work_leases()` was never
  called. Found while closing out §6(b): a manual raw-ledger audit
  ([#858](https://github.com/BashfulBits/city-meeting-podcasts/pull/858)) turned up 108 leased
  work-lease objects, 90 already past their ~20h TTL, that every scheduled reconcile run since
  2026-07-06 had reported `0 requeued/settled/in-flight` against — `asr-worker-report`'s live lease
  counts looked correct throughout because that path reads the ledger directly for display, with no
  `sweep_work_leases` gate. Fixed to read the flag from `site_config["defaults"]`; added a CLI-level
  regression test (`test_cli_reconcile_reads_work_lease_reaper_enabled_from_defaults_block`) that
  exercises `cli.main(["compute", "reconcile", ...])` against a real YAML file with the flag nested
  under `defaults:`, since every prior test called `reconcile_compute()` directly with
  `sweep_work_leases` passed as a Python argument and so never exercised the config-parsing path
  where the bug actually lived.
- **The weekly `Validate R2/CAS control plane` health check no longer requires a public R2 URL for
  coordination-only validation.** `scripts/validate_control_plane.py` now constructs the R2 backend
  with `require_public_base_url=False`, matching the validator's real role: it exercises only private
  CAS coordination objects on R2, not publicly served artifact URLs. This fixes the scheduled
  workflow regression where a blank `R2_PUBLIC_BASE_URL` made the validator exit before running any
  checks, even though the repo's weekly control-plane health check intentionally uses the
  coordination-only path.
- **Cheap timeline-duration fallback no longer files sub-second padding noise, and large fallback
  mismatches can now self-heal through targeted repair.** GH#798/GH#799 were paired
  `timeline-duration-mismatch` / `timeline-short-coverage` issues from the record-only fallback
  path used when no live hosted-audio stream probe is available. That fallback was still using the
  structural 0.1s EDL tolerance, so normal AAC/sample-rounding deltas below the live
  `rendered-duration-mismatch` issue threshold kept opening operational issues. The fallback now
  uses the same `timeline_finding_min_delta` floor (1.0s by default) for feed-health findings, while
  genuinely large stored EDL-vs-served-duration mismatches stamp `timeline-replan`,
  `audio-rematerialize`, and `transcript-regenerate` repair actions when the explicit repair gate is
  enabled. Repairable timeline feed-health issue bodies now link directly to the Feed health audit
  workflow and list the `timeline_repair=true` / `timeline_repair_cohort` inputs to run. Existing
  sub-second rows should clear on the next audit after this ships; truly stale rows remain visible
  and repairable.
- **External workers and `asr-worker-report` could trust a stale persisted `work.json`, hiding the
  real long-meeting backlog even when the canonical records had durations.** The worker/report path
  had been rotate-reading the persisted manifest directly, so whichever in-Actions lane last rebuilt
  `state/work.json` effectively froze the external queue view until the next rebuild. In live H14d
  validation that made the duration band read `2393 total, 0 over 4.0h, 2393 unknown duration`
  despite most records already carrying `audio.duration_served`. The fix does **not** treat
  `work.json` as canonical for derivable fields anymore: external workers and `report_workers.py`
  now rebuild a fresh manifest from `episodes.json` records, then overlay only persisted
  operational sidecar state (running/backoff/dead state, leases, retry/error/estimate fields). That
  preserves the durable coordination hints without letting stale manifest content suppress the true
  duration-aware queue order. The first post-fix worker report immediately recovered the intended
  view: `2108 total, 91 over 4.0h, 77 unknown duration, max known 10.92h`, with both Beam and
  Modal reporting `backlog long 91`.
- **`audio_duration_served` could fossilize at a pre-repair value and re-file a resolved
  `timeline-duration-mismatch` forever ([GH#847](https://github.com/BashfulBits/city-meeting-podcasts/issues/847),
  [GH#849](https://github.com/BashfulBits/city-meeting-podcasts/issues/849)).** The field is only
  written by the encode path (on a fresh upload) and by ASR; when a post-repair episode's audio
  object was reused rather than re-encoded and ASR hadn't (re)run, neither writer fired, so the
  stored value never advanced past whatever it was before the repair — and the daily no-probe
  audit trusted it indefinitely. Separately, both writers probed the MP4 container's advisory
  `format.duration` rather than the exact audio-stream sample clock; that field legitimately
  disagrees with the played audio by up to ~1s (AAC/`mvhd` rounding), which is what let a benign
  sub-1s band form in the first place. Both writers (`AudioStage` finalize, ASR's served-duration
  refresh) now probe the stream-sample clock (`duration_ts * time_base`, falling back to the
  container only when stream timing is absent) via a new `_probe_served_duration_secs`, so the
  stored field can't drift from the timeline-audio audit's own measurement. `check_timeline_integrity`
  also now self-heals a stale `audio_duration_served` in place whenever a run actually probes the
  hosted object and `--persist-timeline-integrity` is set — the same bounded, audit-owned write
  path used for repair blocks — so an already-repaired episode's fossil clears on the next
  diagnostics-enabled audit instead of waiting on an unrelated re-encode/ASR pass.
- **The GH#849 self-heal never actually persisted** — `check_timeline_integrity` corrected
  `ep.audio_duration_served` on the transient `Episode` object, but `audit_city` only ever copied
  the `integrity` block back into the saved record, not the served-duration field, so the
  correction was silently discarded the moment the audit returned. Extracted the write-back into
  `sync_timeline_integrity_mutations`, which now copies back both fields, and added direct tests
  for it so this can't regress unnoticed again.
- **Same uid, different `audio_key`/`audio_spec_hash`/`audio_duration_served`/integrity across two
  feed shards ([GH#850](https://github.com/BashfulBits/city-meeting-podcasts/issues/850)).** A
  combined feed and its per-board siblings are meant to share one `sources/<source_key>/episodes.json`
  store (`source_key()` deliberately ignores `body`), but `config/feeds/fort-worth-tx.yml`'s
  `feed_urls` list had been missing one `view_id` since the file was created — silently hashing
  the combined feed to a different `source_key` than its 17 per-board siblings (fixed; all 18
  Fort Worth feeds now agree). Once split, `AudioArtifactCache.canonical_source` (GH#421) only
  synchronizes a shared uid's audio fields across the two stores at the moment both need a fresh
  encode/credit in the very same run — a later run touching only one of them leaves the other
  stale indefinitely with nothing to reconcile it. Added `reconcile_cross_source_audio`: after
  every city is audited, it groups sources by `city_entity`, finds any uid present in more than
  one store whose audio-owned fields disagree, and (when `--persist-timeline-integrity` is set)
  corrects the stale copies to match a canonical one — preferring whichever copy this run's live
  probe classified `ok`, falling back to the newest `audio_encode_time`, and leaving genuinely
  ambiguous cases unresolved (with a `cross-source-audio-divergence` finding) rather than
  guessing. A whole-catalog scan found Fort Worth was the only city with this specific
  majority-consensus-with-one-outlier config pattern; no other city needed the config fix.
- **Cross-source-shard reconciliation didn't cover the field that actually caused #850's audio
  divergence ([GH#854](https://github.com/BashfulBits/city-meeting-podcasts/issues/854)).**
  `reconcile_cross_source_audio`'s equality check only hashed audio+integrity fields, so a uid
  whose audio had already converged but whose `chapters`/`chapters_basis`/`timeline` still
  disagreed across two feed shards was silently treated as "already converged" — masking the root
  cause: `TimelineStage`/`ChaptersStage` plan once per source-key store and never recompute
  ("chapters don't change once set"), so two stores sharing one physical uid can independently
  derive different chapters/timeline for it, which is what produces a different `audio_spec_hash`
  (and thus a different independently-encoded `audio_key`) on each side in the first place. Added
  `chapters`/`chapters_basis`/`timeline` to both the divergence-detection signature and the
  canonical-copy write-back, using the same canonical-selection rule already established for the
  audio fields (live-probe `ok` wins, else newest `audio_encode_time`). Runs inside the same
  existing audit pass, so it heals already-divergent uids on the next `--persist-timeline-integrity`
  run with no separate backfill, and durably prevents future re-divergence (e.g. after a planner
  version bump lands on only one shard) instead of the #850 fix having to keep correcting the same
  symptom forever.
- **Work-manifest persistence dropped `duration_hours`, making 100% of the feed-visible
  transcript-asr backlog read as unknown-duration.** `_workitem_to_dict` / `_workitem_from_dict`
  serialized every `WorkItem` field *except* `duration_hours` — a computed ordering input (from
  `audio.duration_served`), not one of the inert reserved fields. `build_manifest` set it correctly
  in memory, but `save_manifest`→`load_manifest` silently reset it to `0.0` on every round trip, so
  every consumer that reads the persisted `state/work.json` (the `long_first` comparator, the
  `asr-worker-report` duration band) saw *unknown duration* for the entire backlog even though the
  records carried a real served duration (confirmed by the pending-unknown diagnostic: 2292/2391
  sampled records had `audio.duration_served` populated while the manifest reported them all as 0h).
  This is what made `long_first` float nothing and kept the duration band pinned at 2393/2393
  unknown across every rebuild. `duration_hours` now round-trips; the manifest self-heals on the
  next `build_manifest`+`save_manifest` (no backfill needed — it is rederived from records each run).
- **Owned-block merge: a better remote plan no longer silently drops an owning lane's just-written
  artifact.** `_preserve_remote_planning_if_better` (part of `merge_preserving_foreign`) overwrote
  *all* artifact blocks — including `transcript` — from remote whenever remote's timeline/source
  planning rank was strictly better than the pushing worker's snapshot, bypassing the
  `protected`/`owned_uids` scoping the rest of the merge respects. When remote had no value for that
  block, it was popped. Surfaced on GH#831's first long ( ~6.6h ) Modal canary: the worker reported
  `completed: 1` and its VTT/words artifact was uploaded, but the record showed `transcript: null` —
  a permanent, invisible loss, because the lease reaper infers *done* from artifact presence while
  nothing reconciles the empty record block. The preservation path now only *replaces* an owned
  block when remote has a truthy (fresher) value for it — the legitimate stale-container-audio →
  remote-decoded-audio case — and never *drops* one the run just produced; non-owned (`protected`)
  blocks and planning fields keep the original replace-or-drop behavior.
- **External worker never persisted its transcript record: an orphaned `return` made the
  `push_records_merged` call dead code.** `_run_transcribe_item` (Modal/Beam pull worker) wrote the
  transcript block into the worker's *local* `state_dir` (`save_records`) and then hit `return
  adopted` — placed directly *above* the `push_records_merged` that durably commits the owned block
  to canonical storage, so the push never executed. The VTT/words artifact still uploaded via
  `put_file`, but the record's `transcript` block only ever lived on the ephemeral worker
  filesystem, discarded when the function exited — so *every* external transcription since the
  regression (PR #824, 2026-07-05) landed its artifact but silently lost its record block, the same
  invisible loss the owned-block-merge fix above guards against but one layer earlier (the guarded
  push was simply never reached). This is why fresh completions kept reading back as un-transcribed
  and needed `reclaim-transcript`. The `return adopted` now runs *after* the push; a regression test
  asserts `push_records_merged` is invoked (with `owned_uids` scoping) on both the fresh-transcription
  and adopted branches. Affected episodes are recoverable via `reclaim-transcript --write` — the
  artifacts were never lost.
- **Modal and Beam model-bake image-build steps hit HF Hub unauthenticated, risking a rate-limited
  build on rebuild ([GH#811](https://github.com/BashfulBits/city-meeting-podcasts/issues/811)).**
  Neither `modal.Image.run_commands()` nor Beam's `Image.add_commands()` inherits the provider
  runtime-secret bundle — that binding only exists at function-runtime (Modal's
  `@app.function(secrets=...)`, Beam's `@schedule(secrets=...)`), not during image build — so the
  `snapshot_download()` call that bakes the pinned Whisper model logged HF Hub's anonymous-request
  warning on both providers' first live deploy. Both builds still succeeded (the model repo is
  public), but a busy-period anonymous rate limit could fail a future rebuild triggered by a
  dependency bump or model-revision change. Fixed by threading `HF_TOKEN` into the build step
  itself: Modal's model-bake `run_commands()` now passes
  `secrets=[modal.Secret.from_name(SECRET_NAME)]` (the same `citypods-modal-worker` bundle used at
  runtime), and Beam's image chain adds `.with_secrets(["HF_TOKEN"])` before `add_commands()`.
  `huggingface_hub` picks up `HF_TOKEN` from the environment automatically, so no other code
  changed. Non-blocking, additive fix — no behavior or pipeline changes otherwise.

### Added

- **`asr-worker-report`'s `--recent N` / `recent` workflow input.** The aggregated worker-telemetry
  counts (success/failed, peak RSS/VRAM) never retained *which* episode a completion was — surfaced
  during live H14b/H14c canary validation ([#706](https://github.com/BashfulBits/city-meeting-podcasts/issues/706))
  when a completed run's log gave no way to identify the claimed episode for a post-canary spot-check.
  `report_workers.py --recent N` (or the workflow's `recent` `workflow_dispatch` input) now also lists
  the last N raw telemetry samples — `backend`, `source_key`/`episode_uid`, `outcome`,
  `duration_hours`, `elapsed_seconds`, `finished_at` — reusing fields `_append_telemetry_sample`
  already wrote per-sample; no new storage writes. Defaults to `0` (unchanged report).

- **`asr-worker-report` manifest-freshness and `long_first` backlog-composition diagnostics.**
  Two canary sessions were spent trying to reason about whether `long_first` had "taken effect" by
  cross-referencing GitHub Actions run *start* times against the config merge — which gave a wrong
  answer once (a job starting after the merge can still finish, and rebuild `state/work.json`, well
  after a canary run in between already read the stale pre-merge manifest). The report now reads
  `state/work.json`'s own last-modified time directly from storage (`manifest_last_modified`, an
  exact-key list, not a broad scan) instead of inferring freshness indirectly. It also reports
  `transcript_asr_duration_band` — of the current feed-visible/queued transcript-asr backlog
  (exactly `external_worker.py`'s own candidate filter), how many exceed
  `asr_local_max_duration_hours` (what `long_first` actually floats), how many have unknown
  duration (can never be floated regardless of true length), and the max known duration — so "why
  didn't a canary land on a long meeting" is answered by one report call instead of a live-canary
  guessing game.

### Changed

- **`long_first: 4` enabled in `backlog_priority` — external-required (>4h) transcript work now
  drains first.** Recordings over `asr_local_max_duration_hours` (4h) can only be transcribed by the
  capped external GPU tier (the in-process backend refuses them), so with recency-only ordering a
  steady stream of short episodes could starve them indefinitely. `long_first` floats the >4h
  transcript band ahead of `recency`, catalog-wide. It never reorders `audio`
  (`workqueue.DURATION_AWARE_WORK_CLASSES` excludes it), and the local ASR lane simply defers the
  floated >4h items at preflight (a cheap, pre-download duration check) — so local throughput on
  short meetings is unchanged; only the ordering the external workers see changes. Also lets a
  `max_claims`-elevated canary walk into the long band to validate long-audio + lease renewal.

### Added

- **External-worker adopt/renewal log lines.** The pull worker now prints `[external-worker] adopted
  <source>/<uid>` when it reconciles an already-present artifact instead of transcribing, and
  `[external-worker] lease renewed <source>/<uid> expiry=…` (or `… renew skipped … (no longer held)`)
  each time the renewal thread fires during a long inference. Renewal success was previously silent,
  making it unobservable in a live canary; the interval is now a `_renew_interval()` method so tests
  drive the renewal thread deterministically without a real long transcription. New tests cover the
  renewal-thread wiring and the budget-decline → abandon-to-`queued` path.

### Fixed

- **Pull-worker `max_claims` counts only new transcriptions, not adopted items.** The claim loop
  (`compute/external_worker.py`) incremented `claimed` and checked `max_claims` at lease acquisition —
  before the transcribe path discovers whether the item's ASR artifacts already exist. An
  already-transcribed item that got re-claimed (stale `work.json`, or a prior owner that uploaded then
  crashed before recording) was *adopted* (state reconciled, no GPU work) yet still consumed a
  `max_claims` slot and ended the run, so a manual `max_claims=1` canary would adopt the head-of-queue
  item and stop instead of transcribing a fresh one (surfaced smoke-testing the Modal worker:
  `completed: 1` but `peak_gpu_vram_used_bytes: 0`). `max_claims` now caps new transcriptions:
  adopted items increment a distinct `adopted` summary counter, don't consume a slot, and the loop
  scans past them. A new `max_scan` bound (default `max_claims + 50`; overridable via
  `CITYPODS_WORKER_MAX_SCAN` or the per-backend `site_config` `max_scan`) keeps a fully-stale manifest
  from making one run walk the entire queue. Failed attempts still consume a slot (real work / budget).

- **`S3CompatibleStorage` normalizes a bare-host `endpoint_url`.** First live Beam
  (H14c) scheduled run crashed in `b2_from_env()` — `boto3.client(endpoint_url=...)` raises
  `ValueError: Invalid endpoint` when the URL has no scheme. The Beam secret for `B2_ENDPOINT` had
  been set to the bare host (`s3.us-west-002.backblazeb2.com`), unlike the GitHub Actions secret of
  the same name which includes `https://` — the two secret stores are populated independently, so
  they silently drifted. `_region_from_b2_endpoint()` already tolerated a missing scheme (its
  `split("://")` is a no-op without one), which masked the gap until boto3's stricter endpoint
  validation hit. `S3CompatibleStorage.__init__` now prepends `https://` when `endpoint_url` has no
  `://`, so a bare-host secret in any backend's env store no longer takes down the worker.

- **H11d deploy resilience: `deploy.yml` retries `actions/deploy-pages` on transient GitHub Pages
  backend failures.** Two scheduled/push `Build & Deploy` runs on 2026-07-05 failed at the deploy
  step with GitHub's generic `Deployment failed, try again later.` after an otherwise-clean render
  (this repo's `pages` concurrency group already prevents self-inflicted races, and neither failure
  overlapped another Pages deploy) — a known intermittent backend hiccup in `actions/deploy-pages`
  itself. The deploy step now retries up to 3 attempts total with backoff (15s, then 30s) before
  failing the job, so a single transient GitHub-side error no longer reds out an otherwise-good
  build. See [review/11 H11d](review/11-technical-design-roadmap.md).

### Added

- **Beam worker: resolve pinned deps/model locally instead of referencing build-time repo files (GH#816/#818).**
  Beam's remote image build has no access to local repo files (confirmed against the installed SDK:
  `Image.add_python_packages()` given a file path reads it locally, before anything reaches Beam's
  backend — there is no Modal-style `add_local_dir()` build-time equivalent). `beam_app.py` now reads
  `constraints/asr.txt` and `citypods/asr.py` on the machine invoking `beam deploy` and bakes the
  resolved `package==version` list and HF model repo/revision into the image spec as literal values;
  `add_local_path("citypods/")` is kept for what it actually does — staging the package for the
  deployed function's own runtime import. `scripts/check_dependency_policy.py`'s external-worker
  guard was sharpened to flag only an actual hardcoded version (`pkg==x`/`pkg>=x`), not a bare
  package-name selector key with no adjacent version (the new pattern this fix relies on).

- **Beam external transcription worker pins dependencies + model to the runner (GH#277, part of #804).**
  Same parity as the Modal worker, applied to `scripts/compute/beam_app.py`: the hand-maintained
  package list is replaced with `pip install '.[storage,asr-transcribe]' -c constraints/asr.txt` (same
  pinned versions as the runner, no torch), a digest-pinned CUDA 12 + cuDNN 9 `base_image`, and the
  pinned Whisper model baked into the image via `ASR_MODEL_PATH`. Stacked on GH#276; validated on live
  bounded single-recording Beam test runs.

- **External worker resource telemetry (GH#276/GH#277).** Shared worker code
  (`citypods/compute/worker_telemetry.py`, `external_worker.py`) records per-claim RSS / GPU-VRAM
  peaks with backend, model, compute type, device, GPU type, and outcome, persisted to a single R2-CAS
  object (`state/asr_worker_telemetry.json`) and surfaced in `asr-worker-report`. Applies to both the
  Modal and Beam workers (it lives in the shared `run_worker` path). Telemetry failures never fail
  transcript work.

- **Modal external transcription worker pins dependencies + model to the runner (GH#276, part of #804).**
  `scripts/compute/modal_app.py` replaced its hand-maintained `>=` dependency list with
  `pip install '.[storage,asr-transcribe]' -c constraints/asr.txt` — the exact same versions
  (`faster-whisper`/`ctranslate2`/`av`) the in-Actions transcribe lane uses, resolved from the
  pyproject extras (no duplicate list; enforced by `scripts/check_dependency_policy.py`), and without
  torch (the `asr-transcribe` extra excludes `stable-ts`). The image base moved to a digest-pinned
  **CUDA 12 + cuDNN 9 runtime** (provides ctranslate2's cuBLAS/cuDNN on GPU and is forward-compatible
  with a future torch-based diarize step), and the **pinned Whisper model revision is baked into the
  image** (fast cold start, same bytes as the runner via `ASR_MODEL_PATH`). The canonical model
  repo+revision constants moved to `citypods.asr` so the runner (`prepare_whisper.py`) and the worker
  share one Renovate-tracked source. First deployment — to be validated on bounded single-recording
  test runs. Beam (GH#277) follows the same pattern.

- **Hugging Face Whisper models are pinned to explicit commit revisions (GH#498).**
  `scripts/prepare_whisper.py` downloaded via mutable `main` on both the direct-CDN and
  `snapshot_download` paths, so model bytes could drift silently while `asr_spec_hash()` still
  treated the recipe as unchanged. Both paths now pin `HF_PREFERRED_REVISION` /
  `HF_FALLBACK_REVISION` commit SHAs, logs show `repo@revision`, and the B2 mirror prefix is
  revision-scoped so a future bump lands under a fresh prefix instead of overwriting the old bytes.
  Pinning the current revision is a reproducibility no-op — **no `ASR_PIPELINE_VERSION` bump and no
  transcript reprocessing**; a later intentional revision bump decides invalidation separately
  (review/22). Renovate surfaces upstream revision changes for Dashboard approval.
- **Repository dependency pinning & update policy (GH#498, GH#734).** New normative contract in
  [`review/22`](review/22-dependency-and-reproducibility-policy.md): pins are the default for
  reproducible builds, and Renovate opens PRs so they do not stall past security/beneficial updates.
  Foundation landed: compiled hash-pinned Python `constraints/*.txt` (source of truth for CI, the
  runner image, and the external workers) with a `lock.yml` compile workflow and a `ci.yml` drift
  gate; all third-party GitHub Actions pinned to full commit SHAs and unified to the current tips
  (GH#734); `.github/renovate.json5` with a light-touch two-lane flow (hygiene auto-PRs; a
  Dependency-Dashboard approval gate + per-source `dep-bump-smoke` for output-affecting bumps);
  `scripts/check_dependency_policy.py` CI guard; and the "adding a dependency" contract in
  CONTRIBUTING/AGENTS. Pure pinning is a reproducibility no-op — no pipeline-version bump, no artifact
  reprocessing. HF model-revision pinning (GH#498) and external-worker (Modal/Beam) parity follow as
  their own PRs.
- **Production media fetches now have a size ceiling before ffmpeg reads a remote source
  (issue #497).** `citypods/media.py:_download_audio()` and the direct-remote render paths
  (identity render, multi-source concat fallback) previously handed ffmpeg a remote URL with no
  byte cap at all — `MAX_RESPONSE_BYTES` only ever covered feed/JSON/HTML fetches through
  `requests`, not media bytes ffmpeg reads directly via libavformat. A new
  `citypods.http.preflight_media_size()` issues a `HEAD` (falling back to a ranged `GET` for CDNs
  that reject/ignore it) before any ffmpeg process starts; a source that honestly discloses a size
  over the new `source_media_max_bytes` config ceiling raises `MediaSourceTooLargeError` and is
  never retried by falling back to an unguarded direct stream — it lands in the normal
  materialize-failure/backoff path instead. Unverifiable ("unknown") sizes are logged and allowed
  through, since ffmpeg's own fetch can't be bounded after the fact. `audio_encode_timeout_minutes`
  (the existing per-encode wall-clock cap) is recalibrated from 45 to 360 minutes and
  `source_media_max_bytes` defaults to 54 GB, both derived from a conservative 12-hour
  longest-meeting ceiling (see the comments in `config/site_config.yml` for the full derivation).
  `scripts/probe_granicus_worker.py`'s production-encode check now inherits this same guard instead
  of its own probe-only `--full-download-max-mib` cap. A new `citypods.audit.check_media_too_large`
  feed-health check files one always-visible finding per rejection (never folded into aggregate
  backoff noise), since this should be rare and each occurrence needs a human to verify the meeting
  and decide whether the cap needs raising.
- **Timeline/audio diagnostics probe MP4 headers instead of downloading whole episodes.** When
  `timeline_diagnostics=true`, `check_timeline_integrity` now defaults to a header-only probe that
  range-reads just an episode's `ftyp`/`moov` boxes (`StorageBackend.get_range`, implemented for
  S3-compatible and local storage) instead of downloading the full hosted `.m4a`. Every hosted
  episode is written `-movflags +faststart`, so `format.duration` and the stream's
  `duration_ts`/`time_base` live entirely in `moov` — ffprobe never reads `mdat` for these fields
  either way, so this yields identical values at a fraction of the bytes (verified against a full
  download for both short and multi-hour synthetic fixtures in `tests/test_media.py`). As a
  standing guard against that assumption ever breaking for a real file, any episode the header
  probe flags as non-"ok" is automatically re-measured with a full download
  (`probe_audio_full`); the full read supersedes the header read for the actual finding/repair
  decision, and a new `timeline-audio-probe-divergence` finding fires if the two disagree beyond
  float noise.
- **Feed-health audit returns to the cheap default path while audio queued work gains UID-level
  evidence.** The audit workflow no longer downloads and ffprobes every hosted audio object on every
  scheduled/default run just to emit the timeline canary artifact; full `timeline-audio-integrity`
  diagnostics are now opt-in via `timeline_diagnostics=true` and still forced when
  `timeline_repair=true` needs persisted repair rows. Audio materialization deferrals now log
  `[enrich] audio materialize deferred ... uid=... reason=...` and carry reason counts/samples into
  the run summary, so a lingering `queued` count can be tied back to specific UIDs.
- **Correction: timeline/audio canary repair is now decoded-only and fails closed (GH#702).**
  The canary stamp still forces targeted `timeline-replan` / `audio-rematerialize`, but a healthy
  `status="ok"` now clears or ignores stale repair actions so resolved episodes stop re-keying.
  `SilencePlanner` resolves media through `SourceCache`, runs `detect_silences` on the local cached
  file only, and no longer falls back to container, provider, or stream-sample duration when the
  decoded duration is missing. Cache/decode/degenerate failures defer as typed timeline reasons
  (`deferred_cache_unavailable`, `deferred_decode_unavailable`, `deferred_degenerate_timeline`) with
  timeline-specific materialization backoff; `AudioStage` skips same-run timeline deferrals so stale
  timelines cannot be credited or encoded. This supersedes the earlier fallback-tier language below:
  non-decoded clocks are diagnostic for this planner, not planning authority.
- **Correction: the rendered-duration survivors were still selecting source spans on raw PTS
  (GH#702).** The run 5 → run 6 audit artifacts showed the prior fix only partially converged:
  9/63 original repair-cohort UIDs fixed, 54/63 still `rendered-duration-mismatch`, with nearly every
  survivor showing a changed `timeline_digest` and `audio_key`. That proved the repair lanes were
  firing and the planner had moved from `duration_basis="container"` to `"decoded"`, but the renderer
  was still not using the same clock for selection. Root cause: `_build_streaming_single_source_filter`
  applied `asetpts=N/SR/TB` **after** `aselect`, so the final served output was left-packed but the
  selector still compared compacted EDL boundaries against raw source PTS. A source with a 2s PTS gap
  therefore rendered a 10s EDL as ~8.056s. The streaming filter now rewrites PTS to the contiguous
  decoded-sample clock before boundary framing / `aselect`, and keeps the post-select reset that packs
  retained samples onto served time. A synthetic PTS-gap regression now renders a 10s EDL as 10.0s.
- **Correction: the "decoded audio-stream end" fix below did not converge in production — fixed by
  resetting the decode pass to a sample-index clock before measuring it (GH#702).** A before/after
  production audit of the repair cohort showed 0/56 survivors improved despite genuine re-encodes and
  re-planned EDLs for many of them. Root cause: ffmpeg's `time=` progress field is a
  **presentation-timestamp clock, not a decoded-sample-count clock** — it carries forward any PTS
  discontinuity in the source (a stream splice, an ad-insertion boundary, a dropped HLS segment) as if
  the gap were real elapsed audio, so it overstates by exactly the gap size and lands on the same value
  as the (also PTS-based) container `Duration` header — confirmed bit-identical for the three largest
  survivors, one of which (`media_kind="direct"`) isn't even HLS, ruling out segment loss as the
  mechanism. `detect_silences` now prepends `asetpts=N/SR/TB` ahead of `silencedetect`, so its `time=`
  reading and silence boundaries are measured on a contiguous sample-index clock. A pure per-frame
  timestamp rewrite at the native rate — no resampling, no second decode pass, a no-op on a source with
  no discontinuity. Reproduced directly: a constructed 10s file with a deliberate 2s forward PTS jump
  read `time=12.0x` unfixed (matching its container header) and `time=10.06s` fixed. The follow-up above
  makes the renderer's selector use that same pre-select clock.
- **`SilencePlanner` now anchors the single-file EDL on the *decoded* audio-stream end when no
  stream-sample clock is exposed, closing the GH#702 `rendered-duration-mismatch` survivor gap.** PR
  #704 made the planner prefer ffprobe's stream-sample duration over the container header, but for the
  exact sources that overstate their audio — HLS manifests and fragmented MP4 — ffprobe exposes no
  stream-level `duration_ts`/`time_base`/`duration`, so `_probe_stream_sample_duration` returns `None`
  and the planner fell straight back to the container header. Those episodes therefore re-planned (even
  under a forced `timeline-replan` flag or a version bump) onto the *same* over-claiming EDL — identical
  `timeline_digest`, identical short rendered file — so the repair cohort never converged. The
  `silencedetect` pass already performs a full `-vn` decode, so its final `time=` progress timestamp is
  the real audio-stream end; `detect_silences` now returns that decoded duration alongside the container
  header, and the planner uses it as a `duration_basis="decoded"` tier between `stream-sample` and
  `container`. Re-planned survivors now produce a corrected (shorter) EDL the renderer matches, and the
  audit artifact shows `source_duration_bases=["decoded"]` instead of `["container"]`. No second media
  pass; the container header remains the honest fallback when even the decode end is unparseable.

### Fixed

- **Withheld/dead episodes no longer file noisy `rendered-duration-mismatch` tickets, and get a
  flat ~30-day recheck lifecycle (GH#795).** Once an episode's media is withheld — silent/quarantined
  (`confirmed_empty`) or unreachable (`missing`/`invalid`) — the stale hosted object no longer
  represents anything served, so the timeline-audit now classifies it as terminal `media-withheld`:
  no finding, no repair, no integrity stamp, and it skips both the full-download reconciliation and
  the cheap stored-field duration checks (`check_enclosures` also skips withheld). Separately, a
  **confirmed-dead** episode now polls on a **flat 30-day cadence** (`confirmed_dead_recheck_due`,
  anchored on the availability verdict's `last_check`) instead of the exponential #120 backoff — a
  recheck that stays dead just sleeps another full interval with no new cooldown escalation or ticket;
  `suspected_empty` keeps the exponential ramp so it can reach its second silent confirmation quickly.
  A **repair flag bypasses the exponential #120 backoff** in `TimelineStage` so a flagged
  transient/broken-EDL episode re-plans immediately (those flags clear via the post-repair audit,
  which owns the integrity block). For **confirmed-dead** media the flat gate deliberately takes
  precedence over the flag: the integrity/repair block is audit-owned and the audio lane preserves
  it from remote on push, so a lane-side clear cannot persist — letting the flag bypass the flat gate
  would re-download a quarantined episode every run. Anchoring the flat cadence on the
  audio-lane-owned `media_availability.last_check` keeps it self-managing (recheck ≤ every 30 days)
  without needing to clear the flag.
- **Scoped state pushes no longer regress repaired timeline plans back to stale container-basis
  records.** `push_records_merged` already re-read remote state to preserve sibling artifact blocks,
  but timeline/source planning metadata lived in the unprotected whole-record body. A long-running
  audio or ASR shard that started before a repair could therefore finish later and overwrite a remote
  `duration_basis="decoded"` plan with its older local `container` or missing-source plan, while still
  preserving enough artifact data to make the feed look partially repaired. The merge now ranks
  planning metadata by timeline version and source duration basis, preserves the fresher remote
  planning fields when they are strictly better, and keeps the matching remote artifact blocks so stale
  local artifacts computed against the old EDL cannot be attached to the newer plan.
- **A B2 connectivity blip on one `state/` key no longer fails the whole Build & Deploy run.**
  `pull_state()` restores every object under `state/` from the durable bucket at build start;
  `S3CompatibleStorage.get_file()` already retried transient connection errors in-process, but once
  those retries were exhausted it re-raised, so a single key that kept timing out (Build & Deploy
  runs #452-455 each failed on `boto3.exceptions.RetriesExceededError` inside `download_file`)
  crashed the render-only deploy outright — even though render "must always finish so the deploy
  isn't gated" and the bucket is meant to be a self-healing cache. `pull_state()` now catches the same
  connectivity-level exceptions (`storage.s3.transient_download_errors()`, hoisted out of
  `get_file()` so both call sites share one definition), logs a warning, and keeps whatever local copy
  already exists for that key instead of aborting — the bucket resyncs it on a later run that can
  reach it. A real (non-transient) error, e.g. a 403 from rotated/invalid credentials, still
  propagates and fails the build loudly.

### Changed

- **Stage-2 work-lease reaper enabled now that H14b/H14c are live (GH#706 §4).**
  `config/site_config.yml`'s `work_lease_reaper_enabled` flips from `false` to `true`: the per-item R2
  lease ledger the Modal/Beam pull workers claim against was dormant (and its sweep skipped as
  pointless backlog-scaled GETs) until those workers existed. With H14b (#807) and H14c (#808) merged,
  `compute reconcile` now sweeps it — a crashed worker's claim is reclaimed/requeued instead of the
  ledger going unswept.

- **`audit_feeds.py` consolidates feed-health GitHub issues from one-per-feed to one-per-check.**
  Filing a separate issue for every `(feed, check)` pair meant a single systemic regression (e.g. a
  code bug affecting every feed's timeline check) could open dozens of near-duplicate issues in one
  run. Every check now files a single issue covering all affected feeds — the title shows a live
  `N feed(s) [across M cities]` count, and the body lists every affected feed with how long it's
  been failing (tracked in a hidden JSON state block in the issue body, not an external file) plus a
  representative example. `meetings-url-dead`/`meetings-url-changed` stay one-issue-per-city, since
  each is a genuinely distinct problem needing a specific human to fix a specific city's YAML.
  Issue matching now uses a hidden `<!-- citypods:feed-health:key=... -->` marker in the body
  instead of the title, so the title can change every run without breaking run-to-run
  create/update/close reconciliation. A visible comment posts only when the affected-feed *set*
  changes (a feed newly failing or clearing), not on every cosmetic body refresh (e.g. a "since Nd
  ago" day count ticking over) — the second-order goal being that fixing the "many issues" chattiness
  doesn't just relocate it into "many comments on one issue." Every check's body also gained
  substantially more verbose causes/resolution guidance specific to that check.
- **`work_leases.py` gains a public `scan_offset`/`ordered_candidates` ordering primitive, extracted
  from `run_claim_loop` (review/18 §4).** The H14b Modal pull-worker prototype (unmerged) needed
  budget-gating/lease-renewal/retry `run_claim_loop` doesn't have, so it composed its own loop directly
  on the `claim`/`release`/`renew` primitives — but reimplemented the scan-offset rotation by reaching
  into `work_leases._scan_offset` rather than sharing it. `scan_offset`/`ordered_candidates` are now
  public and generic over candidate shape, so any worker that builds its own loop (instead of calling
  `run_claim_loop`) shares the rotation logic instead of re-deriving it. Docstrings on `run_claim_loop`,
  the module header, and review/18 §4.3/§6 now spell out precisely what `run_claim_loop` is missing
  (external-budget gating, lease renewal, retry) and flag the in-Actions push→pull migration
  (review/18 §6 step 4) as the moment to fold those in as shared hooks instead of writing a third loop.
- **New `long_first: N` backlog-priority comparator prioritizes the catalog's long-meeting transcript
  backlog ahead of everything else (review/12 §H5).** Once an episode exceeds
  `asr_local_max_duration_hours`, the in-process ASR backend refuses it outright
  (`stages._asr_local_duration_eligible`) — the capped external GPU free tier (H13/H14) is its only
  path to ever being transcribed. With no duration awareness, a steady stream of short episodes (which
  have a working local fallback) could keep consuming that scarce dispatch/claim budget in arrival
  order while long ones starved behind them indefinitely. `long_first` is a binary bucket (same shape
  as `recent_first`) scoped to transcript-producing work classes only — `audio` items are never
  reordered. Bare `long_first` (no params) resolves to the site's configured
  `asr_local_max_duration_hours` so the two boundaries can't silently drift apart; an explicit value
  overrides it. Fixed a latent gap found while adding this: `_materialize_set` unconditionally labelled
  every stage's ordering `WorkItem` `work_class="audio"`, which would have silently neutralized any
  work-class-scoped comparator for local ordering and the live H14a push-dispatch order (only the
  separately built `work.json` manifest the H14b/H14c pull workers also read would have seen it);
  `TranscriptStage` / `ProviderTranscriptDiarizeStage` now pass their real work class. Accepted
  tradeoff: a hard catalog-wide drain — one pathological multi-hour backlog can deprioritize all
  short-meeting transcript throughput until it clears; no reserved-capacity split is implemented.
- **`SilencePlanner.version` bumped 2→3 to re-plan every single-file silence EDL on the stream-sample
  clock (GH#702, PR6).** This re-trims the whole single-file silence catalog onto the corrected source
  clock, eliminating the last container-basis EDLs. Because `Timeline.version` is part of
  `timeline_digest`/`audio_spec_hash`, this re-encodes **every** single-file silence episode (and
  regenerates transcripts), not only the gap-affected cohort — a deliberate but large cost. All four
  GH#702 PR6 merge thresholds were confirmed before enabling: PR2–PR5 have run in production; a
  post-GH#795 full-catalog audit shows zero `rendered-duration-mismatch` survivors (stronger evidence
  than the cohort-scoped comparison the gate originally called for); the re-encode cost is accepted;
  and both stragglers (Dallas, Pflugerville) resolved on their own — Dallas now only shows ordinary
  `container-duration-drift`, and Pflugerville's `missing-audio-key` row resolved into the GH#795
  withheld-media lifecycle (`media-withheld`, `confirmed_empty`). See review/20.
- **The rendered-vs-EDL duration audit uses a 0.5s classification floor, separate from the 0.1s
  structural tolerance (GH#702, PR5).** A clean re-encode legitimately differs from the EDL sum by AAC
  priming/padding plus per-cut sample rounding (~0.1–0.4s) with no cue-integrity problem; classifying
  that band as `rendered-duration-mismatch` produced a long tail of sub-finding artifact noise. A new
  `_RENDERED_DURATION_TOLERANCE` (0.5s) cleanly separates padding noise from genuine drift (cohort
  divergences are ≥1s) while leaving the 1.0s finding/repair thresholds and structural checks untouched.
  review/20 gains an operator remediation runbook for the already-broken cohort and the Dallas /
  missing-audio-key stragglers.
- **Single-source many-cut timelines always render via the bounded-memory streaming filter, with an
  OOM guard on the generic fan-out (GH#702, PR4).** `_build_streaming_single_source_filter` is now
  attempted regardless of `audio_processing_profile` (loudnorm is appended to its output on the legacy
  path), so the OOM-prone single-source `atrim`-fan-out in `build_filter_complex` can no longer be
  reached through the empty-profile branch. If such a shape ever does reach the generic graph the render
  raises `StreamingFilterBypassedError` rather than risking the RSS-growth OOM that motivated the
  streaming graph. `build_filter_complex` is retained for its legitimate uses — multi-source concat
  assembly/fallback and intro/outro inserts.
- **`audio_duration_served` is now the probed hosted-stream duration, never the EDL sum (GH#702,
  PR3).** The post-encode/ASR/reuse paths no longer overwrite the measured duration of the actual
  hosted object with the EDL total (`_backfill_served_duration` / `_refresh_served_duration_from_audio`
  are fill-when-missing / probe-first), so a render that disagrees with its EDL stays visible to the
  audit instead of being masked. The RSS `<itunes:duration>` for audio feeds now advertises this
  served duration (a trimmed episode's real played length) instead of the longer source duration. The
  cheap stored-field `timeline-duration-mismatch` / `timeline-short-coverage` checks defer to the
  precise live `rendered-duration-mismatch` probe when one is supplied, so a broken slug is filed once.
- **`SilencePlanner` now plans single-file silence EDLs against the source's audio stream-sample
  clock, not the container `Duration` header (GH#702, PR2).** When a source's container overstates its
  audio (HLS manifests, or a direct MP4 whose video stream outlasts its audio), anchoring the
  trailing-silence test and the final keep-span on the header made the renderer hit EOF early, so the
  rendered file came out shorter than the planned EDL — the single-file `rendered-duration-mismatch`
  class. The planner now ffprobes `duration_ts * time_base` (mirroring `SwagitConcatPlanner`, which
  already used this basis) and records `duration_basis="stream-sample"`, falling back to the container
  header then the provider duration. Re-planned episodes get a corrected EDL that the renderer matches.
- **The EDL (cue) clock now derives from a single `timeline.edl_duration` primitive (GH#702, PR1).**
  `media._served_duration`, `stages._edited_timeline_served_duration`, and `audit._timeline_duration`
  previously each re-summed served segment spans with subtly different fallbacks; they now delegate to
  one canonical accessor so the three duration facts review/20 must keep distinct — source,
  served/hosted, and EDL/cue — cannot drift apart through divergent local math. No behavior change;
  foundation for making the probed hosted-stream duration authoritative for `audio_duration_served` and
  for the single-file silence stream-sample planner fix.
- **Timeline/audio integrity diagnostics and targeted repair plumbing are implemented, with PR6 still
  gated.** The feed-health workflow now uploads an `audit-timeline-integrity.jsonl` artifact that
  distinguishes container-only duration drift from real stream-sample/EDL mismatches. Episode records
  can carry an audit-owned `integrity.timeline_audio` repair block, `/admin/status` reports the repair
  queue, `SourceMedia` records duration basis, and source-aware identity detection now reaches both
  hashing and render-path selection so tail-only trims cannot collapse to identity/copy handling
  (GH#495). `TimelineStage`, `AudioStage`, ASR, and provider-align consume targeted repair actions (`timeline-replan`, `audio-rematerialize`,
  `transcript-regenerate`) without bumping global pipeline versions. Automatic persistence/repair is
  still off in the scheduled audit; `--persist-timeline-integrity` is a manual gate. The feed-health
  audit now queues `timeline-replan` for confirmed stream-vs-EDL mismatches up front, so the next
  repair pass rebuilds the EDL from planner inputs before rematerializing audio/transcripts instead
  of faithfully reproducing the same bad timeline.
  The feed-health
  workflow can now be manually dispatched from `main` to stamp a named repair cohort above a chosen
  stream-delta threshold, while keeping scheduled runs read-only and suppressing sub-threshold
  feed-health noise. A new `scripts/compare_timeline_diagnostics.py` helper compares the cohort's
  before/after artifacts so the operator can verify fixed, still-mismatched, missing-after, worsened,
  audio-key-changed, and timeline-digest-changed counts before widening repair scope. The audit
  artifact now also records planner-facing source telemetry for each row: whether the episode was
  single-file or multi-part, the per-source measured durations and duration bases, the timeline
  version/digest, and the total source-span lengths the EDL mapped. Silence-planned single-file
  episodes now persist that source duration/basis too, so a stubborn mismatch can be traced back to
  whether the planner used a measured container duration or a provider fallback. Backfill story:
  no global invalidation, no `ASR_PIPELINE_VERSION` or `AUDIO_PIPELINE_VERSION` bump, and only records
  explicitly flagged for repair get new audio/transcript recipes. The diagnostics artifact now also
  records `probe_error` reasons such as missing audio keys, storage/download failures, ffprobe
  failures, or absent duration metadata so PR6 can gate on actionable evidence instead of a single
  opaque `duration-probe-inconclusive` bucket. Scheduled feed-health no longer files per-slug issues
  for inconclusive diagnostics, and the workflow now installs `ffmpeg`/`ffprobe` before probing.
- **Timeline/audio integrity repair is now an L3 Phase-H series with a cheap sample-clock duration
  probe.** `review/20` breaks the work into read-only diagnostics, persisted repair flags, planner
  duration-basis fixes, and targeted re-plan/re-materialize/re-transcribe consumers. PR1 adds
  `AudioDurationProbe`, which reads both `format.duration` and the first audio stream's
  `duration_ts * time_base` without decoding the whole file. This does not change audit behavior,
  records, pipeline versions, or artifact invalidation yet.
- **ASR audio-duration refresh preserves edited timeline durations.** The transcript stage no longer
  overwrites `audio_duration_served` on non-identity timelines with ffprobe's container duration, which
  kept resolved `timeline-duration-mismatch` / `timeline-short-coverage` feed-health issues open after
  the audit started reading durable state. Identity/no-timeline audio still uses hosted-file probes for
  ASR budgeting. This is a metadata correction only: no pipeline-version bump, no automatic artifact
  invalidation, and affected records update gradually as audio/ASR touches them again.
- **Multi-source (`SwagitConcatPlanner`) concat episodes now use local-concat source caching
  ([`review/11`](review/11-technical-design-roadmap.md) "Per-segment source caching for
  multi-source concat episodes").** `SourceCache.get_or_fetch_concat` downloads each segment
  individually (own bounded timeout, releases the rate-limit slot between segments) and
  concatenates them once into a cached local file, rendered as a single source instead of
  streaming N remote URLs into one `filter_complex` invocation on every encode attempt.
  `ep.timeline`/`ep.sources` on the persisted record are unchanged — clips/soundbites still
  resolve through the real per-segment EDL; only the render-time encoder input changes.
- **Admin status now exposes provider-transcript rollout health
  ([GH#453](https://github.com/BashfulBits/city-meeting-podcasts/issues/453), PT-PR7).**
  `/admin/status` now includes a provider-transcript rollout block with source-document fetch/storage
  counts, `known_good`/candidate/history and rejected-rollback counts, provider-align and
  provider-diarize work-state slices, coarse confidence distributions, diarize error reasons, and
  operator recovery guidance. This is a reporting/UI-only change: it does **not** change transcript,
  provider-align, provider-diarize, or ASR pipeline versions and triggers no artifact backfill.
- **Selected provider-aligned transcripts now produce independent speaker-turn artifacts
  ([GH#453](https://github.com/BashfulBits/city-meeting-podcasts/issues/453), PT-PR6).**
  The work manifest emits `provider-transcript-diarize` after a provider-aligned transcript is active.
  `ProviderTranscriptDiarizeStage` conservatively extracts `SPEAKER: text` cues from the served-time
  provider-align VTT into a content-addressed `speakers.json` block and records diarization status on
  the provider registry. If speaker extraction fails or finds no labels, the successful transcript text
  remains active and the episode records only a speakers error/status for retry/operator inspection.
  The new `speakers` block is owned by the `diarize` lane and protected from audio/transcript pushes.
  This adds `PROVIDER_DIARIZE_PIPELINE_VERSION` but does **not** bump `ASR_PIPELINE_VERSION`; no ASR
  artifacts are invalidated or regenerated.
- **Timed provider transcript documents now have a provider-align queue and confidence gate
  ([GH#453](https://github.com/BashfulBits/city-meeting-podcasts/issues/453), PT-PR5).**
  Hosted episodes with a synced provider VTT/SRT registry entry now surface as
  `provider-transcript-align` work. `TranscriptStage` parses the provider document in source time,
  remaps cues through the canonical timeline, publishes a served-time `provider-align` VTT when no
  active transcript already owns the episode, and records a `float | null` confidence on the provider
  registry. Changed candidates promote to `known_good` only when their confidence is at least the
  prior known-good artifact; worse candidates move to bounded history and the known-good remains active.
  The provider registry is now a transcript-lane-owned record block so audio-lane pushes preserve
  concurrent confidence/promotion updates. This adds `PROVIDER_ALIGN_PIPELINE_VERSION` but does **not**
  bump `ASR_PIPELINE_VERSION`; no ASR artifacts are invalidated or regenerated.
- **ASR transcript keys now use a timeline/recipe transcript media hash instead of the audio-byte
  recipe hash ([GH#453](https://github.com/BashfulBits/city-meeting-podcasts/issues/453), PT-PR4).**
  ASR VTT and word JSON keys are now based on source media identity plus the served timeline and ASR
  recipe, so codec, loudness, chapter, or audio-processing recipe changes no longer mark completed ASR
  transcripts stale. Current-version ASR records with old audio-spec-derived keys are migrated by copying
  the existing VTT and word sidecar to the new key shape when the old objects are present; missing/corrupt
  artifacts are reported and only those episodes fall through to regeneration. The run summary/history now
  reports ASR migration counts (`copied`, `already_present`, `missing`, `regenerated`). This does **not**
  bump `ASR_PIPELINE_VERSION`; the expected ASR regeneration count is zero except for genuinely missing
  old artifacts.
- **Provider transcript source documents now surface separately from the active podcast transcript
  ([GH#453](https://github.com/BashfulBits/city-meeting-podcasts/issues/453), PT-PR3).**
  A synced `provider_transcript.known_good` document can fill `<podcast:transcript>` only while no
  ASR/provider-aligned active transcript exists; once `transcript_hosted_url` is synced, that served-time
  artifact owns the Podcasting 2.0 tag. The known-good provider document remains exposed in feed notes and
  city pages as **Original city-provided transcript**. This is a render-only exposure change: transcript
  pipeline versions, artifact keys, and stored bytes are unchanged, so **no ASR backfill or regeneration**
  is triggered.
- **Provider transcript source documents are now fetched into the H15 provider registry
  ([GH#453](https://github.com/BashfulBits/city-meeting-podcasts/issues/453), PT-PR2).**
  `TranscriptStage` keeps the current provider transcript URL in `links["transcript"]` and stores
  each non-empty provider document under a content-addressed `provider-` transcript key in
  `provider_transcript.candidate`. Re-fetching identical bytes refreshes `checked_at`; changed bytes
  become the new candidate and the superseded candidate is retained in bounded history for
  later rollback. Candidates are **not** promoted to `known_good` and do not replace the active
  podcast transcript until the follow-up provider-alignment/scoring path proves them at least as good.
  No ASR or transcript pipeline version changes, so **no ASR backfill or regeneration** is triggered.
- **The distributed provider concurrency-slot pool moved to per-slot R2 compare-and-swap (H17 PR6,
  the final H17 PR; [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390)).**
  `DistributedProviderLeasePool` (the cross-process Granicus/ffmpeg throttle that caps aggregate
  overlap across the four audio shards) no longer emulates an N-slot FIFO semaphore by writing a
  per-waiter candidate object and **listing + sorting** the prefix every poll. It now models a
  domain's N slots as N fixed CAS objects `provider-leases/<domain>/slot-<i>.json` (`i` in `0..N-1`),
  each with an independent ETag: a worker reads a slot (cheap Class-B) and claims a free one with
  `put_cas(if_none_match="*")` or an expired one (dead owner) with `put_cas(if_match=<etag>)`, walking
  the slots from a per-owner offset. Because the old per-poll *list* was itself an R2 Class-A op, a
  blocked waiter used to burn Class-A continuously; the CAS model **never lists** and spends Class-A
  only on a claim, renewal, or release (waiting is read-only). `provider-leases/` is added to
  `COORDINATION_PREFIXES` so the slots route to R2 and are excluded from the bulk B2 state sync.
  Behavioral changes: waiters no longer acquire in strict FIFO arrival order (the contract is the
  concurrency *cap*, not fairness), and the soft cap can briefly admit N+1 holders on a
  reap-vs-release race — both acceptable for a rate limiter. The pool now requires a **CAS-capable**
  backend; on a non-CAS backend (b2-only / local dev) the distributed layer disables and only the
  in-process `HostRateLimiter` applies (production runs on `audio_storage_backend: routing` → R2). The
  live validation harness (PR5) gains a provider-slot check (acquire two of two slots, third caller
  blocked, release frees) under a `provider-leases/__validate__-…` scratch namespace. Slot payloads,
  TTL/renew cadence, telemetry, and `stop`-budget abort are unchanged; no audio bytes, pipeline
  versions, or artifacts change — **no backfill**.
- **`compute reconcile`'s Stage-2 work-lease sweep is now gated behind `work_lease_reaper_enabled`
  (default `false`).** Flipping `audio_storage_backend: routing` activated the reaper on the CAS
  path, but the per-item lease ledger external pull workers claim against is **dormant** until those
  workers (H14b/H14c) exist — so the sweep would GET one R2 lease key per pending `transcript-asr`
  item only to find every one absent (cheap Class-B, but pointless and backlog-scaled). The sweep is
  lossless to skip while dormant (nothing to settle/requeue), so it stays off until a deployment sets
  the flag once external workers are live. `reconcile_compute(..., sweep_work_leases=False)` and the
  matching `compute reconcile --dry-run` preview are both gated.
- **The Granicus rate-limit circuit breaker (plus its queue parking and half-open canary recovery)
  was removed ([GH#353](https://github.com/BashfulBits/city-meeting-podcasts/issues/353)).** It was
  built for a hypothesis H16 disproved — the Actions-runner 403s were shared GitHub-egress IP
  reputation (handled by the authenticated Cloudflare Worker), not request-shape or concurrency
  throttling — and it never tripped across Audio runs #51–#56 (zero trips/deferrals/recovery probes).
  `citypods/provider_circuits.py` is replaced by a lean `citypods/provider_transport.py`
  (`ProviderTransportTelemetry`) that keeps only the per-tenant direct/Worker-fallback/truncation
  counters feeding the H16 `transport` criterion; the storage-backed open/trip/defer state, the
  `_run_enrich_global_queue` parking/canary loop (and its latent double-retry race), the
  `CircuitOpenMediaFetchError` admission gate, and the `circuit_skipped`/`circuit_keys` stage plumbing
  are gone. Telemetry domains are configured via `provider_transport_telemetry_domains` (replacing
  `provider_rate_limit_circuit_breakers`); the H16 report schema bumps to v2 (per-tenant rows drop the
  circuit columns). Aggregate provider load stays bound by the distributed provider-lease ceiling and
  the per-episode materialize backoff, and rollback to direct-only fetch remains config-only (unset
  `GRANICUS_PROXY_BASE_URL` / `GRANICUS_PROXY_TOKEN`). Audio bytes, pipeline versions, and stored
  artifacts are unchanged, so **no backfill**.
- **Duplicate combined/per-board audio views now share one encode and one CAS object
  ([GH#421](https://github.com/BashfulBits/city-meeting-podcasts/issues/421)).** Some per-board
  feeds use a wider `feed_urls` set than their city's combined feed, so stripping only the `body`
  filter produces distinct `source_key`s for the same stable meeting. Audio shard planning now
  keeps all source keys for one configured city entity on the same shard, and a thread-safe
  run-local `(provider, stable uid, audio recipe)` cache lets the first successful alias supply its
  artifact pointer to every follower. New duplicate work chooses one deterministic source prefix;
  existing valid artifacts can be adopted as the shared winner, and superseded duplicate objects
  become ordinary orphan-GC candidates once no record references them. Source keys, episode UIDs,
  audio recipes, and pipeline versions are unchanged, so this causes **no catalog backfill or
  re-encode storm**.
- **The per-episode ASR timeout now carries a configurable safety margin
  (`asr_timeout_safety_margin`, default `1.2`).** ASR run #32 timed out and discarded a 3.4h
  recording that was actively transcribing, not hung — a sibling episode from the same run
  finished at ratio=0.503 against a budget computed assuming ratio 0.5, leaving only ~3% of
  margin. The base+per-audio-hour budget is now multiplied by this margin (values <1.0 are
  ignored) before being clamped to the existing hard backstop deadline, so routine variance no
  longer kills genuinely-progressing inference. The hard backstop and timeout-backoff behavior are
  unchanged.
- **Audio shard assignment is duration-weighted and availability-aware.** Source-atomic Audio
  planning now sums the expected served duration of pending encodes whose media is available,
  recovered, or not yet classified, using the current Timeline first, then the last served duration,
  then provider duration; unknown durations use their source's known-duration average. Media already
  classified as withheld contributes only a small recovery-recheck cost because TimelineStage still
  probes it but AudioStage will not encode it. This replaces flat pending-episode counts, preventing
  short/empty-media backlogs from monopolizing a shard while sibling shards carry hours of playable
  audio. This changes scheduling only: audio recipes, pipeline versions, stored artifacts, and
  backfill behavior are unchanged.

### Added

- **Provider transcript retention schema added for the H15 rollout.** Episode records can now carry a
  separate `provider_transcript` registry (`known_good`, `candidate`, and `history`) for city-supplied
  transcript documents while the existing `transcript` block remains the active podcast transcript. The
  schema stores URL/B2-key/content-hash/format/basis/confidence metadata for later provider-transcript
  fetch, alignment, diarization, and rollback work; referenced provider transcript objects are included
  in the GC live set. This is schema-only and does not change transcript recipes or invalidate existing
  ASR artifacts, so **no ASR backfill or regeneration** is triggered.
- **A scheduled Audio orphan-GC workflow reports reclaimable storage and only deletes on demand
  ([GH#421](https://github.com/BashfulBits/city-meeting-podcasts/issues/421) follow-up).** Until now
  `scripts/gc_audio.py` was operator-run only, so superseded content-addressed objects (regenerated
  artifacts, retired recipes, and the now-coalesced duplicate source views) accumulated until
  someone swept by hand. A new `audio-gc.yml` workflow runs weekly as a **dry-run**: it restores the
  bucket state, finds objects no record references, and — when any exist — opens/updates one rolling
  *operations* issue with a per-city summary table (file count + total size per city, plus a grand
  total) and attaches the full object list (`orphans.tsv`) as a run artifact. It never deletes on a
  schedule; reclaiming is a manual **Run workflow** with `apply = true`. `gc_audio.py` gains
  `--pull-state` (restore the durable state so the live set is current before sweeping), `--out`
  (write the tsv/json/markdown report), and per-city attribution via `source_key → city` entity;
  storage backends gain `iter_objects` (a size-bearing listing, free from S3/B2/R2 pagination and the
  local stat). The GC live set, `--min-age-days` floor, and `state/` exclusion are unchanged.
- **Weekly empty-recording review digest emits bounded audio evidence
  ([GH#353](https://github.com/BashfulBits/city-meeting-podcasts/issues/353), H16 PR3b).** A new
  `availability-digest.yml` workflow (`scripts/availability_digest.py`) scans the persisted
  media-availability verdicts for meetings classified suspected/confirmed empty, deterministically
  samples a small set of *new or changed* candidates (keyed by uid + source fingerprint + detector
  version, so a re-classification re-surfaces), and for each renders an evidence record (durations,
  sizes, hashes, silence intervals, profile/detector version, canonical watch-page URL, and a
  **redacted** source identity) plus two low-bitrate mono proxies — the untrimmed source audio and
  the silence-trimmed candidate. It zips the bundle as a workflow artifact and opens/updates a
  single rolling digest issue **only when** new/changed candidates exist; an already-reviewed
  candidate is recorded in a `state/availability_digest.json` ledger so it is not re-digested. The
  issue body and evidence never carry a signed/credential-bearing URL.
- **Durable media-availability classification withholds empty/missing recordings from feeds
  ([GH#353](https://github.com/BashfulBits/city-meeting-podcasts/issues/353), H16 PR3a).** A
  meeting whose source media is missing or (near-)totally silent now carries an explicit, versioned
  `media_availability` verdict on its record (`available` / `suspected_empty` / `confirmed_empty` /
  `missing` / `invalid` / `recovered`, plus operator overrides) instead of being re-attempted every
  run with no durable outcome. The verdict rides the audio lane's existing silence-detection decode
  (no extra ffmpeg pass): a successful decode that is near-totally silent is *suspected* and, after
  a second independent successful silent fetch, *confirmed*; a transport failure (403/429/timeout/
  truncation) can never confirm silence or flip a known-good episode. Withheld verdicts are kept out
  of both audio and video feeds and out of `AudioStage`, so a bad/empty enclosure is never published
  and a confirmed-unavailable meeting keeps its prior known-good artifact — while metadata stages
  (chapters/links) keep running so agenda/minutes still reach the meeting page. Classification is
  re-evaluable via a dedicated detector version, a query-stripped source fingerprint, the detection
  profile, and operator overrides, and recovers automatically when the city later supplies playable
  media — none of which bumps the audio pipeline version or backfills the catalog. Per-run
  availability counts flow through each shard run event into the H16 acceptance report as
  informational observability (not a transport pass/fail criterion).
- **H16 Audio acceptance now proves Granicus record and artifact identity and generically redacts
  subprocess diagnostics ([GH#353](https://github.com/BashfulBits/city-meeting-podcasts/issues/353)).**
  The audio lane snapshots each Granicus meeting after provider/persisted-record merge and verifies
  after media processing that stable UID, provider GUID, official/source URLs, canonical video URL,
  and source duration did not drift. Reused current-spec artifacts must retain key, public URL, and
  served duration; newly materialized or refreshed artifacts must match the deterministic
  content-addressed spec/key/public URL and report a positive served duration. Aggregate checked,
  artifact-checked, mismatch, and bounded category counts flow through each shard run event into
  the existing H16 report. ffmpeg/ffprobe stderr, timeout/error payloads, and exception command
  arguments now strip all media URL queries and redact bearer or credential-shaped values while
  preserving host/path/status diagnostics. This is transport/observability only: no audio bytes,
  pipeline versions, artifact recipes, or backfill behavior change.
- **Audio runs now publish a machine-readable GH#353/H16 acceptance report after all four shards
  finish.** Each shard uploads only its run event plus redacted secret-scan metadata—never the raw
  log—to a post-matrix `validate-h16` job. The merged JSON artifact and GitHub step-summary table
  classify transport recovery per Granicus tenant, including direct successes/403s, Worker
  successes/failures, circuit activity, truncations, lease behavior, and the unchanged 1-local /
  2-distributed ceiling. Identity stability consumes the record/artifact invariant checks described
  above; a run without applicable identity activity is `insufficient_activity`, not a false pass.
  Credential-shaped query strings, bearer values, and Worker endpoint paths are detected locally
  on each shard and represented only by redacted category/file/line metadata. This adds telemetry
  and workflow evidence only: no audio bytes, pipeline versions, artifact identities, or backfill
  behavior change ([GH#353](https://github.com/BashfulBits/city-meeting-podcasts/issues/353)).
- **A live B2+R2 validation harness to verify the R2/CAS control plane before production cutover
  (H17 PR5, [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390)).**
  `scripts/validate_control_plane.py` + the `Validate R2/CAS control plane` workflow
  (`workflow_dispatch` + weekly schedule) exercise the *real* plumbing end-to-end against live
  services — `RoutingStorage` routing/`cas_capable`, native R2 compare-and-swap
  (`put_cas`/`get_bytes`: create-if-absent, conditional update, stale-ETag rejection), and the
  Stage-2 work-lease ledger (`claim`/contended-skip/`renew`/`release`/`reap`) — and emit a per-check
  JSON report (+ R2 Class-A/B op telemetry). **It never touches production data:** every object is
  written under a unique scratch namespace (`work-leases/__validate__/<run-id>/…`) and deleted on
  exit; the real budget/lease keys are never read or written, and the discovery index never
  references `__validate__`. The workflow header documents the recommended pre-cutover sequence (set
  secrets → run → confirm all checks pass → only then flip `audio_storage_backend: routing`). The
  validation logic is unit-tested offline against an in-memory CAS fake.
- **Stage-2 pull-based work-lease ledger — the frozen contract distributed ASR workers claim against
  (H17 PR4, [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390); review/18 §4).**
  New `citypods/ops/work_leases.py` adds per-item compare-and-swap lease objects on R2
  (`work-leases/<source_key>/<uid>.json`) so heterogeneous workers (in-Actions shards today; external
  Modal/Beam/Mac-mini workers next) can **competitively claim** transcribe work from a shared ledger
  instead of being handed a static `--shard K/N` slice. Per-item objects have independent ETags, so
  concurrent claims of different uids never contend (the CAS-retry-storm mitigation, review/17 §6).
  The module implements the full claim protocol — `claim`/`renew`/`release`/`reap` plus the
  `run_claim_loop` orchestrator (read discovery index → CAS-claim → injected `transcribe` → durable
  artifact/record commit → settle), with the neural inference left as the injected seam H14b/H14c
  fill. `compute reconcile` now also reaps the ledger (expired claim → requeue; artifact present →
  done), derived from the discovery index. **Cost discipline (review/18 §4.6)** keeps it at ≈1 R2
  Class-A op per *claimed* item: never list the lease prefix (derive keys from the B2 index),
  read-before-claim + per-worker scan offset (no failed-claim writes; workers target different items
  first), infer completion from the artifact (no `done` write), and a generous TTL (renew is the
  exception). `work-leases/` routes to R2 via `COORDINATION_PREFIXES`. **In-Actions matrix shards keep
  using the Stage-1 static plan** (review/18 §6) — this PR freezes the contract and lands the
  substrate so external workers build against it from day one; it changes no scheduled production
  behavior. No pipeline-version bump, no backfill.
- **The free-tier GPU budget ledger moved to R2 with an atomic compare-and-swap decrement (H17 PR3,
  [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390); review/17 §3/§5).**
  `state/compute_budget.json` is the first coordination artifact to migrate off the bulk B2 state
  sync onto the R2 CAS path: `RoutingStorage` now routes it to R2 (`COORDINATION_PREFIXES`), and
  every `reserve`/`settle`/`release` is a compare-and-swap read-modify-write (`budget.mutate_budget`:
  GET ETag → apply → `put_cas(if_match=…)` → re-read and retry with bounded backoff + jitter on a
  412). Concurrent shards can no longer lose each other's reservations or overspend the monthly
  free-tier cap: the reservation is an **atomic check-and-reserve** (`reserve_if_available`) that
  re-evaluates availability against the freshest ledger on every CAS retry, taken **before** the
  irreversible remote submit (released if the submit fails) — so two shards selecting the same
  backend from a stale snapshot can't both commit. `statesync` excludes CAS-managed keys from
  `pull_state`/`push_state` (so a
  plain `put_file` can't clobber the CAS object), gated on a new `cas_capable` flag set **only for
  R2** (B2 silently ignores conditional headers); a plain-B2 / local / dry-run backend keeps the
  prior local-file ledger behavior byte-for-byte. External dispatch is still dormant (no adapter
  registered), so this is a no-op in production today — it proves the router + CAS helper on the
  lowest-stakes coordination key before the throttle-path migration. No pipeline-version bump, no
  backfill (a pre-existing B2 `compute_budget.json`, if any, is simply superseded by the R2 ledger).
- **Per-episode transcribe sharding so one skewed source spreads across all shards (H17 Stage 1,
  [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390); review/18 §3).** The
  transcribe lane now plans per `(source, uid)` episode instead of per source: a Granicus source with
  thousands of pending episodes no longer pins to a single shard while its siblings idle. `ShardPlan`
  gains a `unit` field (`source` for the source-atomic audio/align lanes, `episode` for transcribe)
  and `SHARD_PLAN_VERSION` bumps to `2` (reconcile emits a fresh plan every run, so there is no
  durable v1 artifact to migrate — **no backfill**). New `records.pending_transcribe_items` emits the
  per-episode backlog from the same classifier as the aggregate `estimate_transcribe_shard_work`, so
  per-uid weights sum to the source's shard weight. `sources_for_shard` becomes `episodes_for_shard`,
  returning both the owned sources and a per-source owned-uid set. **The load-bearing safety change:**
  `records.merge_preserving_foreign` gains an `owned_uids` axis — a per-episode-sharded shard writes a
  `transcript` block only for the uids it owns and preserves the freshest remote for siblings' uids,
  closing the cross-*uid* lost update two shards splitting one source would otherwise hit (the
  reviewer's race). `owned_uids=None` reproduces the prior source-atomic behavior byte-for-byte, so
  audio/align and the unsharded full enrich are unchanged. Audio stays source-atomic (its bottleneck
  is the per-source provider rate limit, not the runner — review/18 §2.3). No pipeline-version bump.
- **Storage substrate for the R2/CAS control plane (H17, [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390)).**
  `S3CompatibleStorage` gains compare-and-swap primitives — `put_cas()` (native boto3
  `IfNoneMatch`/`IfMatch`, raising `CASConflict` on a 412) and its `get_bytes()` read companion — the
  storage-level gain R2 has over B2 (review/17 §1.3/§5; confirmed by the §7 spike on boto3 1.43). A new
  `RoutingStorage` backend (`audio_storage_backend: routing`) implements the `StorageBackend` Protocol
  and dispatches by key prefix to a B2 *primary* and an R2 *coordination* backend, degrading to
  B2-only when R2 creds are absent, and tallies R2 Class-A/Class-B op counts for free-tier telemetry
  (review/17 §4). **Routing is a deliberate no-op in this change** (`COORDINATION_PREFIXES` is empty),
  so no artifact moves to R2 yet and production behavior is unchanged; later H17 work appends prefixes
  as each coordination artifact migrates. No pipeline-version bump or backfill: nothing about audio or
  transcript identity changes.
- **A mid-run kill of the enrich phase (SIGTERM, GitHub cancel, lost-comms) now shuts down
  gracefully instead of silently losing every record update for the run.** Previously the global
  enrich queue persisted each source only once, after *both* the audio and transcript passes
  finished, and nothing intercepted SIGTERM — a kill mid-queue dropped all in-memory record updates
  since the last (end-of-run) persist and left no trailing `run_history.jsonl` entry. The CLI entry
  now installs a SIGTERM handler (`install_signal_handlers`) that latches a process-wide interrupt
  the existing `StopSignal` predicate ORs in, so in-flight workers start deferring immediately and
  the run flows through its normal persist + run-history + state-push path on the way out. The
  global queue also persists every source as soon as the **audio pass** drains — before the
  decoupled transcript pass even starts — and again at the end, shrinking the unpersisted window for
  *every* run, not just killed ones; the repeat persist is idempotent (append-only `merge_records`,
  and `persist_source` no longer mutates the caller's notes list so the "{n} archived" note can't
  double-append). An interrupted run is tagged `interrupted: true` / `outcome: "interrupted"` in
  `run_history.jsonl` + `run_summary.json` and the `enrich`/`build` CLI exits `143` (128+SIGTERM) so
  `continue-on-error` and log readers don't mistake a cut-short run for a clean success — a normal
  wall-clock/supersession yield is **not** an interrupt and still exits `0` (GH#377,
  [#386](https://github.com/BashfulBits/city-meeting-podcasts/pull/386)).
- **Native Granicus audio can fall back once to authenticated Cloudflare egress after a direct
  GitHub-runner HTTP 403.** The retry applies only to strict canonical
  `archive-video.granicus.com/<tenant>/<tenant>_*.mp4` inputs and remains inside the existing local
  limiter, distributed lease, and circuit admission. Worker success prevents the direct 403 from
  tripping the circuit; Worker throttling is counted once before lease release. Audio workflow
  secrets are passed to both container and host-fallback runtimes, while bearer headers are redacted
  from logs and exception commands and the Worker endpoint ffmpeg echoes on error is scrubbed from
  logs. A half-configured `GRANICUS_PROXY_*` pair disables the fallback (warned once) instead of
  aborting the shard, and each attempt/outcome is counted per Granicus tenant on the circuit
  (`worker_fallback_attempts`/`successes`/`failures`) — surfaced in the build log and run summary —
  so the three post-activation runs required by GH#337 can be judged from telemetry rather than log
  archaeology. The isolated probe now classifies authenticated HTTP 200 responses that ignore Range
  as `range_unsupported` access successes and can run one full Arlington/Pflugerville source through
  the production source-cache and `podcast-speech-v2` recipe. This changes transport only: no
  official metadata, audio recipe, pipeline version, artifact key, existing object, or backfill
  behavior changes.
- **An authenticated Cloudflare Worker probe can test alternate egress for Granicus archive media.**
  The GitHub-hosted transport artifact returned 403 for all 12 direct curl/ffmpeg/header cases while
  the same exact objects all succeeded from a Mac, including one full download and local media
  validation. `workers/granicus-media-proxy` therefore provides a deliberately narrow streaming
  experiment: fixed Granicus archive origin, bearer authentication, committed tenant allowlist,
  tenant-prefixed MP4 validation, no queries/redirects/cache, selected Range validators only, and no
  response buffering. The manual Audio-isolated Granicus workflow adds a `worker` mode that compares
  direct versus Worker-routed curl and ffmpeg on one GitHub runner, then performs at most one
  size-capped full-download/local-processing proof. Setup and teardown are documented in the Worker
  README. A path-filtered deployment workflow tests and redeploys the
  Worker automatically when its source or Wrangler configuration changes on `main`, using a scoped
  Cloudflare deployment token while leaving the runtime bearer secret Cloudflare-managed. No audio
  recipe, pipeline version, artifact identity, or stored artifact changes.
- **The isolated Granicus probe can now distinguish HTTP transport behavior from runner/CDN
  throttling.** Manual `granicus-probe.yml` defaults to a low-volume transport mode that pairs curl
  and the production-pinned ffmpeg against the same exact Audio #40 Arlington, Pflugerville, and Fort
  Worth archive objects plus an Audio #33 control, alternating which client goes first. It records
  selected redacted response status/range/timing metadata, tests browser-context curl requests, and
  performs at most one size-capped full curl download by default before validating it with local
  ffprobe and a local 30-second ffmpeg stream-copy. Curl is restricted to the already-resolved archive
  object without automatic redirects; the existing request-shape matrix retains the separately
  guarded `DownloadFile.php` test. The sustained request-count/volume/cooldown matrix also remains
  selectable. Both modes retain Audio-queue isolation and bounded transfers; this is diagnostic only
  and does not change production media fetching, audio identity, pipeline versions, or stored
  artifacts.
- **Local ASR now has a configurable duration admission guard for runner memory safety.**
  `asr_local_max_duration_hours` defaults to 4 hours in production and applies only to synchronous
  faster-whisper/stable-ts execution. `compute_backend: auto` still attempts external dispatch first;
  when dispatch declines—or under `compute_backend: local`—a known oversized recording is deferred with
  `reason=external-required` before semaphore acquisition/download, or after the hosted-audio probe if
  duration was initially unknown. It is not marked failed and remains eligible for later external
  dispatch. Non-positive values disable the guard. The existing rolling 100-sample runtime estimator,
  timeout formula, 285-minute start cutoff, and 350-minute backstop are unchanged. No ASR pipeline
  version or artifact identity changed, so stored transcripts are not invalidated and no backfill is
  triggered.
- **Audio runners now use a prebuilt, version-pinned GHCR runtime with a verified static fallback.**
  `.github/workflows/audio-runner-image.yml` builds and smoke-tests the linux/amd64 runtime weekly and
  whenever its definition changes. The image pins the official Python base by digest and installs an
  immutable FFmpeg 7.1.4 archive only after SHA-256 verification. `audio.yml` pulls that image with a
  five-minute bound and runs the current checkout inside it; if GHCR is unavailable, the shard restores
  or downloads the same checksum-pinned ffmpeg/ffprobe bundle and runs on the host. This removes
  `apt-get update/install` and its unbounded Ubuntu-mirror failure mode from all Audio shards. ASR
  shards reuse the same verified static ffmpeg cache directly on the host, while Whisper model weights
  remain in their existing Actions-cache/Hugging Face/B2 cascade rather than inflating the runtime
  image. No pipeline version or artifact identity changes, so there is no audio or transcript backfill.
- **H14a — external-dispatch substrate + free-tier budget ledger, wired into the live ASR flow
  ([#275](https://github.com/BashfulBits/city-meeting-podcasts/issues/275)).** The dispatch half of the
  H13 compute seam now routes the transcribe/align path. New `citypods/compute/budget.py`
  (statesync-backed `state/compute_budget.json`) enforces each backend's `monthly_gpu_seconds` /
  `max_inflight` as a **hard cap — the $0 guarantee** (decrement-on-dispatch, settle actuals on done,
  reap on expiry, monthly reset). New `citypods/compute/dispatch.py` adds the router (fill free tiers,
  then **overflow to `local`**), a thread-safe `DispatchCoordinator` that records a live `work.json`
  lease (`lease_owner="modal:<job_id>"` — the first competitive use of the H5 lease API) and decrements
  budget, and `reconcile_compute` (reap a dead worker's expired lease → re-queue; settle completed
  jobs). `compute_backend: auto` (now the default) routes inference through the coordinator; with no
  external adapter registered yet (Modal/Beam land in H14b/H14c) every job **overflows to `local`** —
  behavior-identical to before. A new `citypods compute reconcile` CLI runs at `asr.yml` start (a
  dedicated job the sharded `asr` job `needs`), and a `FakeDispatchBackend` exercises the whole path in
  `tests/test_compute_dispatch.py`.

### Added
- **A stall-diagnostics progress registry surfaces which episode/source/phase a stuck enrich
  thread is on, with a thread-stack dump as a backstop.** `audio.yml` runs had intermittently shown
  a shard stuck for the whole run with no further log output, and the existing heartbeat only
  printed CPU/memory snapshots — useless for telling a stuck shard apart from a slow-but-healthy
  one. New `citypods/progress.py` (`PROGRESS`, a thread-safe per-thread-ident registry) is updated
  by `AudioStage`'s encode worker and `TimelineStage`'s planner loop on entry/exit; the heartbeat
  now prints the longest-running active operations every tick (`[enrich] active work: ...`) and, if
  the oldest tracked operation has made no progress for `CITYPODS_STALL_DUMP_SECONDS` (default
  600s, 0 disables), dumps every thread's stack via `faulthandler.dump_traceback` (cooled down to
  once per 30 minutes so a genuine stall doesn't flood the log).
- **The host rate limiter, distributed provider lease pool, and per-run source cache now stop
  waiting once the run's wall-clock budget expires, instead of blocking out a full queue/lease
  cycle.** These three coordination waits were previously unbounded by `stop()` — a worker idle
  past the run's deadline still queued behind whichever thread held the slot/lease/lock, sometimes
  for minutes, before the caller could even check the budget. `HostRateLimiter`/`_Slots`
  (`citypods/http.py`) and `DistributedProviderLeasePool`/`_acquire` (`citypods/provider_leases.py`)
  now accept an optional `stop` predicate and raise a new `StopRequested` if it fires before the
  wait acquires; `SourceCache.get_or_fetch` (`citypods/media.py`) does the same for its per-uid
  lock. `CommandFfmpeg` and `SourceCache` bind `stop` once at construction (`citypods/run.py`)
  rather than threading it through the `FfmpegRunner` Protocol, so existing test doubles are
  unaffected. `StopRequested` is handled as a graceful defer (no backoff recorded) in
  `_encode_one`, `SwagitConcatPlanner.plan()`, and `SilencePlanner.plan()` — the same treatment
  already given to `CircuitOpenMediaFetchError` — since running out of time isn't a source/provider
  failure and shouldn't count against an episode's retry backoff. The actual ffmpeg subprocess call
  remains intentionally out of scope: `stop()` still can't preempt a thread parked in
  `subprocess.run`, only `audio_encode_timeout_minutes` bounds that.
- **The heartbeat now surfaces live `NativeWorkGate` occupancy and provider-lease queue depth each
  tick, not just cumulative end-of-run totals.** `total_wait_seconds` and `telemetry()` could only
  show *how much* waiting had happened over the whole run, not *whether* the current tick was
  blocked — useless for telling "the gate is fully booked right now" apart from "nothing has
  contended in a while." `NativeWorkGate.current_counts()` (`citypods/resources.py`) and
  `DistributedProviderLeasePool.current_waiting_counts()` (`citypods/provider_leases.py`, a new
  live per-domain gauge incremented/decremented around `_acquire`'s wait loop) expose the live
  state; `_ResourceHeartbeat` (`citypods/run.py`) prints a `[enrich] gate: ...` line and one
  `[enrich] leases: <domain> ...` line per tick, suppressed entirely when idle to avoid log noise
  on quiet ticks (GH#376). Observability-only — no change to gate/lease admission logic.

### Fixed
- **The audio orphan GC now allow-lists managed artifacts, so an `--apply` run can no longer delete
  the ASR model mirror or other bucket infrastructure
  ([#448](https://github.com/BashfulBits/city-meeting-podcasts/issues/448) investigation).** The
  unscoped sweep (`--prefix ""`) only protected the `state/` prefix, so the dry-run report flagged
  `models/faster-whisper-large-v3-turbo/*` — including the 1.6 GB `model.bin` written by
  `scripts/prepare_whisper.py` and depended on by the ASR workers — as reclaimable orphans; an apply
  run would have broken transcription. `scripts/gc_audio.py` now treats a key as a deletion candidate
  only when it is a managed artifact (`is_managed_artifact`: content-addressed audio `*.m4a`, or a
  `transcripts/…` object); everything else (`state/`, `models/`, `clips/`, or any future infra prefix)
  is allow-listed out and counted as "protected" in the run summary. This is an allow-list of artifact
  shapes rather than a deny-list of known infra, so a newly introduced infrastructure prefix can never
  be reaped by an older copy of the script. Report/scan logic only — no audio bytes or stored artifacts
  change.
- **The H16 identity check no longer false-fails on coalesced duplicate source views, and a coalesced
  follower keeps a valid served duration ([GH#421](https://github.com/BashfulBits/city-meeting-podcasts/issues/421)
  follow-up).** Audio run #58 — the first with the GH#421 duplicate-coalescing active — failed the
  `identity` criterion on 20 Fort Worth episodes. Coalescing makes a combined feed's record adopt the
  per-board feed's *canonical* shared object (same `uid` + spec, different source prefix). The
  `_artifact_matches_recipe` exemption already tolerated that for `audio_key`/`audio_url`, but
  `current_artifact_changed` still fired on the accompanying served-duration delta. That category now
  fires only when the artifact no longer resolves to a valid content-addressed object for the recipe —
  a re-probe or coalesced-sibling adoption is metadata-only, not a changed artifact. Separately, a
  *credited* canonical winner can carry no probed duration; `_apply_artifact` (`citypods/media.py`) no
  longer downgrades a follower to `0s` by adopting that — it keeps the shared duration when present and
  otherwise backfills from the episode's own timeline/source (which fixes the 5 episodes that also
  tripped `served_duration`). Diagnostics + an in-place metadata fix only — no audio bytes, pipeline
  versions, or stored artifacts change, so **no backfill**.
- **The H16 `concurrency_ceiling` criterion's expected ceiling is now configurable.** It was hard-coded
  to the GH#300 `1`-local / `2`-distributed envelope, so deliberately tuning Granicus concurrency (e.g.
  bumping `provider_distributed_leases.granicus.com.slots`) made the acceptance report `fail` for an
  unrelated reason. A new `provider_audio_concurrency_ceiling` config key (default `1`/`2`) declares the
  intended ceiling; the criterion asserts the operative `provider_rate_limits` + distributed `slots`
  match it, still catching an accidental drift between the two operative knobs. Update the declared
  ceiling in lockstep when tuning.
- **A failed audio upload no longer leaves the record partially mutated, and the H16 identity check
  no longer reports a false mismatch for any artifact retained across a transient failure
  ([GH#353](https://github.com/BashfulBits/city-meeting-podcasts/issues/353)).** Audio runs #54 and
  #56 failed the `identity` criterion with a single `1/~939` mismatch (`audio_key` + `audio_spec_hash`
  + `audio_url`, with neither `served_duration` nor `current_artifact_changed` firing). Root cause
  (proven from run #56's per-shard log): an episode's recipe changed during the run and its re-encode
  probed a new served duration, then the **upload failed transiently** (B2 `ServiceUnavailable`).
  `materialize_audio` (`citypods/media.py`) had already written `audio_duration_served` *before* the
  `put_file`, so the failed upload left the record carrying the new artifact's duration while still
  pointing at the prior, valid artifact (old spec). `H16IdentityTracker.verify`
  (`citypods/h16_identity.py`) saw the duration change, entered the artifact-comparison branch, and
  flagged the legitimately-retained old key/spec/url against the freshly-recomputed `_expected()`
  spec. Two fixes: (1) the encode now commits `audio_duration_served` **atomically with the artifact
  pointer, only after a successful upload**, so a failed upload leaves the episode untouched and
  simply retries next run; (2) `verify` no longer compares key/spec/url when the artifact identity is
  **unchanged from capture** (no successful re-materialization this run) — a divergence from the
  recompute is then a pending re-encode, not corruption — which also covers budget-deferred re-encodes
  and reused migrated `legacy` artifacts (generalizing the earlier `legacy_ok` exemption). A freshly
  *written* artifact is still validated, so genuine content-addressing drift is still caught. The
  earlier same-issue entry attributing this to legacy reuse was incorrect — the mismatching artifact
  carried a real content-addressed spec, not `"legacy"`, and the lease `stale_leases_reaped`
  correlation was common-cause (infra-troubled runs), not causal. No audio bytes, pipeline versions,
  or stored artifacts change, so **no backfill**.
- **Swagit concat probes no longer deadlock the global Granicus media pool.** The concat duration
  probe now acquires the process-local host limiter before the cross-shard distributed lease,
  matching every other ffmpeg/ffprobe media path and the #342 lock-order invariant. The reversed
  order could let concat probes hold both distributed slots while waiting for a local slot held by
  source-cache work that was itself waiting for a distributed slot; Audio #51 exposed the cycle by
  renewing both leases for the full run without launching ffprobe. This changes coordination only:
  audio bytes, artifact identity, and pipeline versions are unchanged, so **no backfill** is
  triggered.
- **Duplicate source views of one stable meeting no longer run the same ASR recipe twice.** The
  per-episode planner now groups matching `(stable uid, ASR recipe)` work, co-locates every
  source-local alias on one shard, and charges the inference weight once. `TranscriptStage` uses a
  thread-safe run-local result cache with per-key in-flight reservations, so concurrent aliases fan
  one completed VTT/word-JSON result out to their existing source-scoped object keys instead of both
  entering native inference — even if multiple ASR worker permits are configured. Fresh-ASR recipes
  now include the stable `author + body + title` prompt plus language, compute type, and beam size;
  different inference inputs remain independent. Existing current-version transcripts are still
  accepted before recipe recomputation, and `ASR_PIPELINE_VERSION` is unchanged, so already-stored
  artifacts are **left as-is** and no catalog backfill is queued. Pending items use the complete recipe.
  The ASR workflow also suppresses the known upstream Node `Buffer()` deprecation only for the pinned
  `actions/download-artifact` step; application warnings remain visible.
- **A busy ASR shard transcribing a multi-hour recording no longer looks idle/stalled, errored
  audio no longer wastes scarce ASR slots, and one unprobed source no longer skews shard weighting
  into the thousands of hours.** Investigating a run where three shards appeared to have "no work"
  while one ground on surfaced four issues — all observability/efficiency, no recipe or
  pipeline-version change:
  - **ASR inference is now registered in the progress registry.** `TranscriptStage` runs native
    inference in a killable child process while the parent thread only polls; it never wrapped that
    wait in `PROGRESS.track`, so the heartbeat printed `active work: no tracked work active` for the
    entire (sometimes 90-minute) transcription — a healthy run indistinguishable from a hung one,
    the exact failure the registry exists to prevent. The poll loop now registers an `asr-<mode>`
    entry (`citypods/stages.py`), so the heartbeat shows the in-flight episode/elapsed and the
    stall-dump backstop can actually fire.
  - **The heartbeat now surfaces `ResourceAdmission` waiters.** Worker threads parked on the
    `load>N`/`mem_avail<N` guard block *before* reaching the `NativeWorkGate`, so its `asr_waiting`
    stayed `0` even with real work queued behind a running ASR job — reading as "no demand."
    `ResourceAdmission.current_waiting_counts()` (`citypods/resources.py`) exposes the live per-kind
    queue and `_ResourceHeartbeat` (`citypods/run.py`) prints a `resource guard: waiting ...` line.
  - **Episodes with a materialization error are no longer queued for ASR.** Audio that failed to
    materialize (e.g. bytes uploaded but no probeable duration) still passed the transcribe
    audio-readiness gate, wasting a serial ASR slot on broken audio and inflating the backlog/shard
    weight (~600 such episodes in the investigated run). `TranscriptStage` skips them
    (`reason=audio-error`), `estimate_transcribe_shard_work` excludes them, and `materialize_audio`
    no longer reuses/credits an errored record so the audio lane re-encodes it (clearing the error +
    recording a duration on success, with the existing exponential backoff guarding genuinely-broken
    sources).
  - **Unknown-duration items are weighted by their source's own average, not a flat 2h ceiling.**
    `estimate_transcribe_shard_work` previously added a 2-hour fallback per unprobed episode, so one
    source with thousands of them estimated at ~3,550h and pinned its whole (source-atomic,
    unsplittable) backlog to a single shard. Unknown items now take the average known local duration
    in the same source (`citypods/records.py`); the constant fallback applies only when the source
    has no known duration to average against.
- **Fresh transcription no longer installs the alignment and benchmark dependency stacks.**
  Optional dependencies are split into `asr-transcribe` (faster-whisper), `asr-align` (stable-ts
  with its faster-whisper adapter), and `asr-bench` (both plus jiwer), while the existing `asr`
  aggregate remains backward-compatible. Scheduled `asr.yml` installs only
  `asr-transcribe,storage`; the manual benchmark installs `asr-bench`; the future align-only lane
  is explicitly assigned `asr-align,storage`. This reduces install time/disk and prevents
  transcribe runners from importing the unused torch/stable-ts alignment stack.
- **Logical-run telemetry no longer presents a partial shard matrix as the latest completed run,
  and ASR deferrals now expose structured reasons.** Scoped events receive a stable logical-run id
  from GitHub run + phase + lane; KPI selection retains the previous complete run until every
  expected shard reports, while a first-ever partial run remains explicitly marked incomplete.
  `StageStats.defer_reasons` now records stable ASR reason tokens through run history, cross-shard
  aggregation, status JSON, and the `/admin/status` stage table instead of collapsing every queued
  item into one opaque Deferred count.
- **Local ASR timeouts now terminate native inference and back off only the offending episode.**
  Production local execution moved into a persistent spawned subprocess that keeps model caches warm
  across episodes but can be terminated/restarted when faster-whisper or stable-ts exceeds the
  per-item deadline. The prior daemon-thread fallback could not stop CTranslate2 work, abandoned the
  runner slot, and skipped all remaining ASR for the run. Timeout attempt count and timestamp now
  persist in the transcript record with exponential 1–30 day backoff; successful reuse or inference
  resets it, shard weighting treats active timeout backoff as blocked work, and other episodes
  continue after a killed worker. No transcript recipe or pipeline-version change.
- **ASR shard ownership now comes from one canonical pre-matrix snapshot, eliminating divergent
  assignments and four redundant full B2 restores per workflow.** The reconcile job restores durable
  state once, reconciles leases/budget, writes a versioned `ShardPlan`, and uploads both state and plan
  as one run-scoped artifact. All four ASR matrix jobs validate and consume that exact assignment,
  fail closed on lane/shard/source drift, and skip `pull_state`; they no longer independently restore
  the full `state/` prefix or calculate weights while sibling state changes. The local CLI path keeps
  deterministic in-process planning when no artifact is supplied.
- **The scheduled transcribe lane no longer defers episodes merely because they have untimed
  provider text while forced alignment is disabled.** `TranscriptStage` previously applied the
  `alignment-disabled` guard before `--lane transcribe` discarded the alignment hint, so exactly
  the caption/minutes-bearing episodes that the fresh-ASR lane was intended to cover stayed queued.
  Lane routing now happens first: `transcribe` always selects fresh faster-whisper, while the
  unscheduled `align` lane and combined auto mode retain the alignment-disabled defer behavior.
- **`SilencePlanner`'s `ffmpeg silencedetect` pass no longer oversubscribes the CPU alongside
  `AudioStage`'s encodes.** `detect_silences()` shelled out to ffmpeg with no `-threads` cap and
  wasn't gated by `NativeWorkGate`, so `TimelineStage`'s per-episode planner threads (parallelized up
  to `ctx.max_encodes_per_source`) could each spawn an unbounded, all-cores ffmpeg `silencedetect`
  process — running concurrently with, or ahead of, the gated audio encodes the gate exists to budget.
  `detect_silences()` now accepts a `threads: int | None` param applied as `-threads N` the same way
  `CommandFfmpeg` pins its encode passes, and `SilencePlanner.plan()` acquires/releases
  `ctx.native_work_gate` (`kind="audio"`) around the call using the same `ffmpeg_threads` value
  `CommandFfmpeg` is configured with — so a silencedetect pass competes for the same admission slots
  as `AudioStage`'s encodes instead of running outside the budget. A denied/stopped admission defers
  the planner pass (`ep.timeline` stays unstamped) rather than running ungated or raising.
- **The silence-trim and Swagit-concat planners no longer produce or silently swallow degenerate
  results.** `SilencePlanner` could stamp a near-empty served timeline (observed: 0.005s/0.010s
  outputs) when `detect_silences` misread a throttled/truncated source as almost entirely silent;
  `build_silence_timeline`'s result is now checked against `is_degenerate_served_duration` (new
  `silence_min_served_seconds`/`silence_min_served_fraction` `StageContext`/site-config knobs,
  defaults 5.0s / 2%) — a degenerate result preserves the prior valid timeline if one exists,
  otherwise falls back to the untrimmed identity timeline instead of hosting near-silence.
  `SilencePlanner.version` bumped 1→2 to re-examine episodes that may already carry a degenerate
  stamped timeline from before this guard existed (a one-time, wall-clock-bounded re-trim).
  Separately, `SwagitConcatPlanner` collapsed page-fetch and per-segment duration-probe failures
  into one bare `return None` with no record of which sub-operation failed; both paths now call
  `record_materialize_failure` with a distinct code (`concat-fetch`, `concat-probe:s<i>`) so
  retries/backoff and diagnostics target the actual failure instead of a generic deferral.
- **ASR shard assignment is now weighted by routing-aware transcription cost, not the audio lane's
  pending-encode backlog.** `run.py` fed `asr.yml`'s `--shard K/4` partition the same
  `pending_audio_work` signal as `audio.yml`; in steady state (Audio runs more often than ASR) that
  backlog sits near zero for nearly every source, which silently collapsed ASR shard assignment to
  alphabetical round-robin — blind to how much transcription work a source actually had outstanding,
  so one shard could own a multi-hour local backlog while a sibling finished and sat idle. New
  `estimate_transcribe_shard_work` / `TranscribeShardWork` (`citypods/records.py`) mirror the
  `lane="transcribe"` reuse check and separate duration-weighted local inference from cheap external
  dispatch, blocked/deferred inspection, and already-in-flight work. Current production has no real
  external adapter, so locally eligible recordings are weighted by duration, known recordings above
  the 4-hour local ceiling contribute only a minimal blocked cost, and unknown durations receive a
  conservative local estimate. H14's canonical planner can inject one route classification computed
  from restored state and a single GPU budget/capacity snapshot; matrix shards will consume that
  immutable decision instead of independently guessing dynamic external availability. `run.py`
  selects the estimate only for `lane == "transcribe"`, leaving Audio weighting unchanged. No
  audio/transcript recipe, pipeline version, stored artifact, or backfill behavior changes.
- **Granicus throttle circuits are now shared across Audio shards and isolated by tenant
  ([#337](https://github.com/BashfulBits/city-meeting-podcasts/issues/337)).** The previous breaker
  counted failures independently in each shard and opened one registrable-domain circuit, so the same
  three provider failures could be repeated by every shard and a Fort Worth throttle could defer
  healthy Denton or Granicus-owned Swagit work. Circuit failure/open/probe state now uses deterministic
  ordinary storage objects protected by a separate one-slot FIFO lease. Native archive paths and
  tenant subdomains receive stable tenant scopes; three throttles open that tenant only, while two
  distinct tenant trips inside the cooldown window trigger a domain emergency. Exactly one shard owns
  a half-open canary, siblings observe its recovery, and abandoned probes are reclaimable after a
  bounded TTL. The global queue parks and releases work by tenant/domain scope. Existing Granicus caps
  remain 1 process-local / 2 distributed, and no audio recipe, pipeline version, stored artifact, or
  backfill changes.
- **Granicus throttle failures no longer cause an immediate duplicate request or force every
  remaining meeting out of the run ([#337](https://github.com/BashfulBits/city-meeting-podcasts/issues/337)).**
  A 403/429 raised while `TimelineStage`/`SilencePlanner` fills the per-run source cache now records
  exactly one persisted materialization attempt and halts that episode before `AudioStage` can fetch
  the same URL again. Circuit-open meetings remain deferred without backoff, but the global queue now
  parks them while other-provider work drains, waits only while the normal stop budget permits, and
  runs one half-open canary after cooldown. A canary throttle immediately reopens the circuit; a
  completed materialization records recovery and releases the parked work through the unchanged
  Granicus caps. Run telemetry adds recovery-probe/recovery counts. A new manual, isolated
  `granicus-probe.yml` measures repeated request count, progressive bounded transfer volume, cooldown,
  exact Audio #37 Fort Worth failures, and concurrency-last behavior with redacted JSON artifacts.
  No audio recipe/pipeline version changed and no stored artifact is invalidated.
- **Stale-lease and release/renewal logs now name the GitHub run, job, matrix shard, and lease
  state ([#345](https://github.com/BashfulBits/city-meeting-podcasts/issues/345)).** GH#336 already
  stored `github_run_id`/`github_run_attempt`/`github_job` in renewable lease payloads, but
  stale-reap logs only ever surfaced the internal `hostname:pid:uuid` owner token — Audio #33 reaped
  two stale Granicus candidates and an operator could not tell which prior run or shard had held
  either one. Lease payloads now also carry the writer's `K/N` matrix shard label (threaded through
  `DistributedProviderLeasePool.configure(shard=...)` from `build()`'s existing shard tuple), and
  stale-reap/release/renewal-failure log lines append a concise `owner=… run_id=… job=… shard=…
  state=…` suffix built only from the fields present in the payload. Legacy or unreadable payloads
  still reap safely via the object-modification-time fallback, with no metadata suffix. No secrets
  are stored; payload-read caching is unchanged.
- **The global audio queue now drains promptly after a graceful `stop()`
  ([#344](https://github.com/BashfulBits/city-meeting-podcasts/issues/344)).** The H5 PR3 global queue
  dispatches `AudioStage` once per *episode* (for true newest-everywhere-first ordering across
  sources), so `materialize_audio()`'s `_hosted_keys()` re-listed the same source's storage prefix once
  per episode instead of once per source — Audio #32 shard 0 spent ~25 minutes draining queued-but-cheap
  items after its last in-flight encode finished. A new `HostedKeysCache` (wired through
  `StageContext.hosted_keys_cache`) shares one `list_objects` listing per source across every
  `AudioStage` call for that source during a build, so listings scale with the number of sources, not
  episodes. Cheap reuse/credit bookkeeping is unchanged and still runs regardless of `stop()`; only the
  redundant listing is eliminated.
- **The ffmpeg/ffprobe rate-limit circuit now opens before the failed attempt's provider lease is
  released ([#343](https://github.com/BashfulBits/city-meeting-podcasts/issues/343)).** GH#336 added
  post-lease circuit admission, but the circuit was only recorded/opened by the higher-level
  materialization caller, after the subprocess boundary had already released its distributed and
  process-local provider slots on the way out. A queued waiter could acquire that just-released lease,
  pass the still-closed circuit check, and start one extra ffmpeg process per threshold crossing —
  Audio #33 shard 3 showed four direct Granicus 403s against a configured threshold of three, twice.
  `_raise_if_rate_limited` now records the failure (and atomically opens the circuit, when the
  threshold is crossed) from inside the same `with` block that holds both provider slots, for both the
  `subprocess.run` and monitored/`Popen` ffmpeg paths; `RateLimitedMediaFetchError` carries
  `circuit_recorded`/`opened_domain` so the materialization caller skips re-recording (no
  double-counting) while still logging the open transition and applying episode backoff. Circuit-open
  logging remains once per transition; rate-limit/circuit-deferred telemetry is unchanged.
- **Process-local workers can no longer hoard distributed provider slots
  ([#342](https://github.com/BashfulBits/city-meeting-podcasts/issues/342)).** The ffmpeg/ffprobe
  guard now acquires the process-local `HostRateLimiter` slot *before* joining the distributed
  provider-lease election (previously the other way around), for both monitored and unmonitored
  ffmpeg paths and the ffprobe probe. A process with a local cap of one can therefore hold at most
  one distributed slot for a domain at a time, instead of letting several of its own threads win
  every distributed candidate while they wait behind the local cap — which had let one early-starting
  shard occupy both Granicus slots in Audio runs #32/#33 while other shards were still starting up.
  Existing aggregate slot limits and post-slot circuit admission are unaffected.
- **Distributed provider leases now renew safely, reap dead owners promptly, and stop queued media
  work after a provider circuit opens ([#336](https://github.com/BashfulBits/city-meeting-podcasts/issues/336)).**
  Waiting and acquired lease candidates refresh their explicit expiry while alive; winner election
  uses immutable FIFO candidate-key order, so renewal cannot demote an active holder behind waiters.
  Lease payloads include GitHub run/job metadata, storage reads use payload expiry when available
  (object modification time remains the compatibility fallback), and acquisition failures clean up
  their candidate. The ffmpeg/ffprobe boundary now rechecks the run-local circuit only after both
  distributed and process-local provider slots are held, preventing already-queued workers from
  starting after another worker trips the circuit. Circuit opening is atomic per cooldown instead of
  being logged once per concurrent failure. Run telemetry now records lease acquisitions, total/max
  wait, renewals, stale reaps, direct throttles, trips, and circuit deferrals per media domain. No
  pipeline version changed and no stored artifact is invalidated; deferred work retries naturally.
- **Peak-constrained recordings no longer fail bounded linear loudness normalization.** Some
  low-average/high-transient Granicus recordings required enough constant gain to predict +7–8 dBTP,
  which correctly prevented FFmpeg's linear `loudnorm` from silently reverting to dynamic mode but
  dropped the episode. The normal measured-linear path is unchanged. When peak headroom is
  mathematically insufficient, pass 2 now applies the same constant integrated-loudness gain followed
  by FFmpeg's short-lookahead `alimiter` at 192 kHz, then returns to 48 kHz for AAC. The limiter uses a
  -2.5 dB ceiling to leave AAC reconstruction headroom; memory remains duration-independent because
  only resampler and millisecond lookahead buffers are retained. Extremely high-crest-factor material
  may land slightly below -16 LUFS rather than clip or disappear. Existing records carrying the old
  `loudness` error code bypass their stale exponential backoff once and retry immediately; new genuine
  measurement failures use `loudness_measurement`. This fallback changes only items that previously
  failed, but it ships inside the `podcast-speech-v2` recipe described below.
- **Long-meeting podcast mastering and edited timelines are now bounded-memory.** Production audio
  uses the versioned `podcast-speech-v2` profile:
  `80 Hz high-pass → dynaudnorm → gentle compressor → final measured linear EBU R128 loudnorm
  (-16 LUFS, -1.5 dBTP)`. Monotonic single-source silence timelines now use one streaming selector
  instead of parallel `atrim` branches; it switches to one-sample frames only near each boundary,
  selects by integer 48 kHz sample PTS, and coalesces normal frames afterward. This keeps RSS bounded
  without the cumulative frame-boundary duration drift of plain `aselect`. Pass 1 applies the timeline
  and speech leveling while streaming once from the provider into a temporary mono FLAC and measuring
  that exact signal with `ebur128`; pass 2 reads the local FLAC, applies measured **linear** loudnorm
  or the bounded peak-limiter fallback, and encodes 96 kb/s AAC. Native admission is phase-specific:
  source caching happens before a CPU slot is held, and finalization has a small dedicated executor
  while sharing the same total FFmpeg cap. The path reserves a fixed 768 MiB independent of duration,
  retains the 1.5 GiB mid-flight safety floor, and rejects sub-second edited timelines as unusable
  audio. `audio_processing_profile` participates in `audio_spec_hash`; changing v1 → v2 gradually
  invalidates and remasters already-hosted v1 artifacts through the normal wall-clock queue. No
  separate pipeline-version constant changed.
- **ASR shard provider-fetch outages now fall back to the persisted archive.** The `transcribe` and
  `align` lanes are best-effort transcript backfill over already-hosted audio in `episodes.json`, so a
  transient source refresh failure now loads the last-known record archive and continues ASR instead of
  returning a run error. If no archive exists, the source is skipped/deferred for that ASR run. Audio and
  full enrich lanes still surface provider fetch failures as errors. No pipeline version changed and no
  artifact backfill is triggered.
- **ASR shards now run every 5h with a 285m start cutoff, 350m backstop, and rolling runtime
  estimates.** The `transcribe`/`align` lanes stop starting new local ASR after
  `asr_start_cutoff_minutes` (285m), but an already-started transcript may continue until
  `asr_backstop_minutes` (350m), even if the next scheduled ASR run is queued. `TranscriptStage` keeps
  a fixed-size `state/asr_runtime_log.json` buffer of the previous 100 successful ASR runtime /
  recording-duration samples, falling back to the conservative timeout formula until real samples exist,
  and starts a recording only when `recording_duration × average_ratio` fits before the start cutoff. The
  ASR semaphore remains as the single-transcript gate; waiters poll `stop()` / abort so a timed-out
  native ASR call cannot pin sibling workers, and the shared runtime log is merge-pushed so ASR shards do
  not overwrite each other's samples. No pipeline version changed and no artifact backfill is triggered.
- **`/admin/status` "Last Run" block now reports the Build & Deploy action, not the latest enrich run.**
  Run history (`run_summary.json`) is recorded only by the time-bounded enrich (audio/ASR) workflows, so
  the at-a-glance "Last Run" card was surfacing the newest audio/ASR lane — duplicating the adjacent
  Audio/Transcribe/Diarize run cards and never reflecting the deploy that actually rendered the page.
  `build_status` now reads the GitHub env it runs under (it executes *inside* `deploy.yml`) into a new
  `kpis.last_deploy` block (`status`, `workflow`, `github_run_id`, `github_run_url`, `ts`); the status
  page renders that block, so the card shows the Build & Deploy workflow, the render timestamp, and a
  link to that Actions run. Off-CI it degrades to a link-less `local` status. No pipeline version
  changed and no artifact backfill is triggered.
- **Cross-lane record clobber in the sharded enrich workers (the `hosted_audio −16` regression).** The
  `audio` and `asr` workflows shard over the same `source_key` partition but run on different schedules,
  so both write the *same* `state/sources/<key>/episodes.json` at overlapping read→write windows. Each
  run pulled state once at start, held it for its whole multi-hour run, then pushed back the **whole**
  record file — so an ASR run that started before an audio run hosted new audio re-uploaded its
  start-of-run `audio` block on finish, silently erasing the freshly hosted URLs (and, symmetrically, a
  late audio run could erase transcripts). The scoped push prevented cross-*shard* clobber but not this
  cross-*lane* lost update. Now a scoped run owns only its lane's artifact block
  (`records.protected_blocks_for_lane`: `audio` vs `transcript`) and, on push, re-reads the freshest
  remote per owned source and preserves the block it doesn't own (`records.merge_preserving_foreign`,
  `statesync.push_records_merged`/`fetch_remote_records`); a present-but-unreadable remote skips that
  source's push rather than clobber. `stages.LANE_STAGES` (one source of truth, enforced in `run_stages`
  and the global queue) keeps each lane to its own work-class stages so it never re-derives a foreign
  block. Because the status KPIs read straight from the record store, this also stops the periodic
  `/admin/status` `hosted_audio`/`transcripts_synced` numbers from bouncing backwards after an ASR-only
  update. The block/lane registries are designed to extend to the near-term `diarize` lane (review/12
  §H5/§H6).
- **Admin status now reports latest telemetry per pipeline stage.** `/admin/status` keeps the existing
  newest-lane `stage_totals` for compatibility, but now also exposes `backlog.stage_runs` keyed by
  stage (`audio`, `transcript`, and future stages such as `diarize`). Each entry points at the latest
  completed logical run that actually reported that stage, with sibling shard totals aggregated, so a
  later ASR-only run no longer makes the audio row look like "not run." Scoped `run_events/` remain
  upload-only and are not deleted by later lane pushes. At-a-glance now includes Audio / Transcribe /
  Diarize run-status cards next to Last Run. The Hosted Audio card also shows feed-visible audio
  coverage, not-hosted count, and stale re-encode count, while the Transcripts card surfaces the
  text-only/provider bucket that sits between synced transcripts and missing ones. Linked Video counts
  are now config-aware: direct-provider records are counted as linked only when `extract_audio` is
  false; with the production default `extract_audio: true`, unhosted direct records are audio backlog.
  The run-status cards now render warning-level alerts in yellow separately from run-level errors in
  red. Workflow cache steps were updated to Node 24-compatible `actions/cache@v5` / restore `@v5`,
  and the temporary `FORCE_JAVASCRIPT_ACTIONS_TO_NODE24` runner override was removed now that GitHub
  runners default to Node 24. No pipeline version changed and no artifact backfill is triggered.
- **Admin status actuals now use source records and the work manifest instead of overlapping feed
  rows.** `/admin/status` headline totals for archived meetings, hosted audio, linked video, storage,
  stale items, and issue counts are now aggregated once per canonical `source_key`, so combined feeds
  and per-board feeds no longer hide or double-count source records. The backlog block derives a fresh
  work manifest from records and overlays live `work.json` sidecar state such as shard/dispatch leases,
  while shard `run_events/` continue to drive last-run telemetry.
- **Audio #11 source-cache no longer forces non-AAC audio into an M4A container.** The per-run source
  cache now remuxes provider audio into a local Matroska audio copy (`.mka`) instead of writing
  `*.m4a` with the iPod muxer during download. Final materialization still writes podcast M4A, but the
  identity path now probes both codec and bitrate: only under-cap AAC is stream-copied, while MP2/MP3/
  PCM/other source codecs are transcoded to AAC. No pipeline version was bumped: already-hosted audio
  is left as-is, and deferred/failed source-cache items retry naturally through the normal audio lane.
- **Audio #10 encode-failure follow-up: Granicus storms are now cross-shard capped and classified.**
  `provider_rate_limits.granicus.com: 2` is still the per-process cap, but audio has four shard jobs;
  the new `provider_distributed_leases` layer uses B2-compatible soft lease candidate objects so
  shards share one aggregate Granicus limit for ffprobe/ffmpeg media reads. Live probes on 2026-06-15
  showed 1–8 concurrent short Granicus ffprobe/ffmpeg reads succeed from this client, while Audio run
  #10 failed under sustained 8-way Actions overlap, so production starts at 6 aggregate Granicus slots
  rather than dropping to a conservative 3–4. ffmpeg/ffprobe 403/429 stderr is now classified as
  `rate_limited`, source-cache throttles no longer immediately fall through into a second direct render
  attempt, and a run-local circuit breaker pauses new Granicus media work after repeated throttles.
- **B2-compatible provider leases.** The first cross-shard lease implementation used S3 conditional
  `PutObject` (`IfNoneMatch="*"`), which Backblaze B2 rejects with `NotImplemented` and broke
  post-merge `Build & Deploy` while fetching Granicus feeds. Leases now use only ordinary
  upload/list/delete operations and are scoped to ffprobe/ffmpeg media reads, not the shared
  `requests` adapter.
- **Swagit legacy concat probes now use the same browser UA and provider slots as other media reads.**
  The Addison 55844 failure was reproduced: the page parser finds three legacy segments and the
  concat planner is registered before silence planning, but the first segment's MP4 is unreadable
  (`moov atom not found`) and its HLS playlist returns 404, so publishing partial audio would be
  unsafe. The planner still defers that episode, but healthy legacy segments are no longer falsely
  deferred by bare ffprobe calls without the Granicus-compatible UA or rate-limit guards.
- **Feed-health fixes for Dallas meeting links and edited-timeline audio duration metadata.** Dallas'
  `meetings_url` now points at the live Swagit archive URL instead of the old `dallascityhall.com`
  page whose TLS certificate fails Python Requests verification. Edited/non-identity timelines now
  record `audio_duration_served` from the EDL's served-length total even when ffprobe reports a
  slightly rounded container duration or an existing record carries that stale rounded value. No
  pipeline version was bumped: already-hosted audio is not re-encoded, and affected records self-heal
  as the audio lane revisits them through reuse, credit, or encode paths.
- **`-user_agent` is now passed only for remote ffmpeg/ffprobe inputs (regression from the granicus
  UA fix).** The browser-compatible `-user_agent` was added to *every* ffmpeg/ffprobe invocation, but
  the encode pass reads the **local cached copy** from the source-cache (`/tmp/citypods_src_*`), and
  `-user_agent` is an HTTP-only option — ffmpeg errors `Option user_agent not found` on a `file:`
  input. The first post-fix Audio run (#6) hit this on ~1,300 cache-hit encodes (`returncode=8`,
  zero hosted). New `_ua_args(url)` emits `-user_agent` only when the input is `http(s)://`; local
  files (and insert assets) omit it. Verified end-to-end with real ffmpeg (remote → UA sent + works;
  local → no UA + encodes). `_download_audio`, `_render_identity`, `_render_filter`,
  `_probe_audio_bitrate` all route through it.
- **PR preview no longer depends on live providers (was failing/ballooning on provider outages).**
  The preview ran `citypods build --phase render` with **no record store**, so it fetched all ~84
  feeds live just to have something to render — slow, and the *only* thing that could fail it (a
  granicus connection-timeout storm, amplified by a concurrent Audio run, produced 33 errors → exit
  1). New `citypods build --no-refresh` renders **purely from the record store with zero provider
  connections** (`SourcePipeline.render_from_records`; an empty store renders an empty feed, not an
  error). `preview.yml` now restores the `build-state-*` Actions cache (read-only, no B2 creds — a PR
  can read its base branch's caches) and runs `--phase render --no-refresh`: ~seconds instead of
  minutes, deterministic, and immune to provider availability. Production deploys are unchanged (they
  still refresh + already fall back to `archive_from_records` on a fetch error). URL/contract
  validation continues to live in `contracts.yml`.
- **Swagit deep-link contract check no longer false-fails on the SPA player route.** Swagit's
  `/play/{id}/{t}` is a client-side route the server `404`s on a direct request — even the real
  chapter-anchor timestamps the watch page itself links — so the contract check's `HEAD` (which
  assumed a server-resolvable 2xx, true only for Granicus' `?starttime=`) flagged a false breakage.
  The check now, on a 4xx for an SPA-style path-timestamp deeplink, confirms the scheme is still
  current by finding the deeplink's path on the live watch page (`citypods/contracts.py`,
  `_is_spa_seek_url`). The deeplink *generation* was always correct (it matches the page's anchors).
- **Granicus CDN UA block round 2: drop bot-disclosure form from `USER_AGENT`.** After the initial
  Granicus UA fix landed (`Mozilla/5.0 (compatible; citypods/0.1; …)`), Granicus CDN updated its
  bot-detection to also block the `(compatible; citypods/…)` disclosure form — the Monday contracts
  check failed the next day (`arlington-tx` `media-fetch`, issue #300). `USER_AGENT` is now a plain
  Chrome-on-Linux string (`Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 … Chrome/124.0.0.0
  Safari/537.36`) with no citypods identifier; this is the only form that reliably passes CDN
  bot-detection. Also fixed: `_download_audio_file` in `stages.py` was using its own bare
  `citypods/0.1` session instead of the shared `USER_AGENT` constant — same 403 risk, now unified.
- **Granicus audio now downloads — the CDN `403` was a User-Agent block, not signing/rate-limiting.**
  `archive-video.granicus.com` `403`s non-browser User-Agents; our bare `citypods/0.1` UA (and
  ffmpeg's default `Lavf/…`) were blocked, so Granicus audio had **never** materialized (every run
  encoded only swagit). `USER_AGENT` (`http.py`) is now browser-compatible, and `media.py` passes it
  to ffmpeg/ffprobe via `-user_agent` on every remote fetch (`_download_audio`, `_render_identity`,
  `_render_filter`, `_probe_audio_bitrate`). PRs #245/#250/#251 had misdiagnosed this as a
  signing/rate-limit issue and only tested against a **mocked signed redirect**, so it passed CI while
  failing live. To prevent a recurrence, `citypods/contracts.py` gains a **media-fetch** check that
  truncated-downloads each provider's newest clip through the production fetch path (UA + protocol
  whitelist + timeout); it runs in the `-m live` suite and `scripts/check_endpoints.py` (ffmpeg added
  to `contracts.yml`), so a silent "audio never downloads" regression now fails loudly.

### Changed
- **Granicus distributed-lease TTL dropped from 3600s to 900s so a dead holder's slot is reclaimable
  in ~15 minutes instead of up to an hour.** A holder that dies without releasing (crash, SIGKILL,
  lost comms) previously pinned one of the two Granicus lease slots for the full hour-long TTL before
  `stale_leases_reaped` logic could reclaim it. This is free in renewal traffic:
  `DistributedProviderLeasePool._renew_interval` clamps the renewal cadence to 60s for any
  `ttl_seconds >= 180`, so 900/3=300 still resolves to the same 60s interval as 3600/3=1200 did — a
  legitimate fetch+encode (bounded by the 45-minute `audio_encode_timeout_minutes`) renews well
  within the shorter window. Config-only diff in `config/site_config.yml`; a new
  `test_renew_interval_is_capped_so_lowering_ttl_costs_no_renewal_traffic` locks in the
  no-extra-renewals reasoning (GH#378).
- **Audio memory admission recalibrated from Audio run #10 telemetry.** Long loudnorm/filter encodes
  in the run peaked around 9–13 GiB, beyond the old 6.5 GiB clamp. `estimate_encode_rss_bytes` now
  uses a 64 MiB/min served-duration coefficient with a 12,000 MiB max/unknown reservation, so very
  long or unknown-length filter jobs run alone against the 12 GiB budget instead of being admitted
  beside another large encode and then hitting the 1.5 GiB memory floor.
- **Audio encodes are admitted by *predicted* memory, not instantaneous free memory (stops mid-flight
  ffmpeg terminations).** The first clean Audio runs (#8/#9) hosted real audio but terminated ~46% of
  the large filter-render (loudnorm) encodes of multi-hour meetings with `ffmpeg filter-render stopped:
  mem_avail … below floor`. Root cause: admission was an *instantaneous* `mem_available` check, which is
  a **trailing** signal — a long loudnorm encode grows for minutes (memory-floor kills fired **220–1080 s**
  into encodes that peaked at up to **5.9 GiB**), so free memory still looks healthy when a *second* big
  encode starts, and the two then collide. New `MemoryReservation` (`citypods/resources.py`) admits each
  encode against a **budget** (`audio_memory_budget_mb`, ~12 GiB of the 15.6 GiB runner): each encode
  reserves its **estimated peak RSS** — `media.estimate_encode_rss_bytes`, keyed on the known-ahead
  served length (the EDL the `TimelineStage` already built, or the feed duration; a conservative default
  when neither is known) — and a new encode begins only when `reserved + estimate ≤ budget`. That gates
  on the job's *future* footprint, so ≈2 big encodes (or many small ones) overlap with headroom and a
  third big job waits instead of colliding. `native_audio_max_active` drops `4 → 3` (the hard
  concurrency ceiling); the 1.5 GiB `audio_ffmpeg_memory_floor_mb` stays as the backstop for estimate
  misses. The reservation supersedes the old `resource_guard_min_available_mb` gate for audio (that gate
  now governs only ASR). The cost-model coefficients are a first heuristic, calibratable from the
  per-encode `peak_rss` already logged.
- **Source shards are now weighted by configured feed/body count instead of raw source count.**
  `records.shard_assignment` still assigns each `source_key` to exactly one shard (so scoped state
  pushes remain safe), but it now greedily packs heavier sources onto the lightest shard. `run.py`
  passes a stable config-derived weight — the number of configured feeds sharing the source — so
  every matrix job computes the same partition while large multi-body sources like Dallas/Fort Worth
  are no longer bundled with extra small sources merely because source counts balanced.
  **Superseded:** this config-derived weight was later replaced by each source's actual pending
  audio-encode backlog (`pending_audio_work`), and — for the ASR lane only — by pending
  routing-aware transcription cost (`estimate_transcribe_shard_work`, above).
- **Per-provider (per-host) rate limiting + sharding-regression fixes (#39)** —
  ([#274](https://github.com/BashfulBits/city-meeting-podcasts/issues/274)). The first sharded Audio
  run after H6b regressed: comparing it to the last pre-sharding Enrich run, source fetches collapsed
  from a real 5–135 s spread to **all ~5 s** and produced **zero** encodes, with Granicus `403`s and
  no logged error. Root cause: 4 parallel shard jobs each concentrate their workers on a few sources
  sharing one provider CDN, and that burst throttles the tenant (Granicus answers `403`; Swagit
  returns short responses ffmpeg copies and exits 0 on — a truncated "5-second" episode that passed
  the old `size > 0` check). Fixes:
  - **`HostRateLimiter`** (`citypods/http.py`) — a process-global per-**registrable-domain**
    concurrency cap, configured by `provider_rate_limits` in `config/site_config.yml`
    (`granicus.com: 2`, `swagit.com: 2`, `civicclerk.com: 4`). Acquired by **both**
    `GuardedHTTPAdapter.send` *and* the ffmpeg fetch paths (`citypods/media.py`), so one cap bounds
    requests *and* the media downloads that actually caused the storm. Keyed by registrable domain so
    the Granicus-owned Swagit CDN (`*.granicus.com`) is matched by the host the tenant sees.
  - **403-as-rate-limit lifted into the shared layer** — `403` joins the `_ClampedRetry`
    `status_forcelist` (provider throttle, never auth, since media bytes never go through `requests`);
    the bespoke backoff loop in `GranicusProvider.resolve_media_url` is removed. The Retry-After clamp
    is preserved.
  - **Truncation safety net** — an encode that probes shorter than 50 % of the feed-declared duration
    (Granicus/CivicClerk) **or** is empty/near-empty (under a small absolute byte floor — catches
    duration-less Swagit, whose throttled `/download` produced 258-byte stubs) is failed into the
    existing #120 backoff instead of being hosted, so a throttled fetch never ships a 5-second meeting.
  - **Cleanup tool for the already-hosted bad audio** — `scripts/clear_run_materializations.py`
    (+ a `workflow_dispatch` **Clear materialization** workflow) takes an Actions run ID, parses its
    `audio encode done` lines, and resets those records (optionally deleting the B2 objects) so the
    next `audio.yml` re-encodes them. Dry-run by default. Undoes the first sharded run's truncated
    output wholesale.
  - **Balanced shard assignment** — `records.shard_index` (hash-mod, which left `audio (0)` empty with
    few sources) is replaced by `records.shard_assignment`: initially round-robin over sorted
    source_keys, later upgraded to weighted greedy packing by configured feed/body count. It remains
    deterministic, source-atomic, disjoint, and exhaustive.
  - **Accurate ffmpeg timing** — the guard's poll cadence drops from 5 s to 0.5 s so the logged
    `seconds=` reflects a child's real runtime (the 5 s cadence had made every sub-5 s fetch read as
    `seconds=5.0`, masking the truncation).
- **Sharded `audio.yml` + `asr.yml` workflows, lane-pinned (H6b)** —
  ([#273](https://github.com/BashfulBits/city-meeting-podcasts/issues/273)). The combined
  `enrich.yml` (H11b) is replaced by two dedicated workflows, each on its own concurrency group
  (`audio` / `asr`, both distinct from `pages`) and a `strategy.matrix.shard` of 4 source-shards, so
  a deploy is never canceled by heavy work and concurrent shards clear the backlog without clobbering
  records. New `citypods enrich` flags: `--shard K/N` (keep only sources assigned to shard `K`;
  source-atomic, disjoint + exhaustive across `K`), `--source KEY`, and
  `--lane {audio,transcribe,align}`. `run.py` filters cities to the shard and threads the lane into
  the two-pass queue (`audio` → audio pass only; `transcribe`/`align` → transcript pass only), and a
  sharded/scoped run uses the H11b hooks — `push_state(only_prefixes=…owned sources…)` +
  `reconcile_state(full_run=False)` — so it pushes back only the records it owns and never sweeps a
  sibling's. `audio.yml` runs `--lane audio` (no `[asr]` extra, no Whisper); `asr.yml` runs
  `--lane transcribe` (fresh faster-whisper only). The `align` lane (stable-ts forced alignment) is
  implemented but **not scheduled** — forced alignment is deferred to a later issue, so caption-bearing
  feeds get fresh transcription for now. A direct `citypods enrich` (no lane/shard) is unchanged.
- **Render-only deploy; the enrich workflow is the sole record writer (H11b)** —
  ([#272](https://github.com/BashfulBits/city-meeting-podcasts/issues/272)). `deploy.yml` is stripped
  to render-only (checkout → install → restore state → render → validate → upload → deploy): no
  ffmpeg, no Whisper model, no encodes, and the `actions: read` graceful-yield token is dropped (only
  the time-bounded heavy phase polls the Actions API). The heavy phase moves to a new
  **`.github/workflows/enrich.yml`** with its own `enrich` concurrency group, so audio/ASR work can
  never block or redden the Pages deploy. Critically, **the render phase now writes only `docs/`**:
  `build()` gates `save_records` / `push_state` / `reconcile_state` off `--phase render`, so a stale
  render push can no longer silently erase a transcript/hosted-audio that the enrich workflow wrote
  (the lost-update "record-write race" — review/12 §H6/H11b). No pipeline-version bump and no record
  migration: existing artifacts are untouched; this only changes *which workflow* persists them.
  `statesync.push_state(..., only_prefixes=)` and `reconcile_state(..., full_run=)` add the
  scope hooks H6b's source-sharded jobs will use (no behavior change at the single-writer default).

### Added
- **`reset-backoff` recovery tool + workflow — drain the #120 backoff after a fixed encode bug.** When
  a now-fixed bug made encodes fail (Granicus UA 403s #293/#297, Swagit truncation #274), each failure
  incremented the record's `materialize_attempts`, so those episodes are skipped for up to 30 days even
  though the bug is gone. Granicus never hosted at all, so `clear-materialization.yml` (which keys on
  `audio encode done`) can't reach its records. New `scripts/reset_materialize_backoff.py` scans the
  durable record store and clears the backoff fields (`attempts`/`last_attempt`/`error`) of every
  record that is **un-hosted *and* in backoff** — never touching a hosted record, the transcript block,
  or the durable `state/` snapshot. Optional `--provider`/`--source` filters (verify one provider
  end-to-end first); dry-run unless `--apply`; pushes back only the affected `sources/<key>/` prefixes.
  Dispatch via the new **Reset materialization backoff** workflow (shares the `audio` concurrency group
  so it never races an Audio run's state push).
- **GPU/ASR execution-backend interface + `local` adapter (H13)** — the pre-1.0 "compute is
  pluggable" lock ([#271](https://github.com/BashfulBits/city-meeting-podcasts/issues/271)). New
  `citypods/compute/` module, peer of `storage/`: `base.py` defines `InferenceJob(task, inputs,
  recipe_hash)` — `task` typed for the **full §5.5 verb set** (ASR `transcribe`/`align`/`diarize`
  + the reserved R3/R4 LLM verbs `summarize`/`tag`/`soundbite-select`) — plus `JobResult`/
  `JobHandle` and a `runtime_checkable` `Backend` protocol `run_inference(job)`. `local.py` wraps
  the in-process faster-whisper/stable-ts path (**byte-identical** VTT + words.json output);
  `TranscriptStage` now routes inference through `backend.run_inference(...)`, and
  `make_compute` selects the backend from `compute_backend` (`site_config.yml` default `local`;
  `COMPUTE_BACKEND` env override). Behavior-preserving refactor — `ASR_PIPELINE_VERSION`
  unchanged. The seam H6b's lane split and H14's Modal/Beam **dispatch** adapters (which return a
  `JobHandle`) both build on.
- **Stage backlog manifest + configurable prioritization policy (H5)** — shipped across three PRs
  ([#263](https://github.com/BashfulBits/city-meeting-podcasts/pull/263) ·
  [#264](https://github.com/BashfulBits/city-meeting-podcasts/pull/264) ·
  [#265](https://github.com/BashfulBits/city-meeting-podcasts/pull/265)):
  - *Ordering engine (PR1)*: new `citypods/ops/workqueue.py` — a declarative `backlog_priority` policy
    (`site_config.yml`) of composable comparator keys: `recency` (with an optional `within_days`
    horizon that collapses beyond the window so the next key governs), `recent_first`, `city_order`
    (explicit slug list, partial lists fall through), `body_order`, `feed_visible_first`. `order()` is
    the identity with no policy, so wiring it into `_materialize_set` is byte-identical by default.
    Production runs `recency: {order: desc, within_days: 30}`.
  - *Work manifest + lean sidecar + status (PR2)*: `build_manifest` derives a `WorkItem` per
    (episode, output `work_class`) from records — `audio` / `transcript-asr` / `transcript-align`,
    tagged done/queued/alignment-disabled, bucketed feed_visible vs deep_archive — persisted to
    `state/work.json` (statesync-synced) with a `lease`/`release`/`is_leased` API (the H6b substrate).
    `/admin/status` gains a backlog-by-work-class block. `order_cities_by_policy` adds coarse
    cross-source ordering to the per-city pool.
  - *Global two-pass enrich queue (PR3)*: the time-bounded `enrich` phase becomes a global,
    policy-ordered queue — prepare all sources in parallel, then process the backlog
    **newest-everywhere-first across all sources** as an on-runner **audio pass**
    (`chapters→timeline→remap→audio`, gated by the H8/H11a `native_work_gate`) followed by a
    **decoupled transcript pass**. `all`/`render` keep the per-city pool. The transcript pass is
    **dispatch-not-await-ready**: transcription/diarization will run on external workers
    ("over the wall", H9/H6b), reconciled from durable state on a later deploy — per-episode
    `audio→transcribe→diarize` order is enforced by sequential dependency-gated passes in-run and by
    manifest `state` across runs; fused vs separate execution is the backend adapter's call via
    groupable leases. Design: [`review/12` §H5](review/12-hardening-and-efficiency.md).
- **Feed-health backlog triage + provider drift (H4)**: three sub-deliverables:
  - *Rehost-backlog triage*: `check_rehost_backlog` applies a three-tier model — catching-up
    (any hosted > 0, or pipeline not yet active enough) is **suppressed** (existing issues
    auto-close via reconcile); stalled (≥ 3 of last 5 runs encoded but feed still 0 hosted) is
    **`WARN`**; real provider failures stay `ERROR`. `_load_run_history` + `run_history` threaded
    through `audit_city` / `audit_all`. 6 new tests.
  - *Provider error-rate tracking*: `_record_run_history` in `run.py` now writes a
    `provider_errors: {name: count}` dict of city-level source-fetch failures per run to
    `run_history.jsonl`. `check_provider_error_rates` in `audit.py` raises a `WARN
    provider-errors:<name>` finding for any provider with failures in ≥ 2 of the last 5 runs,
    surfacing provider drift before it turns deploys red. 8 new tests.
  - *Auto-comment on state transitions*: `audit_feeds.py` now adds a timestamped comment to an
    existing issue whenever its computed body changes (state transition), in addition to updating
    the body — making transitions visible in the GitHub issue timeline. The close-on-resolve
    comment was already in place. 5 new tests in `tests/test_audit_feeds.py`.
- **Feed-validation publish gate (H3, #53)**: `citypods validate-build docs/` scans every
  generated `*.xml`, skips redirect feeds, demotes empty feeds for known-backfill-in-progress
  cities to warnings, and exits non-zero on structural errors or unexpectedly empty feeds.
  Wired as a gate step in `deploy.yml` after render, before the Pages artifact upload, so a
  malformed feed can't slip through to production. 11 new tests.
- **H2 projection wall-clock fix + per-run telemetry**: `per_run_cap` now defaults to `None`
  (wall-clock-bounded) when `materialize_budget_per_run` is absent; `measured_inputs` calibrates
  `sec_per_ep` from `materialize_encoded` (real encodes only, not cheap re-credits); `to_markdown`
  updated to say "delete the cap" rather than recommending the removed config key; `_feed_row` adds
  a bytes-based `hours_hosted` estimate for providers (Swagit/CivicPlus) that never supply duration
  metadata; `_ResourceHeartbeat` now samples `peak_load_per_cpu` + `min_mem_avail_bytes` via
  `current_snapshot()`, and `NativeWorkGate` accumulates `total_wait_seconds`; `_record_run_history`
  persists `peak_load_per_cpu`, `min_mem_avail_mb`, `window_used_pct`, and `gate_wait_seconds` to
  `run_history.jsonl`; `build_status` returns `audio_backlog` + `transcript_backlog` sub-dicts with
  ETAs so the status dashboard shows both queues without JS math.
- **H1 issue reconciliation**: closed GH#154 (`<podcast:transcript>` — 28 tags confirmed live in the Arlington TX feed); narrowed GH#110 (ASR transcripts) to backfill + ops follow-up only; marked GH#141 (timeline epic) umbrella-only for remaining Phase R features (#153/#155/#156/#157).
- **ASR benchmark workflow (H6a)**: added a manual `asr-bench.yml` workflow that runs
  `citypods asr-bench` over maintainer-selected `city:uid` cases, compares max/med/min
  model + beam-size + CPU-thread profiles under a capped runner budget, and publishes a text report
  artifact. The CLI now accepts `--beam-size` for targeted WER/speed checks.
- **Documentation architecture & handoff**: `VISION.md`, forward-looking `ROADMAP.md`, this
  `CHANGELOG.md`, `ARCHITECTURE.md`, `SECURITY.md`, `AGENTS.md` + `CLAUDE.md`; the living canonical
  design index `review/11-technical-design-roadmap.md` + breakouts `review/12–14`; the feature
  lifecycle / doc-update contract in `CONTRIBUTING.md`.
- **Contributor scaffolding (partial #57)**: PR template, feature-request + bug-report issue templates,
  and an `area:*` / `needs-*` GitHub label taxonomy.
- **Word-level transcript timestamps**: `citypods/asr.py` now passes `word_timestamps=True` to
  faster-whisper. `ASR_PIPELINE_VERSION` bumped to `"2"`; transcripts produced after this carry
  word-level timing, which speaker diarization (#7) and phrase-level search / clip selection need.
  *(Superseded by the **H12 transcript artifact rework** below (PR #253): the served VTT reverts to clean
  segment cues, a word-level JSON sidecar is added, and version-aware gradual re-transcription is wired —
  `ASR_PIPELINE_VERSION` is now `"3"`.)*

### Fixed
- **Transcript artifact rework (H12, [PR #253](https://github.com/BashfulBits/city-meeting-podcasts/pull/253))**:
  ASR now emits a clean **segment-cue VTT** for `<podcast:transcript>` (fixing #249's one-word-per-cue
  regression and ~5× size bloat) **plus a word-level JSON sidecar** (`…-asr-<recipe>.words.json`) for
  phrase search / clip selection / diarization. `ASR_PIPELINE_VERSION` → `"3"`; already-stored **ASR**
  transcripts re-transcribe gradually across enrich runs, while provider-supplied transcripts are never
  invalidated. The word-JSON key is content-addressed and protected from orphan-GC.
- **ASR alignment fallback (H10, PR #232)**: forced alignment now uses a stable-ts faster-whisper model
  that supports `.align()`, and any alignment failure falls back to fresh transcription instead of
  skipping caption-bearing episodes.
- **Runner resource guard (H8, PR #235)**: AAC ffmpeg encodes now pin `-threads`, heavy audio/ASR
  work waits for memory/load headroom before admission, and abandoned ASR daemon inference keeps its
  worker slot until the native thread exits instead of stacking new CPU/RAM work on top.
- **ffmpeg audio memory guard**: silence detection ignores video streams, source-cache/identity/filter
  ffmpeg phases log distinct start/finish markers, and audio ffmpeg children stop when runner memory
  falls below the configured floor instead of risking an Actions lost-comms kill.
- **Deploy resilience — native work gate + one-slot audio lane (H11a, PRs #239/241/242/243/244)**:
  `NativeWorkGate` strictly serializes ASR and audio so they never run concurrently; `native_audio_max_active`
  caps the global ffmpeg encode slots; ffmpeg filter/complex threads pinned to 1; per-child peak RSS and
  minimum runner `MemAvailable` logged per encode; ASR teardown hardened to avoid post-state-push crashes.
  Together with H8, enrich now completes its full 204-min window without exit-143/lost-comms kills.
- **Audio concurrency tuning (H11a, PR #246)**: raised `native_audio_max_active` from 1 → 4 after 3
  consecutive green scheduled runs; at `-threads 1` per encode, 4 slots saturate all 4 cores while
  targeting ~8 GiB RAM.
- **`audio_ffmpeg_threads` auto-calc divisor ([PR #257](https://github.com/BashfulBits/city-meeting-podcasts/pull/257))**:
  the auto-calc for per-encode ffmpeg thread count divided `cpu_count` by `max_encodes_per_source`
  (per-source limit, default 1) instead of `native_audio_max_active` (global encode slots, currently 4).
  Latent bug — production pins `audio_ffmpeg_threads: 1` explicitly so it was never triggered, but
  clearing that pin would have assigned 16 threads to 4 cores. Config comment and regression test added.
- **HTTP Retry-After clamp (PRs #247/[#254](https://github.com/BashfulBits/city-meeting-podcasts/pull/254))**:
  the shared session honors `Retry-After` but **caps it at 120s** rather than obeying it verbatim — a
  Granicus 429 returning `Retry-After: 3600` previously caused urllib3 to sleep inside the retry loop for a
  full hour, blocking the entire build. Short, legitimate delays are still respected; a request that keeps
  failing surfaces as a `ProviderError` for the next scheduled run. (#247 first ignored the header; #254
  clamps instead, so a well-behaved provider's backoff is still honored.)
- **Granicus archive-video URL resolution (PRs #245/#250/#251)**: the adapter now bypasses the broken
  `DownloadFile.php` path by pre-following its redirect to the signed `archive-video.granicus.com` URL and
  handing ffmpeg the signed URL directly; concurrent-access `403`s (Granicus rate-limits with `403`, not
  `429`) are retried with backoff+jitter. Resolves the recurring Granicus `403` enclosure failures.

## Timeline & content-transform foundation

### Added
- **Served↔source timeline/EDL model** (`citypods/timeline.py`) unifying silence-trim, concat, intros,
  transcripts, and clips behind one served-vs-source time map (design: `review/08`; audit: `review/09`;
  INFRA-1..9, epic #141).
- **Silence trimming** (`citypods/silence.py`, `trim_silence`) — removes long lead/trail/mid-meeting
  dead air, remapping chapters and transcripts onto the served audio (#22/#111).
- **EBU R128 loudness normalization** (`audio_loudness_profile: ebuR128:-16LUFS`) (#21).
- **Multi-segment concat** (`citypods/concat.py`) for meetings split across source segments (#122).
- **Clip / soundbite extraction** (`citypods/clips.py`) — forward-maps a served range to source cuts.
- **ASR transcripts** (`citypods/asr.py`) — reuse provider transcripts first; otherwise forced alignment
  (stable-ts) or fresh transcription (faster-whisper); `asr-bench` CLI for WER/throughput (#1/#110).
- **`<podcast:transcript>`** emission for synced hosted transcripts (#11/#154).
- **Operational status dashboard** at `/admin/status/` rendered by `citypods report` (#124).

### Changed
- **Materialization budget replaced** with a wall-clock window + graceful yield: a run processes
  recordings until a shared `stop()` predicate (time window spent, or a newer Build & Deploy run queued).
  Removed `materialize_budget_per_run` / per-source count budgets (PR #128).

## Episode-record & enrichment-stage foundation

### Added
- **Append-only archive** (`records.merge_persisted`): meetings that drop off a provider feed (Granicus
  100-item cap, Swagit windowing) are retained and rendered from the full store (#52).
- **Stable episode UID** (author+body+date), **content-addressed audio keys**, and **split hashes**
  (`audio_spec_hash` vs `feed_content_hash`) for independent re-encode vs re-render invalidation.
- **Enrichment-stage pipeline** (`citypods/stages.py`): `EnrichmentStage` Protocol + `default_stages()`;
  adding a feature = adding a stage.
- **Stable feed URLs** — aliases + `<itunes:new-feed-url>` + redirect map for provider migrations.
- **No-cost feature stages**: resource/agenda links + `content:encoded` notes; chapters across capable
  providers; universal Podcasting 2.0 `<podcast:chapters>` sidecars.
- **Durable bucket-backed state** (`statesync.py`): object storage is the source of truth; Actions cache
  is latency only.
- **Resource cost/throughput projection** (`projection.py`) + `citypods report` + static what-if admin
  page; persisted `run_history.jsonl`.

## Scale, QA & discovery foundation (Phase 5 PR-A)

### Added
- **Feed-health audit** (`citypods/audit.py`, `scripts/audit_feeds.py`, `audit.yml`): staleness,
  view-cap, enclosure liveness, empty-feed, rehost-backlog checks → idempotent GitHub issues.
- **Endpoint contract tests** (`contracts.yml`, opt-in `@pytest.mark.live`) kept out of PR CI.

### Security
- **SSRF / source-URL gate** (`validate_source_url`), per-provider host allowlists, bounded
  redirects/response-size; **ffmpeg `-protocol_whitelist`**; **defusedxml** provider parsing; fetch
  retry/backoff; alias/slug collision validation.

## Earlier foundations (Phases 0–4)

### Added
- Python `citypods/` package; provider adapters for **Granicus, CivicPlus/CivicMedia, CivicClerk,
  Swagit**; one-feed-per-board generation.
- Audio materialization pipeline (ffmpeg → M4A) with **Backblaze B2 + Cloudflare CDN** (free egress).
- Static frontend (Jinja2 → `docs/`): index with instant search + group-by-city accordion, per-city
  feed pages with inline player + subscribe links, generated cover art, custom domain.
- Offline pytest suite with byte-for-byte feed snapshots; CI (`ci.yml`), per-PR preview (`preview.yml`),
  scheduled deploy (`deploy.yml`, 4h cron); incremental builds + content-hash change detection.
- **LLM context ceilings are now explicit per physical route.** The provider registry no longer
  falls back to provider-wide input/output limits; every route carries the verified model ceiling,
  including gateway-specific caps such as OpenRouter's free Gemma route. The compiler rejects a
  route missing either limit, and the generated Python/Worker catalogs are regenerated from those
  values.

- **DeepSeek V4 Flash now uses the current direct API model identifier.** The physical route sends
  `deepseek-v4-flash` while retaining the `-0731` logical alias for compatibility; the retired
  direct API identifier is no longer emitted in the compiled route catalog.

- **OpenCode model routing is corrected.** OpenCode's free DeepSeek aliases now send
  `deepseek-v4-flash-free`. The proposed LongCat route was removed because the official API
  requires authentication/billing and OpenCode Zen does not advertise a free LongCat model.


Addison verified joint subscriptions (#2011, prepared/unmerged): GUID295839 and310072
now join the existing P&Z and CPAC subscriptions; GUID276855 joins P&Z only. Council
canonical search ownership, recording UIDs and audio are preserved. Complete822-record replay
adds exactly three P&Z and two CPAC memberships, with no removals or other feed changes.
Other historical assignments remain active evidence tasks; CodeRabbit requests remain held.


Council ownership correction (#2015) prepared/unmerged:25 proved exact aliases replace broad
substrings;549->501 selector replay removes47 P&Z-only work sessions and one ceremony,
preserving all genuine Council/joint memberships, records, UIDs and hosted audio. P&Z search
attribution is corrected where Council previously matched incorrectly. TIRZ stays in Council
until its separate #2017 correction. Registered cases remain open until human merge/deployment.
No audio invalidation, pipeline changes or backfill. Full checks precede push/review.


Bond family correction (#2016) prepared/unmerged: four verified committee recordings gain
Addison: Bond Committees subscriptions with original UIDs/audio. Existing other memberships
are unchanged; canonical search attribution corrects the erroneous unmatched BZA fallback to
Bond. Council recommendations remain Council-only. No audio backfill or stage invalidation.
Cases remain open for human merge and deployed projection verification.


TIRZ ownership correction (#2017) prepared/unmerged: official dated board agenda moves only
GUID394474/UID757ab2a4aaf9bbca from Council to Addison: TIF Meetings. Canonical search
attribution changes accordingly; original raw record, UID and hosted audio remain. After the
Council narrowing,500 original Council selections remain. No audio invalidation or backfill.
The case remains open pending human merge and deployed subscription verification.

### Prepared workflow pin corrections (#2036)

- Preserve the ASR Python 3.12 constraints target while updating pinned build Actions.
- Synchronize the exact Wrangler 4.147.0 packaging assertion and deployment Action test.
- No pipeline version, stored artifact, runtime source, or production ceiling changes.

### Archive-only and 2016 joint shipped (2026-10-05)

Implemented in human-merged PR #2024 (archive visibility) and PR #2026 (joint subscription).
Their bounded implementation contracts are frozen. Main `ac0fa4bb` Build & Deploy succeeded.
CodeRabbit substantively reviewed #2024 head `56e2cb8e` with no remaining actionable issues;
#2026 was merged before its substantive review slot, an explicit review gap. No stage/audio
invalidation or backfill. Both joint feeds carry the same original UID/audio; its case is resolved.
The register now has seven open historical evidence cases, rather than eight.

Live verification: six archive UIDs absent from Public Input/Council/P&Z RSS and Public Input
browse. Five direct Public Input archive pages return 200. Luncheon UID35a78fa89c7c5c5c returns
404 at checked Public Input/Council/BZA/Briefings paths; its direct archive route remains unverified.
Public search and its expected manifest return 404; do not claim deployed search verification.
Retain these visibility/access checks and all independent historical content evidence obligations.

- Prepared Denton Special Citizens Bond Advisory Committee feed for exact GUID 28865,
  removing its Council override while preserving raw UID/audio. No invalidation or backfill.

- Shipped exact Denton ownership corrections in #2043–#2053: four Health Commission,
  two standalone Library, eight TIRZ board and one 2019 Bond committee recordings leave
  Council for dedicated feeds; the proven Council/Library joint gains Library while retaining
  Council. Raw UID/audio/source identities are preserved. No invalidation or backfill.

- Prepared exact six-record Arlington Environmental Task Force feed, removing Council
  leakage and preserving All Meetings, UID/audio. No invalidation or backfill.

- Shipped exact six-record Arlington ETF ownership correction in #2058. Original raw UID/audio
  and All Meetings preserved; no invalidation/backfill. Deployment verification pending.

Dallas exact November2023 Community Bond Task Force recording280220 leaves Council for its own feed. Original UID/audio/raw records preserved; no stage invalidation or backfill.

Four additional verified Dallas CBTF recordings gain their own feed coverage through exact GUID inclusions. Both August15 original source UIDs remain; no duplicate winner, audio change, stage invalidation or backfill.

- Dallas Economic Development ownership: replace the standing broad substring with 11
  complete institutional aliases, preserving genuine joints and existing exceptions; add a
  complete-label 2024 bond subcommittee subscription. Recurrences need no GUID pin. Preserve
  raw UIDs/audio/source records; no stage invalidation or backfill.

- Prepared #2081: separate Dallas 2024 bond Streets and Transportation with reusable complete
  institution labels, preserving standing aliases/joints and four existing GUID exceptions.
  Raw recordings/UIDs/audio stay unchanged; no stage invalidation or backfill. Cases stay open
  pending independent recording evidence and deployed ownership verification.

- Prepared #2083: exact official agenda bindings distinguish one2017Dallas bond taskforce
  meeting from two identically labeled public town halls; original UID/audio/raw title retained.
  No stage invalidation or backfill; case closure requires deployment verification.

- Prepared #2084: separate render/search/deploy jobs with same-run record/artifact handoff,
  read-only sidecar indexing and staged complete publication. Deferred/error search retains
  prior complete site; no provider refresh, record writes, schema change or stage backfill.
  Existing20minute indexing and60minute job ceilings preserved.

- Shipped #2081 in PR #2082: reusable Dallas Streets bond subcommittee ownership, preserving
  standing aliases and joint feeds. Five recordings verified deployed; six exact bindings remain open.
- Shipped #2083 in PR #2085: exact 2017 bond task-force and public town-hall subscriptions.
  All three original recording UIDs/audio verified deployed; closure evidence is in PR #2090.


- Shipped #2086 in PR #2088: EMSISD joint participant subscription. Live participant RSS and
  retained Council page verified original UID/audio; no backfill or stage invalidation.

- Prepared #2092: three verified Dallas CBTF recordings gain own subscription coverage,
  using two exact GUID pins and one reusable complete chairs-meeting alias. Preserve original
  UID/audio/raw records; no stage invalidation or backfill. Deployment proof gates closure.

- Prepared #2089: add Dallas 2024 bond Flood Control and Storm Drainage subscription using
  its complete institution label. Preserve raw UID/audio; no stage invalidation or backfill.
  Case remains open pending deployment verification.

### Prepared workflow tooling correction (#2041)

- Synchronize the exact Wrangler 4.147.0 smoke assertion with the selected tooling pin.
- Record the Node 24 CI-validated Renovate 44.139.0 validator pin.
- No runtime source, Python target, pipeline version, or stored artifact changes.
- Prepared #2087 review fix: persist working search progress separately from last-complete
  publication across Actions runs. Deferred builds retain the latest complete index while keeping
  fresh non-search pages. No deadline increase, storage writes, stage bump or catalog backfill.

### Merged backlog corrections — 2026-10-06

- #2091, #2093 and #2095 shipped Flood, three CBTF additions and Critical Facilities feeds.
  Original UID/audio/raw records remain intact; no stage invalidation or backfill.
- #2087 shipped separate bounded search and cross-run working/complete checkpoints.
  The material checkpoint fix merged before substantive new-code review; this gap is recorded.
- Live Flood RSS contains UID8280ec97799c999e with the exact retained hosted audio URL.
  CBTF additions and Critical feed remain pending deployment verification.

- Verified seven Dallas/Fort Worth deployed ownership assignments with unchanged audio;
  recorded the #2100 substantive-review gap and retained unresolved search obligations.

### Search completed-source record reuse (2026-10-08)

- Retain private per-meeting documents after source completion and whole-source cache hits.
  Changed sources reuse unchanged meetings instead of rereading every hosted sidecar.
  Existing caches remain compatible; completed sources without record entries rebuild once.
  Public search schema, audio/stage versions, schedule and two-hour budget are unchanged.

### Search HTTPS asset loading (2026-10-09)

- Search loads its manifest and vendored engine from the page origin, preserving base paths.
  Existing same-host HTTP shard URLs are upgraded on HTTPS pages, avoiding mixed-content
  blocking without rebuilding the index. Search schema, cache, budgets and audio are unchanged.

### P0 historical baseline verified complete (2026-10-09)

- Final frozen-source replay accounts for all 680 title patterns and 26,555 saved entries.
  Verified public browser search, six archive-only exclusions with retained direct pages, and
  four Dallas recordings in all approved feeds with unchanged audio URLs. Six exact-recording
  evidence questions remain explicitly open under the approved exit rule; no runtime changes.

### Review/51 P2a policy foundation (prepared 2026-10-09)

- Adds strict reviewed policy declarations, immutable template indexes and typed official proof
  packets with explicit city/source binding. Shared ownership lookup preserves exact joint
  subscriptions and existing conservative TIF guards. Legacy declarations remain unversioned.
- The shared remedy config defaults to an empty template list; no feeds/templates activate and
  no records, sources, UIDs, audio, stage versions or feed/cache hashes change. Instantiation
  performs no model/network/evaluation IO. Replay qualification and feedback persistence follow
  in separately scoped slices; synthetic transfer fixtures do not establish model admission.

P2a preview correction: dependency-free declaration validation remains in citypods/config.py;
strict template/evidence models reuse it from citypods/remedy_policy.py. Base render installations
do not require the optional Pydantic evaluation dependency. A subprocess regression blocks
Pydantic imports while loading every production feed. No dependency or workflow changes.

P2a review hardening: supplied source recording inclusions use the existing shared parser,
including for hand-built City inputs. Malformed mappings, missing values and duplicate GUIDs
remain unresolved rather than raising an unexpected exception. Valid inclusion proof and
legacy configuration behavior are unchanged; no feed or source-record changes.

Review/51 P2a shipped in PR #2213 (2026-10-09), including lightweight-render compatibility
and validated hand-built recording inclusions. Final head passed all CI; no templates activated.

### Review/51 comparison evidence (2026-10-10)

Retain model configurations, original results, scored comparisons and bounded provider
diagnostics under evals/remedy/results/p1-comparison-2026-10-10/. No production model
activation, quota, feed, audio, storage-routing or pipeline-version changes.
