- **New feeds are audited before they merge.** A pull request that adds a city or feed now runs
  the `stale`, `drift` and, for a new source, `unexpected-body` checks against the live listing
  (`scripts/check_new_feeds.py`). San Antonio merged unchecked and filed two feed-health issues the
  next day (GH#3581, GH#3582).
