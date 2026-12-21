### Fixed

- **Remedy classifier sends `max_tokens_mode: "route_max"` and fails loud on context limits.**
  Hidden Gemini thinking tokens were consuming `max_tokens: 8192`, truncating 12-label JSON replies
  to 311–1,425 tokens and forcing repeated retries on the `interactive-classify` lane.
  `classify_unexpected_bodies` now keeps `max_tokens: 16_384` as its scheduling reservation and sets
  `max_tokens_mode: "route_max"` so the Worker sends each route's full `output_context_limit`
  (65,536 on Gemini 3.5/3.6), matching the other classifiers. If a reply is still truncated
  (`finish_reason: "length"` or Worker `output_budget_exhausted`), it raises
  `RemedyContextLimitError` without retrying and reports the context limit explicitly on the GitHub
  issue. Live `interactive-classify` calls in `submit_and_wait` also stop retrying
  `LLMDispatchTerminalError` when `failure_class == "output_budget_exhausted"`; non-live callers
  are unchanged.
