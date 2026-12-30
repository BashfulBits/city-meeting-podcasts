### Fixed

- **Cache trimmed source records during external-worker candidate selection.**
  `ExternalTranscribeWorker._selection_episode_for` now parses each source's `episodes.json` once
  per run (keeping a shallow copy without large unused fields like `judging` and
  `generated_chapters`) instead of re-parsing the full file for every skipped candidate in
  `_telemetry_metadata` and `_audio_seconds`. Invalidated on save and cleared at end of `run()`.
