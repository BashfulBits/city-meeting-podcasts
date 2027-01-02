- **Reflection backup route test accounts for `MAX_ROUTE_OUTPUT_TOKENS`.**
  `workers/llm-dispatch-v2/test/routes.test.js` now expects `route_max` output to be
  `Math.min(route.output_context_limit, MAX_ROUTE_OUTPUT_TOKENS)` so calibrated limits above 65,536
  (such as `kilo_reflection_beam_contributor` at 101,250 in #3899) pass.
