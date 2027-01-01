- **TPU workers transcribe the recent archive before comparisons.** `gcp-tpu` now takes
  untranscribed episodes past the feed window (and diarizes them), then comparison transcriptions.
  Quarantined episodes no longer hold comparisons back or make a VM end as failed (review/80 §7).
