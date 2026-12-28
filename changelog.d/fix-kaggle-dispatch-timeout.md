### Fixed

- **Kaggle dispatch timeout and cancellation cleanup.** `kaggle_dispatch.dispatch` now parses each
  source's record file once per dispatch (trimming large fields unused by transcription selection),
  stops selecting after 20 minutes so it can push what it has before the 45-minute workflow limit,
  and releases already-claimed leases on cancellation (including `SIGTERM`).
