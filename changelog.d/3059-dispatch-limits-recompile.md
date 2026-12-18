- **Recompiled LLM dispatch limits.** `dispatch_limits.json` and `llm_routes.json` now include the
  `burst_tokens` and `quota_accounting` fields for the affected route, so the Deploy LLM dispatch v2
  Worker drift check passes on `main`.
