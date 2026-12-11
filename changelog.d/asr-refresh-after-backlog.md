### Added

- **Older transcripts are replaced after the backlog.** Pull workers (GitHub, Modal, Beam) re-do
  fresh-ASR transcripts from an older `ASR_PIPELINE_VERSION`, newest first, only once they have no
  untranscribed episode of any duration left to claim. `defaults.asr_refresh_stale_transcripts`
  turns it off.
- **A one-off credit can be capped for its lifetime.** `budget.campaign` keeps a backend's spend
  ledger from rolling over monthly, so a $250 cap cannot be spent twice across New Year.

### Fixed

- **GitHub worker names.** The internal GitHub worker, production's transcription path, now passes
  the meeting vocabulary.
