### Fixed

- A migrated Swagit recording that is missing from both the download bucket and Granicus's file
  archive is now fetched from the HLS stream its video page plays, instead of being marked removed.
  A stream copy is checked for skipped segments by decoding it.
