### Fixed

- **An OrcaRouter 429 no longer spends the shared 800/day pool on a long `Retry-After` alone.**
  `orcarouter-daily-window` matched `free_rate_limited` plus any wait over 120 s, and `own_rpd`
  raises the route's counter to the whole pool, which blocks every sibling route until the UTC
  reset. On 2026-12-02 one 429 at 09:48Z did that to GLM, DeepSeek V4 Flash and HY3 for the rest
  of the day: `rpd_count 800/800` against 4 requests actually made, six `r6-moments` jobs held,
  and a fresh one-token call answering 200 at 18:04Z. The wait now has to corroborate — it must
  land within 15 minutes of the next 00:00 UTC, or our own share of the pool must be at its limit
  — and the Durable Object vetoes the day outright when its own pool total is below the limit.
  A `free_rate_limited` that fits neither window takes the bounded per-route buffer instead.
- **An OrcaRouter free-tier cap refusal is read as this job's size whatever `Retry-After` it
  carries.** The cap rule required the header's absence, so a cap-shaped 429 with a header fell
  through to the daily rule. It now matches on the `err_free_prompt_cap` reason, size language in
  the message, or an input at/above the route's known ceiling.
