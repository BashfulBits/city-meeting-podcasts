- **Token-budget monitor names each route's own deadline (GH#2975).** The `slow_calls` row now
  reports the route's `response_timeout_seconds` as its ceiling instead of a hardcoded 720 s, so a
  call aborted on the 780 s OrcaRouter/NVIDIA GLM leg no longer reads as a 720 s overrun (and a
  route without a declared deadline claims none). The report also guards its `/v2/stats` request:
  the Worker truncates the `failure_class` filter at 10 names and one filtered response shares a
  single row window, so the monitor now fails loudly rather than silently dropping a class, and a
  test pins the acted-on classes × routes to the Worker's 1000-row filtered window so
  `provider_response_timeout` cannot crowd the other classes out as the catalog grows.
