- **Diarization worker on GitHub runners:** it holds at most 2 GB of decoded audio ahead, and stops
  with its log intact when the runner is nearly out of memory (GH#3894).
- **Work queue memory:** the queue is built from one source's records at a time, with the same
  result, so it no longer needs more memory than a GitHub runner has (GH#3894).
