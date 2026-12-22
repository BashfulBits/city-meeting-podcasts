### Fixed

- **Recordings with much less audio than video are no longer refetched forever.** When a Granicus
  archive file arrives through the Worker at exactly its declared size, audio under half the
  declared length is kept and judged by the partial-recording check, instead of being treated as a
  cut-off download.
