### Fixed

- **Cut-off downloads are caught for every provider with a readable source header.** The check that
  compared a Granicus copy with its source now also covers direct MP4 sources elsewhere (a Travis
  County budget hearing had lost its last 27 minutes). With no Worker route, the source is read a
  second time; two reads that agree are kept. HLS playlists are not covered. No pipeline version
  bump.
