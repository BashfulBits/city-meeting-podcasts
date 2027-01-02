### Fixed

- **Workers no longer claim recordings they will refuse.** Transcription and diarization workers
  check whether they may process a recording before claiming it. A refused recording (quarantined,
  backing off, or past the run's time limit) was claimed and handed back on every run, costing four
  R2 Class-A writes each time.
