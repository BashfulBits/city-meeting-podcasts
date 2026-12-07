### Added
- **Transcript-window chapter title fallback (GH#2859, review/62 §14.30):** Added
  `citypods/chapter_title_transcript.py` and wired it into `ProviderChapterTitlesStage` and
  `embedded_chapters.title_gate` (`TITLE_SOURCE_TRANSCRIPT = "transcript"`) so chapters left in
  `provider_fallbacks` or `POSITION_ONLY` are titled from their full `[start, end)` transcript
  section, with automatic reopen when ASR backfill populates `transcript_key`.
