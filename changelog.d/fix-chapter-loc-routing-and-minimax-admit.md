### Fixed

- **DeepSeek V4 Flash overflow routing.** Added `deepseek/deepseek-v4-flash` ->
  `deepseek/deepseek-v4.1-flash` to `model_routing` in `config/provider_limits.yml` so pinned
  DeepSeek V4 Flash jobs can overflow to BeatAPI's V4.1 routes when V4 routes are exhausted.
- **Context-limit admission ratio in `routeFitsContext`.** Scaled `input_token_estimate` by
  `admitRatio` (matching `inputSizeRefusal` and `_exceedsEveryLiveCeiling`) instead of the
  conservative TPM `inputRatio`, unblocking MiniMax M3.1 Flash packets between ~551k and ~649k
  estimated tokens that were admitted by `chapter-locator` but stuck on `no_eligible_route`.
