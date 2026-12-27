### Fixed

- **Hold rolling token windows to the per-minute limit.** The LLM dispatch Worker no longer fills a
  rolling per-minute token window up to a route's `burst_tokens`. Calls that share a minute are held
  to the route's `tpm`; the burst now applies only to a call alone in its window. Gemini Flash Lite
  was sent up to 320,000 tokens a minute against a 250,000 limit, and most of its calls on
  2026-12-27 were refused with a 429.
