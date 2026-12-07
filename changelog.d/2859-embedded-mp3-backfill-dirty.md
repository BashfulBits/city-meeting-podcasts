### Fixed
- **Chaptered MP3 backfill never reached already-hosted episodes (GH#2859, review/62 §13.5
  step (e)):** `run_stages` re-checked audio dirtiness without `embedded_chapters_enabled`, so an
  episode whose M4A was already current counted as clean and skipped the MP3 step. Only episodes
  that needed M4A work in the same run got an MP3 (the first production run made 1). The flag is
  now passed, matching the source-level dirty set in `run.py`.
