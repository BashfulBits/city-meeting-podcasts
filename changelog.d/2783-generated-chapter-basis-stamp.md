- **Generated chapters record the plan they belong to (#2783).** A served-only chapter set that a
  planner authored itself (concat's per-segment markers) was left at `chapters_basis = "served"`,
  which `RemapStage`'s write-once path can never revisit and no audit could tell apart from a set
  matching the current audio — so a re-planned timeline silently left markers pointing outside the
  served duration. `TimelineStage` now stamps such a set `served:<plan-signature>@<edl-digest>` at
  the moment the planner that produced it also fixes the timeline, and never re-stamps one a later
  plan left alone, so an older set stays visibly stale. The digest is load-bearing: a re-plan by the
  *same* planner set leaves `Timeline.version` identical, so the signature alone would report a
  stale set as current — the `timeline-chapter-out-of-range` finding compares the stamped digest
  with the episode's current `timeline_digest` and reports the mismatch (`chapters were generated
  for timeline 'silence:3+swagit-concat:1@1a2b…', current is '…@9f8e…'`). Signature-only stamps
  (legacy sets, and `RemapStage`'s remappable ones) keep the older version comparison. The
  `_GUIDANCE` text no longer claims a remap will heal a generated set: for a write-once set the
  resolution is to re-plan the timeline and re-materialize. Sets remapped from retained source-time
  markers are unchanged and keep self-healing.
