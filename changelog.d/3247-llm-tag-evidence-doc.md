- **Corrected review/59 on LLM-produced tag judging (#3247).** The test-date note said production
  never judges LLM-produced tags. `tag_task._evidence` now reads the quote's `start`, so the
  evidence window is centred on the quoted words (#2995). The note now says so, and that stored
  answers are not re-asked yet (#3247).
