- **MP3 chapter-audio regression guard.** Adds a test proving chaptered MP3
  materialization writes only `embedded_audio` and leaves transcript inputs
  (`transcript_media_hash`, ASR recipe) unchanged, so chapter art never
  triggers re-transcription.
