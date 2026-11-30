### Added
- Chapter locator split, merge step (default off, `CITYPODS_LOCATOR_SPLIT`): once every part of an
  over-cap packet is complete, each part is validated against its own units and merged by the
  deterministic time-window rules; the merged answer is recorded as a completed result and
  finalized by the existing locator path (same boundary artifact and episode metadata, plus
  `locator_split` with the merge conflicts). An invalid part is discarded and re-sent once, then
  the episode blocks like an unsplit locator. No routing-version bump; splitting is not enabled in
  production (Refs #2651).
