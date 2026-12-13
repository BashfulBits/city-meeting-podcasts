# Locator bundled decision judge (review/65 section 13).

- Added offline-only bundled judge in `citypods/chapter_locator_split.py`:
  one decision-model call per meeting (`bundled-choice-v1`). Each
  conflicted agenda item is one `choice` question (A/B/C... = candidate
  units). The reply gives `choice` plus per-option `probabilities` and
  `confidence`, which are more exact and easier to parse than chat JSON.
- Added `run_split_arms.py --with-judge` (OpenRouter
  `perplexity/pplx-decider-v1.3:free`, direct `POST /api/alpha/decisions`,
  same shape as `evals/decision-tagger`). Dry run `U,S4 --with-judge`:
  60 part calls + 12 worst-case judge calls = 72 base, within 84 cap.
  Judge output is bundled per meeting, resumable, and counted in budget.
