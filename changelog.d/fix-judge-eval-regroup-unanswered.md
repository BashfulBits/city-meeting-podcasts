- **Judge eval cohort regroups unanswered questions.** A question a finished one-item packet left
  unanswered could not be re-asked: its re-ask was the same request. `run` now packs such
  leftovers together per judge into a new packet, and counts them `unanswered` only once that
  same set has been asked and is still unanswered. Existing answers are untouched.
