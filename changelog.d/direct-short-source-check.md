- **Short non-Granicus direct recordings are checked against their own header.** When a direct
  MP4 copy is under half the declared meeting length (for example, a 3-second publisher stub),
  the source cache now checks the remote audio stream header instead of rejecting it blindly as
  `timeline-cache`. When the header confirms the publisher file itself is that short, the copy is
  kept so the silence planner can record it as `silent` or `partial`. `AUDIO_HANDLING_REVISION` is
  unchanged to avoid a catalog-wide retry burst; affected settled records pick this up on their
  next scheduled retry.
