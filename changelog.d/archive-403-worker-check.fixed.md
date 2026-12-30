- **Recognize missing Granicus recordings from GitHub runners.** A 403 the
  direct check cannot read is asked again through the Granicus Worker, so they are marked missing
  instead of retrying as `rate_limited`. Stored audio failures are retried once
  (`AUDIO_HANDLING_REVISION` 7).
