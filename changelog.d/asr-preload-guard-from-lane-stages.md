- **Drive the ASR preload guard from `LANE_STAGES`.** `citypods/run.py` previously excluded a
  hand-maintained tuple of non-ASR lanes when deciding whether to pre-load a Whisper model,
  omitting `chapter-agenda`, `chapter-locator`, `chapter-titles`, `chapter`, `diarize`, and
  `speaker-identity` (masked in production by `isolates_inference`). It now checks
  `lane is None or "transcript" in LANE_STAGES.get(lane, frozenset())`.
