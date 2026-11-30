### Fixed

- **LLM dispatch v2 `stranded_since` schema upgrade.** Added `column:jobs.stranded_since` to the
  `additiveOnly` upgrade allowlist in `LLMSchedulerDO` so compact/packed production Durable Objects
  add the column in place instead of failing startup with `Compact queue schema not ready`.
