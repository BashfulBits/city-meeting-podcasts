### Fixed

- **Stop failing large jobs that still have a route to try.** A route too small for a packet counted
  as untried when the oversize check ran, which hid the second try of a route that had timed out
  once, and the job failed `unadmissible`. Three chapter-locator jobs of 206,000 to 324,000 tokens
  failed this way on 2026-12-27.
