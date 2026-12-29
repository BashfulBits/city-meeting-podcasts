- **Clean up stale P3 remedy jobs and keep ready P3 results publishable.** Daily P3 runs cancel and
  discard queued P3 chat jobs whose findings vanished from the current evidence while leaving
  in-flight jobs alone. Completed reports are persisted under
  `state/remedy/p3-ready/<hash>.json`; later daily runs merge them back into the report and
  evidence bundle so the publisher still opens or updates their issues, then delete the ready
  record after the publication outcome is recorded.
