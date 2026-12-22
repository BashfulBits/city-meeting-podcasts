### Fixed
- **Tokenizer offsets can no longer be poisoned.** LLM dispatch no longer strands queued jobs after
  misreading a provider error as a token count. A request ID or a per-minute quota limit could
  become a model's learned tokenizer offset, after which no route would accept that model's counted
  jobs. Offsets above 20,000 tokens are now dropped when read, so the bad stored values stop
  applying as soon as the Worker deploys.
