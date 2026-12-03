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
  applies: a generated set is write-once (re-plan and re-materialize), while a set remapped from
  retained source-time markers heals when `RemapStage` reprojects it.
- **`RemapStage` stamps the same plan identity (#2783).** Its basis was `served:<edl-version>`,
  compared against `Timeline.version` — the planner-set signature — so remappable chapters built
  from an older plan by the same planner set looked current and were never reprojected. The stamp
  is now `served:<edl-version>@<edl-digest>` too, and `_needs_chapter_remap` compares the digest
  when one is present (signature-only stamps written before this change keep the version
  comparison, so they remap only once for the version change they already detected). The
  `_GUIDANCE` text no longer claims a remap will heal a generated set: for a write-once set the
  resolution is to re-plan the timeline and re-materialize.
