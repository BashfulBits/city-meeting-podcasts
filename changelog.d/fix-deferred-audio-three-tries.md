### Changed

- **`deferred-audio` counts a recording after its third failed try.** Earlier failures are ordinary
  retries. A real new fault reaches the tracker about three days later; the 8-try and
  stopped-retrying warnings are unchanged.
