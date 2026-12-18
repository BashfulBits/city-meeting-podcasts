- **Audio truncation guard compares against planned served duration.** When an episode has a
  timeline, the encode guard now measures the probed output against the timeline's planned served
  length instead of the raw source duration. Silence-trimmed meetings with long gaps no longer
  look like truncated fetches and are no longer parked in backoff (fixes #3037).
