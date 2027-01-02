- **Judging (`runner.py`).** Record `ValidItems` counts when `ctx.submit` returns a synchronous
  `JobResult` (previously only collected `JobHandle` replies wrote `valid` rows, leaving immediate
  results uncounted in `llm_packing_report.py`).
