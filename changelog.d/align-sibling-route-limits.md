- **Primary and secondary routes share token limits.** Routes that call one upstream model on one
  endpoint (two Gemini accounts, BeatAPI's two provider blocks) now carry the same
  `input_context_limit`, `hard_input_ceiling` and `output_context_limit`: the largest of either.
  Provider-catalog `/apply` applies this to every PR it opens, and a test rejects a config that
  drifts.
