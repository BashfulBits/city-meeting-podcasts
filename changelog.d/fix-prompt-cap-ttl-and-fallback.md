### Fixed

- **LLM Dispatch v2 `prompt_cap_estimate` TTL and `backup_models` fallback.** Added a
  `prompt_cap_at` timestamp column to `routes` and `effectivePromptCap()` using
  `LEARNED_CEILING_TTL_MS` (7 days) so learned `err_free_prompt_cap` limits expire and re-test
  instead of pinning routes permanently. Also checked `prompt_cap_estimate` in
  `routeFitsContext()` and threaded `sizingFor` into `modelsForJob()` so `over_prompt_cap`
  refusals unlock declared `backup_models` when primary routes cannot fit the packet.
