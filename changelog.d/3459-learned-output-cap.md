- **Learned output caps for long timeouts (GH#3459).** The dispatch Worker lowers a route's
  effective output cap by 15% steps (floor `min(16_384, configured)`) after 3 counted near-deadline
  timeouts in 72 h, with a 24 h cooldown and a 7-day median tokens/s check so short aborts, stalled
  calls, and fast routes do not lower it. The cap applies to all streamed and non-streamed routes
  at send and admission, recovers 15% after 3 fast full-cap successes or expires after 7 quiet
  days, and is visible in `/v2/stats` and the budget monitor report. Configured-route daily and
  weekly re-measurement reports output-axis timeout evidence to the new authenticated
  `POST /v2/routes:output-timeout` endpoint.
