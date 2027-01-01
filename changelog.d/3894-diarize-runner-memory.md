- **Diarization worker on GitHub runners:** its default budget for audio decoded
  ahead is 2 GB (one longer recording can exceed it), and it stops with its log intact when the
  runner is nearly out of memory (GH#3894).
- **Work queue memory:** the queue is built from one source's records at a time, with the same
  result, so it no longer needs more memory than a GitHub runner has (GH#3894).
