- **Old publisher failures no longer hold `deferred-audio` open.** A `source-http-*` or
  `rate_limited` failure on a meeting over two years old, seen at least three times, is reported as
  settled instead of backlog (GH#2781). Retry timing is unchanged and no stored data changes.
