- **Karpo moment questions pass the dispatch payload check, and the evaluation cohort packs
  Karpo's tag and moment questions apart.** `LiteLLMBackend._payload` still required tag rows
  (`invalid Karpo question or row`); it now uses the same `KARPO_QUESTIONS` set as `KarpoBackend`.
  The cohort harness packs a Karpo judge's tags and moments separately so tag packets keep the
  recipes they were answered under. Evaluation harness and a client-side check only; no
  pipeline-version bump, no stored record or audio invalidation.
