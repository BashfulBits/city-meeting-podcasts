### Changed

- **Persistent audio failures settle sooner.** A recording failing with a code other than
  `rate_limited`, `timeout` or `truncated` is settled after 8 attempts (was 16), about three months
  of retries. It is still retried monthly and listed by the report-only `deferred-audio-settled`
  finding, but no longer holds the `deferred-audio` issue open. No stored data change.
