- **Failed audio is retried even when nothing else about the meeting changes.** A recording that had
  left the publisher's listing, or that already had a hosted file when a later step failed, was
  never picked up again and held the `deferred-audio` ticket open. A failure that has not been
  retried for over 45 days now opens that ticket by itself.
