- **Fresh ASR no longer loops on cross-segment conditioning (`ASR_PIPELINE_VERSION` 3 → 4).**
  The sequential production path never passed `condition_on_previous_text`, so faster-whisper's
  `True` default carried the previous segment's text into the next window's prompt. On one H15
  gold clip (City of Austin Special Joint Sustainability Committee) a single bad segment then
  repeated the prior sentence, ended early, and silently dropped the following ~30 s: **86.7% WER**
  inside the affected window versus **5.6%** with conditioning off. Nothing else recovered it —
  the production prompt and `temperature=0` did not. `asr.transcribe()` now decodes the sequential
  path with `condition_on_previous_text=False`; the batched pipeline already decoded without
  cross-chunk conditioning, so both paths now share that property.
  The trade is measured on audio that does not loop and is small — `d749` 0.0% → 1.1%, `038e`
  8.1% → 12.2%, i.e. 4.6% → 6.1% pooled over those two clips — against 32.9% → 5.9% pooled over
  all three gold clips. A silent 30 s omission is not recoverable downstream, so the predictable
  decode wins.
  **Backfill:** ASR-only and never ahead of untranscribed episodes; see the refresh entry.
  Provider-native and provider-aligned transcripts carry their own version strings and are never
  invalidated.
