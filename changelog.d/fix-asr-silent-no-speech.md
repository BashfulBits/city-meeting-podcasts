### Fixed

- **Separate silent / no-speech ASR outputs from `invalid-word-sidecar`.** External ASR workers
  and Kaggle harvest/kernel now distinguish valid-empty word sidecars (e.g. `{"segments": []}`
  after VAD drops silent audio) from malformed JSON or bad timestamps via
  `is_valid_empty_word_sidecar`, quarantining them under `media_error="no-speech"` keyed to the
  current audio identity instead of looping on `invalid-word-sidecar` exponential backoff.
  `_admit_claim` also skips episodes with `media_availability.state == "silent"`.
