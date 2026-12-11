- **Fixed misleading oversize LLM request warnings.** Worker-refused recipes now record an
  output-aware static fit (input plus output budget against each allowed route) instead of a
  bare maximum input window, and oversize reports file one tracker per lane/reason with counts
  and samples instead of one issue per request.
