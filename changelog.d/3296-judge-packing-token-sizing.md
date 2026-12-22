- **Fix judge:sibling Qwen packing and use counted sizing for every producer (#3296).** The
  Worker packing preflight now accepts an `output_budget` and subtracts it from the route's
  context and burst/tpm limits, and returns a per-model `pack_ceiling_token_limit`. Judge sibling
  packets count the resolved structured-output contract and pack in the model's own tokens with
  that output reserve, so a packet near the Qwen ceiling still fits Worker admission. Tagger,
  moments, locator split, judge anchor and sibling producers now pack against counted token limits
  whenever the Worker reports counted admission and a tokenizer is available; the raw chars/4
  estimate stays as the uncounted fallback. `COUNTED_ADMISSION` is enabled by default in the
  Worker tuning.
