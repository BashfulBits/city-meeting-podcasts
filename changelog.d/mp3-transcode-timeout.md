### Fixed

- A hung chaptered-MP3 encode no longer times out an audio shard. Each transcode is now limited
  to a twelfth of the recording's length (20 to 100 minutes) instead of a flat 3 hours. On
  2026-12-25 one FLAME encode ran for 3 hours, the shard passed its 330-minute step limit and the
  run failed while pushing state.
