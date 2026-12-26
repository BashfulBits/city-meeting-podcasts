- **Packet outcome record (review/78 phase 1, #3513).** Each settled LLM dispatch job now leaves a
  payload-free row under `llm_packing/`: what was packed, how it ended, which route answered, and
  the Worker time it used. The Worker's poll answer carries the facts, including a new per-job
  `busy_ms`.
