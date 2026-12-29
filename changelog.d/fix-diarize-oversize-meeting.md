- **Oversized diarization deferred.** Diarization no longer admits a meeting whose predicted
  memory use exceeds the whole runner ceiling. One 15-hour meeting was claimed first on every run
  and killed the runner; it is now deferred with a run warning. No pipeline version change; stored
  results are unaffected.
