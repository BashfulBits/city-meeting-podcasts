### Added

- **The new-feed audit tests media.** It resolves and probes a spread of each feed's recordings,
  oldest to newest, and fails when they are not there, so a broken media path is found before it
  fills the `deferred-audio` tracker.
