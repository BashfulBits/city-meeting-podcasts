- **A fixed audio bug takes effect at once.** A recording that failed to materialize waited out its
  backoff (up to 30 days) even after the code that failed it was fixed. Each failure now records
  `AUDIO_HANDLING_REVISION`; a failure from an older revision gets one retry right away. Backfill:
  every failure stored before this change (about 140) is retried once on the next Audio runs. No
  audio is re-encoded or invalidated.
