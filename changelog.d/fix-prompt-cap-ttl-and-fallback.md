### Fixed

- **LLM Dispatch v2 `prompt_cap_estimate` TTL and `backup_models` fallback.** Added a
  `prompt_cap_at` timestamp column to `routes` and `effectivePromptCap()` using
  `LEARNED_CEILING_TTL_MS` (7 days) so learned `err_free_prompt_cap` limits expire and re-test
  instead of pinning routes permanently. Also checked `prompt_cap_estimate` in
  `routeFitsContext()` and threaded `sizingFor` into `modelsForJob()` so `over_prompt_cap`
  refusals unlock declared `backup_models` when primary routes cannot fit the packet.
- **LLM Dispatch v2 Gemini per-minute input quota yields to served evidence.** A single Gemini
  input above `tpm` was refused as `input_over_minute_quota` even when the route had already
  served that size (Gemini 3.5 Flash Lite accepted ~289k against a 250k `tpm`). The limit is now
  `max(tpm, learned input_accepted_max)` (`minuteQuotaInputLimit`), in pacing and in the
  structural oversize check alike, so the two agree: a job pacing refuses forever now fails
  `unadmissible` and is re-planned smaller instead of sitting queued (8 `topic-tags:tagger` jobs
  for ~4.8 days). A later size refusal still sets `input_rejected_min`, and the learned size
  expires after 7 days.
- **Packed route ledgers written before `prompt_cap_at` still parse.** `parsePackedRoutes` reads
  an absent `prompt_cap_at` as `0` (a present value is still validated), so the deploy cannot
  reject the live packed state. Backup activation keeps the size gate on the structural path.
