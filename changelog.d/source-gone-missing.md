- **Removed recordings are marked missing.** When a source URL answers 404/410 on a repeat
  attempt, the episode leaves the feeds and is rechecked every 30 days, instead of being retried
  as `timeline-cache` forever with a dead enclosure published. Applies only to episodes with no
  hosted audio; records are kept.
