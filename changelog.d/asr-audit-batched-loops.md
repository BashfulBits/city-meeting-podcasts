- **ASR audit repairs batched-decode loops.** A scheduled `asr-audit` workflow checks every stored
  ASR transcript once per repair version, newest first, and re-decodes any looped span
  sequentially. Repairs are new `-fix` objects, with no version bump and nothing re-queued.
