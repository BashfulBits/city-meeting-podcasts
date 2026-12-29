### Fixed

- **Moments and locator replies with junk keys are kept.** A reply whose items carried an extra
  key, such as `sentence_id` or a fragment of the prompt, or an empty `{}` anchor beside real ones,
  was rejected whole and asked again. Requested fields are still validated as before.
