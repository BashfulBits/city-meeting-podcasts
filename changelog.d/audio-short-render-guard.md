- **Audio cut short of its plan is no longer published.** The encode guard accepted anything over
  50% of the planned length, so a source fetched short produced audio 40s short of a 224s timeline,
  which feed health then reported as `timeline-duration-mismatch`. Timelines planned against a
  single decoded source are now held to within 2s; a shortfall refetches once and then backs off
  as `truncated`. Already-stored audio is left as-is (no pipeline-version or spec-hash change).
