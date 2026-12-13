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
