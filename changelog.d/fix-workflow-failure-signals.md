- **Quieter, clearer workflow failure signals.** The LLM deferred sweep now counts records
  refused by the dispatch Worker's daily Durable Object allowance as deferred, not failed. The
  Workflow health issue shows failed runs against runs that executed, so a workflow that fails half
  the time no longer reads the same as one that failed once.
