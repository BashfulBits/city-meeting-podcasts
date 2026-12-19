- **Judge eval cohort re-asks unanswered questions.** A judge reply that skipped or garbled some
  answers still marked its packet done, so those questions stayed missing from `results.json`
  (nemotron: 40 of 609, plus 25 of 97 chapter-start copies; qwen: 2). `run` now sends the
  unanswered items of a finished packet again as a new packet, and counts one that stays
  unanswered as `unanswered` instead of repeating it. Existing answers are untouched.
