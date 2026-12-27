### Fixed

- **Let large chapter-locator packets fall back to DeepSeek.** The producer left DeepSeek out of the
  backups of every packet above its 76,000-token primary band, although the Worker already checks
  each route's own size limit. On 2026-12-27, 364 of 639 pending locator jobs could not use
  DeepSeek while MiniMax, Kimi and Nemotron Ultra were down. The Worker also completes the backup
  list of queued jobs whose primaries are all down.
