### Fixed
- **Gemini quota errors are no longer read as "request too large" from an outdated estimate.** The
  classification now uses the claim's provider-unit size estimate, when available.
- **A wrongly learned size limit can be cleared.** `POST /v2/routes:unblock` accepts
  `clear_input_limit` instead of leaving the limit in place for 7 days.
- **Jobs no route will take are now reported.** Each claim lists how many queued jobs it read that
  had no eligible route, by model.
