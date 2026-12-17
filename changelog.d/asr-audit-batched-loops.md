- **ASR audit repairs batched-decode loops.** A new manual `asr-audit` workflow scans stored ASR
  transcripts for looped or invented text from any worker and re-decodes the looped span
  sequentially. Repairs are new `-fix` objects, with no version bump and nothing re-queued.
