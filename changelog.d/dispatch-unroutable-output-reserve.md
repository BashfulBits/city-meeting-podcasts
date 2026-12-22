### Fixed

- **Jobs near a route's burst limit no longer stay queued forever.** The claim's eligibility check
  reserved the job's full `max_tokens` while dispatch reserves the measured output forecast. Both
  now reserve the forecast, so such a job runs, or fails back to its producer if it is too large.
