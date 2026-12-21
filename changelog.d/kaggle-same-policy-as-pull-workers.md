- **Kaggle dispatch follows the same work policy as the other pull workers.** It used to take only
  untranscribed episodes in the preferred durations. It now takes candidates in the phases
  `ExternalTranscribeWorker.run()` uses: untranscribed in the preferred durations, then the other
  durations (known lengths under `prefer_min_duration_hours`, 4 h on Kaggle), then older-version
  transcripts to refresh newest first (`defaults.asr_refresh_stale_transcripts`, review/67 §7.6),
  each phase only after the previous one drained (not cut short by the item cap, the probe cap, or
  an item held back for the wall budget). Lease probes are now bounded like the pull workers'.
  Today the refresh phase is empty (no stored transcript is older than the current version) and the
  other-duration phase opens up shorter known-length episodes once the long and unknown ones are
  done; a later `ASR_PIPELINE_VERSION` bump makes the stored transcripts refresh candidates here
  too, with no further change. No recipe or artifact change.
