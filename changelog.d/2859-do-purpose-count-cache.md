### Fixed

- **A full lane no longer costs a queue count per refused request.** The dispatch Worker counted a
  lane's queued rows (up to its cap) on every enqueue and ingress preflight. A producer sending
  thousands of one-job requests at the full 1,402-job `chapter-titles` queue read ~6M Durable Object
  rows on 2026-12-02, past the free tier's 5M/day. A "full" answer is now remembered for 30 seconds
  and forgotten when any job is leased; "has room" is never cached, so the cap cannot be exceeded.
