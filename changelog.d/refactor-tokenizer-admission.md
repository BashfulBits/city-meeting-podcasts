- **Tokenizer-count admission (review/69).** The llm-dispatch-v2 Worker now admits
  counted jobs on their real tokenizer counts against provider-token limits instead
  of converting the count back into a ratio of the chars/4 estimate. A new
  provider-token prompt cap (`prompt_cap_tokens`) replaces the raw chars/4
  `prompt_cap_estimate` for counted jobs, so a counted moment no longer refuses
  against a chars/4 cap below the provider's real limit. Uncounted jobs keep the
  legacy calibrated-ratio path as a last-resort fallback. Ships behind the
  `COUNTED_ADMISSION` gate (compiled 0, legacy behavior unchanged); the producer
  marks counted jobs with `input_token_count_source: "tokenizer-v1"`. No catalog
  ceiling, pipeline-version, or stored-artifact change.
