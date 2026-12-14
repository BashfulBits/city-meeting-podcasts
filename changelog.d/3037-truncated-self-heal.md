- **Truncated/throttled episodes now self-heal faster and stay visible (#3037).** Feed health
  counts the transient fetch codes `truncated`/`rate_limited`/`timeout` with the deferred
  backlog, so a stuck truncated backlog fires the deferred-audio aggregate instead of staying
  invisible. Backoff waits for those codes cap at 7 days instead of 30; other codes keep the
  30-day cap. A truncated encode now gets one in-run retry: the cached copy is dropped and
  refetched with the declared length, which falls back to the byte-verified Worker download,
  before any failure is recorded. Truncation failures persist the probed and declared seconds
  (`audio.error_probed_seconds` / `audio.error_declared_seconds`) so a short fetch can be told
  from a too-large declared length. No pipeline-version bump and no backfill: already-stored
  records are not invalidated; the shorter waits and new evidence apply on each episode's next
  materialization attempt.
- **Feed-health issues now wait for a second bad run and more transient failures clear
  themselves (#3037 follow-up).** `dead-enclosure`, `drift`, `view-cap`, `media-too-large`,
  `roster-quality` and `meetings-url-dead` no longer open a *new* issue on the first bad
  observation: `citypods/audit_confirm.py` holds the finding until the same `(check, feed)` was
  also bad on a run at least 12 hours earlier (state in `audit-pending.json`, persisted by
  `actions/cache` in `audit.yml`, enabled with `--pending-file`). Checks that already have an
  open issue keep updating as before, so no row is dropped or closed by the gate. A transient
  HEAD failure (network error, 429, 5xx) is re-probed once before `dead-enclosure` re-resolves
  or files. The timeline planner no longer records a `timeline-cache` failure when no source
  cache is configured (dry run), since that says nothing about the source. For
  `truncated`/`rate_limited`/`timeout`, backoff restarts from one day after every 8 attempts
  (stateless, never faster than daily) so long-stuck episodes get a fresh try without the manual
  reset script.
