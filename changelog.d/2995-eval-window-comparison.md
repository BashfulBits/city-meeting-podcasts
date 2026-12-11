### Added

- **Evaluation of the old LLM-tag window.** `judge_eval_cohort.py freeze` also asks each LLM tag
  question on the chapter-start passage production sent before, kept apart in `variants.json` and
  `chapter_start_answers`, so it can be scored against the same human labels (#2995).
