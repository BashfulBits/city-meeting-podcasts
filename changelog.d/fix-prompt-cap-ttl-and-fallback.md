### Fixed

- **LLM Dispatch v2 `prompt_cap_estimate` TTL and `backup_models` fallback.** Added a
  `prompt_cap_at` timestamp column to `routes` and `effectivePromptCap()` using
  `LEARNED_CEILING_TTL_MS` (7 days) so learned `err_free_prompt_cap` limits expire and re-test
  instead of pinning routes permanently. Also checked `prompt_cap_estimate` in
  `routeFitsContext()` and threaded `sizingFor` into `modelsForJob()` so `over_prompt_cap`
  refusals unlock declared `backup_models` when primary routes cannot fit the packet.
- **LLM Dispatch v2 structural oversize check honors the Gemini per-minute input quota.**
  `_exceedsEveryLiveCeiling` now treats a Gemini route as unable to take a job whose admission-scaled
  input exceeds the route's `tpm`, matching `pacing.js` (`input_over_minute_quota`). Previously a
  learned `input_accepted_max` above `tpm` made the route look structurally able, so a job that
  pacing refused forever was neither dispatched nor failed `unadmissible`, and the producer never
  re-planned it smaller (8 `topic-tags:tagger` jobs queued for ~4.8 days).
- **Packed route ledgers written before `prompt_cap_at` still parse.** `parsePackedRoutes` reads an
  absent `prompt_cap_at` as `0` (a present value is still validated), so the deploy cannot reject
  the live packed state. Backup activation keeps the size gate on the structural path.
