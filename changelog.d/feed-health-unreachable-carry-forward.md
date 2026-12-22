- **A provider outage no longer resolves open feed-health issues.** When a feed's fetch fails,
  every other per-feed check is skipped, and the reconciler now treats those feeds as not
  evaluated: their rows, `first_seen` dates and confirm-before-open timers are carried forward
  instead of being closed as "Resolved" and re-filed on the next healthy run.
- **Feed-health repairs can be scoped to one issue.** `audit.yml` takes an `issue` input, the
  issue guidance points at it (an unscoped repair probes the whole catalog and does not finish),
  and a queued audit no longer cancels a running one. An `--issue` run now only updates or closes
  rows for the feeds it audited.
