- **Direct calls to BeatAPI routes.** `compile_llm_limits.py` now gives both BeatAPI account blocks
  LiteLLM's `openai/` selector. The old `beatapi/...` selector had no LiteLLM adapter, so a direct
  call failed before reaching the provider.
