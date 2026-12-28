- **Diarization state saves use far less memory.** Diarization no longer builds its speaker-evidence file as one in-memory string when saving it.
  That step added several GiB at the end of a run and repeatedly lost the runner along with the
  run's work. The file's contents are unchanged.
