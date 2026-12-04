- **Token-budget monitor reports deadline aborts (GH#2975).** The monitor now counts
  `provider_response_timeout` — a call aborted at the route's own response deadline, e.g. 720 s —
  as a failure class with lane-named advice, and its `/v2/stats` request fetches that class.
  A `slow_calls` row also prints how many of the lane/route's calls returned no usage, which is
  where those aborts appear in `usage_today`, instead of leaving the 8 slow calls behind #2975
  readable only as latency. `chapter-titles` joins the lanes known to send
  `max_tokens_mode: "route_max"`, so its `output_budget_exhausted` advice says the model reasoned
  to the route's own limit rather than suggesting a fixed budget be raised.
