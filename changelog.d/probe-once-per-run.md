- **Source existence checks cost one request per file per run.** A missing file answers 403, which
  the shared session retried three times, and each step that used a recording asked again. The
  checks now skip those retries and remember a definite answer, sparing Worker requests.
