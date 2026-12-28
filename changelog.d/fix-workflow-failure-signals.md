- **Quieter, clearer workflow failure signals.** The LLM deferred sweep now warns instead of failing
  when every refused submission hit the dispatch Worker's daily Durable Object allowance. The
  Workflow health issue shows failed runs against runs that executed, so a workflow that fails half
  the time no longer reads the same as one that failed once.
