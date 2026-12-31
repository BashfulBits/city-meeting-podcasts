- **Records are saved as small update files (switched off).** A save uploads what it changed, in
  `state/record-updates/`, instead of the source's whole `episodes.json` (up to 440 MB for a few
  KB). Readers and writers understand both forms; a later change turns it on once no run of older
  code is left (review/80).
- **TPU workers no longer stop the chip for bookkeeping.** The queue is built and records are
  saved in separate processes, budget and leases settle per batch in the background, the model
  loads while the state downloads, and diarization claims ahead of the chip.
- **Smaller diarization artifacts.** Turn voiceprints are stored as binary float32, about a
  quarter of the size, with no change in value.
