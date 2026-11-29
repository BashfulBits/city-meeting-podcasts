### Fixed

- The feed-health audit's GH#849 served-duration self-heal now writes the top-level
  `served_duration_seconds` as well as the legacy `audio.duration_served`. The top-level field
  wins on read, and lane merges re-derive the legacy field from it. Healing only the legacy field
  was a no-op that the next merge reverted, so a probed `--persist-timeline-integrity` pass never
  cleared a stale value and the no-probe `timeline-duration-mismatch` /
  `timeline-short-coverage` checks re-filed it every day. Denton Public Utilities Board 3ebb6a9a
  hit this: the hosted audio probes at 4006.614 s, matching its EDL, but the record was stuck at
  4009.972 s.
