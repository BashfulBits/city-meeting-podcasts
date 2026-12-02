### Fixed

- **The token-budget monitor no longer flags reservations on request-rate-only routes.** A
  reservation is only spent from a provider token bucket (`tpm`/`tpd`), so on a route with
  neither, a large or small one changes nothing. The monitor now passes the compiled route
  catalog into its `usage_today` check and skips `reservation_too_small` /
  `reservation_too_large` for those routes, while still reporting slow calls. This clears the
  `judge:sibling` finding on the NVIDIA and OpenRouter Nemotron 3.5 Super legs
  (19,101- and 16,234-token p90 replies against a 2,048-token reservation, all of it reasoning
  output on routes that declare no token quota). `judge:sibling` is unchanged: its jobs are sent
  with `max_tokens_mode: route_max`, so 2,048 is only the scheduling reservation.
