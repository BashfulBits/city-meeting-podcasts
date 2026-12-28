### Fixed
- **LLM daily quotas follow the provider's day.** The Worker now reads each route's daily-quota timezone. Compiled routes carried
  none, so a Gemini daily-limit refusal was booked on the UTC day, not Google's Pacific day, and
  could keep a route shut for a whole day of unused quota. `POST /v2/routes:unblock` also takes
  `clear_daily_count` to recover a wrongly spent day.
