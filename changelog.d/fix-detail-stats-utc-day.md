### Fixed

- **Yesterday's LLM stats are now really yesterday's.** `GET /v2/stats?detail=1&utc_day=` ignored
  the day, which would have failed the daily token-budget monitor.
