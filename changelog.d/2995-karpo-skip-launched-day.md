### Fixed

- **No wasted Karpo claims on a day already launched.** The one-launch-per-model-per-UTC-day rule
  was checked only after the Worker had claimed every queued job, so each extra `karpo-tick`
  claimed, bound and released them (rewriting their rows) and ended in an admission error. The
  ledger is now read first, and the tick reports `launched_today` (#2995).
