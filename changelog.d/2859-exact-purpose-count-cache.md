### Changed

- **A full lane's queue count is cached exactly, not for 30 seconds.** The per-lane queued count
  that enqueue and `ingress-status` take is now remembered under the queue's generation (UTC day,
  today's billed-row tally, total queued counter), the key `stats` already uses. Any enqueue, lease
  or retire moves it and a refused enqueue does not, so refusals cost no reads and an opened slot is
  seen on the very next request. Replaces the 30-second "full" memory and its clear-on-lease.
