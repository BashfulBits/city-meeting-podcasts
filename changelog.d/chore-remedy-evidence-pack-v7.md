### Fixed

- Remedy evidence pack v7: compact evidence now exposes `family_key`,
  `family_episode_count`, and `family_label_count` so dated labels split across
  batches report their true recurring size, plus `token_overlap_slugs` (joint-meeting
  candidates) and `no_overlap_slugs` (coarse negative screen) per finding.
- Catch-all intent is preserved in compact evidence: feed entries keep
  `podcast_description`, add `is_catch_all`/`selector_count`, and carry a
  `body_includes` sample instead of dropping one-off history.
- Episode evidence now carries `duration_seconds`, a description snippet, and video
  presence from gather through compact samples, and batches are prioritized so
  recurring families classify before one-offs.
- Reviewer checklist in the remedy PR summary is tiered (must-verify vs policy
  judgement) and the accepted/rejected report tables share one renderer.
