- **The TPU dispatcher also runs diarization.** One Spot VM works on `transcript-diarize` next to
  the two for transcription, which are offered capacity and budget first. A preempted VM's
  spending is no longer counted twice (review/72 §16).
- **A busy budget ledger no longer ends a TPU run.** A claim that lost eight write races in a row was
  read as a spent budget.
