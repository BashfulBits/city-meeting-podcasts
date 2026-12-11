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
