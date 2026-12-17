- **Unified provider-token burst capacity and tokenizer offsets.** Replaced the separate Gemini
  input-minute window and provider-specific burst paths with one route ledger configured by
  `tpm`, reviewed `burst_tokens`, and `quota_accounting` (`rolling` or `refill`). Admission
  reserves full input plus output, waits when credit is short, settles provider usage on every
  provider, and refunds unused or failed reservations. Gemma AI Studio ceilings rise to 16,000
  with `burst_tokens: 16000`; reviewed burst values cover measured Gemini Flash, Groq Qwen, and
  SambaNova Gemma routes, while unmeasured routes default to `tpm`. Provider catalog context
  decisions may set or raise `burst_tokens` when a ceiling exceeds `tpm`.
- **Learned tokenizer under-count offsets.** The Worker learns a bounded 7-day high-water offset
  per canonical model from verified provider prompt tokens above the raw tokenizer count, adds
  it once to every counted size gate, packing decision, reservation, and refusal, and exposes
  `tokenizer_offset` from `GET /v2/calibration`. Producers cache the offset for local packet
  sizing and splitting without changing the raw counts sent with jobs.
