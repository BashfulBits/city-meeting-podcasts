- **Diarization on GitHub runners:** the worker keeps its record cache on disk, reads no audio
  ahead, returns freed memory between recordings and skips recordings over 8 hours, which stay
  queued (GH#3894).
