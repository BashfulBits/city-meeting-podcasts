- **A provider outage no longer resolves open feed-health issues.** When a feed's fetch fails,
  every other per-feed check is skipped, and the reconciler now treats those feeds as not
  evaluated: their rows, `first_seen` dates and confirm-before-open timers are carried forward
  instead of being closed as "Resolved" and re-filed on the next healthy run.
