- **TPU diarization no longer pauses between runs.** A VM works through one queue for its whole
  life, and both TPU jobs can hold 5,000 unsettled recordings instead of ending early at 1,000.
