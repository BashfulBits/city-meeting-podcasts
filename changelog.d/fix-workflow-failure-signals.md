- **Red workflow runs now mean something needs a person.** The Workflow health report re-reads a
  day by the hour when it passes the API's 1,000-run cap, so it can cover the whole week and close
  when clean; it skips pull-request check failures and lists still-failing rows first. ASR audit
  fails only when errors are widespread, and an unexpected-body remedy run that classified labels
  but timed out on some batches now warns instead of failing.
