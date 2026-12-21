- **Unexpected-body remedy uses Gemini Helium with Gemini Hydrogen fallback.** Set
  `REMEDY_MODELS` to `gemini/gemini-helium` followed by `gemini/gemini-4-hydrogen`, add both
  to the `interactive-classify` lane, and configure Gemini Helium and Gemini 4 Hydrogen routes
  on both Gemini keys with 20 RPD, 250k TPM and 5 RPM each. Recompile `llm_routes.json`,
  `dispatch_limits.json` and `ingress_reservations.json`. This changes model routing only; no
  pipeline-version bump and no stored record or audio invalidation.
