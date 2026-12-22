- **Cached source audio no longer gains about a second.** The source cache copied MP4 audio into
  Matroska, which dropped the instruction to skip packets before time zero. On some 2016-17
  Granicus recordings the silence planner then measured 1.012s more than the recording holds,
  and audit reported a rendered-duration mismatch. No pipeline version changes: affected
  episodes are corrected when they are replanned.
