### Fixed
- Timeline repair flags stamped by the feed-health audit (`timeline-replan`,
  `audio-rematerialize`) now make the `timeline` and `audio` stages dirty for the flagged
  episode, so the repair is finally consumed. Previously the stage input fingerprints ignored
  the flag, `run_stages` never passed those episodes to `process`, and the audit re-filed the
  same duration mismatches (GH#2801, GH#2802, GH#2783) every cycle after a repair dispatch.
  The fingerprint gains the repair cohort only for flagged episodes: every other episode
  keeps its fingerprint, so there is no mass invalidation. Backfill story: only the ~45 flagged
  episodes re-plan and re-encode, once per `timeline_repair_cohort`; no pipeline version bump.
