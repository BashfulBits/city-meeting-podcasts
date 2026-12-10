- **Locator split packing with tokenizer counts**: `worker_part_tier` and `plan_split` in
  `citypods/chapter_locator_split_stage.py` now read the Worker's counted `token_limit` tier
  (`size_tiers(..., counted=True)`) and shrink split windows when `count_input_tokens` exceeds
  the model's real-token limit, falling back to `input_estimate_limit` when uncountable.
- **Choice & score question sizing**: Added `base_by_type.score: 7` and
  `per_question_by_type.score: 27` for `gemini/gemini-decision-1` in `config/tokenizers.yml`
  (within 0.9% across 1-25 live `score` questions) and unit tests in `tests/test_token_count.py`
  covering `choice` and `score` question token counting across decision and Karpo models.
