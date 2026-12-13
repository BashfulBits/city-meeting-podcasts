- **Chapter locator.** Re-enabled `nvidia/nemotron-3-ultra-550b-a55b:free` in the
  `chapter-locator` lane (`config/site_config.yml`) and pooled it in
  `select_production_locator_models` up to `NEMOTRON_TIMEOUT_SAFE_INPUT_TOKENS` (200,000) without
  changing recipe hashes; added one-shot cross-model verification for 0-anchor split parts in
  `chapter_locator_split_stage.py` and `stages.py`.
