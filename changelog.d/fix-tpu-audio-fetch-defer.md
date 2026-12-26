### Fixed

- **Keep recordings queued through outages.** An audio server error (5xx), timeout or dropped
  connection no longer marks a recording permanently failed. Hosted audio downloads now retry 5xx.
- **Stop one unchanged record file failing a whole transcription run.** The batch flush treated a
  file the push skipped as unchanged as a failed write, and every later recording was marked failed.
