- **A stalled tokenizer download no longer hangs a model lane.** Loading gives up after two
  minutes and jobs are sized from character counts, as when a tokenizer is unavailable.
- **Storage reads try five times.** With three tries, a short burst of B2 server errors could
  fail a run.
