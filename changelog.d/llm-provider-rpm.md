### Fixed

- **LLM dispatch holds a provider's requests-per-minute limit across its models.** The Worker
  checked `rpm` per route only, so one BeatAPI account was asked for a second model inside the same
  minute and refused (about 170 refusals a day), each costing that account a call.
  The second BeatAPI account's minute is now counted from the end of its last successful call,
  which is how BeatAPI counts it.
  The primary BeatAPI account now gets 10 calls a minute and 4 at once (measured 2026-12-29),
  up from 1 and 1.
