- **BeatAPI: one attempt per dispatch, dead free routes removed.** Both BeatAPI providers set
  `ai_gateway_max_attempts: 1`; the AI Gateway default of 3 re-sent each failed call, so one 524
  cost three generations on a 1 call/min free account. A call that only succeeded on a gateway
  retry now fails once and is re-queued by the dispatcher. Removes the
  `gemini-3.8-flash-free`, `deepseek-v4-pro-free`, `gpt-6-astra-free` and
  `minimax-m3.1-flash-free` routes, which BeatAPI's free tier no longer lists. No other route
  serves DeepSeek V4 Pro or GPT-6 Astra, so those logical models now have no pool. The retired
  `flash-deepseek-v2` remedy plan can no longer run live (its Gemini route is gone); saved votes
  still replay, and the active `flash-deepseek-human-v3` plan is unaffected.
