- **`deferred-audio` files only on a real backlog (#2781).** The project-wide tracker fired whenever
  *any* episode was in materialization backoff, and backoff retries forever, so a single straggler
  kept the consolidated issue open indefinitely even while the backlog was draining. It now requires
  either `DEFERRED_AUDIO_ALERT_THRESHOLD` (5) deferred episodes or at least one episode that has
  exhausted `DEFERRED_AUDIO_STUCK_ATTEMPTS` (8) retries without recovering
  (`count_stuck_deferred`, read from the persisted `audio.attempts`), and the message names the
  stuck count so the case that will not drain on its own is explicit. Transient backoff now stays
  silent and the issue closes as it should.
