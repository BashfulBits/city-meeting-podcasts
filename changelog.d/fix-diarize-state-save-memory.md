- **Diarization state saves use far less memory.** The speaker-evidence file is no longer built as
  one in-memory string when saved. That step added several GiB at the end of a run and repeatedly
  lost the runner along with the run's work. The file's contents are unchanged.
