- **Unconfirmed media verdicts get their confirming fetch.** The timeline stage's completion marker
  hid an unchanged episode from the silence/availability pass, so a `suspected_empty` meeting sat
  on one silent confirmation indefinitely and never reached `confirmed_empty` (Fort Worth City Plan
  Commission `5e9e1deb`, unrechecked since 2026-11-28). `records.availability_recheck_due` now
  re-dirties the timeline stage and bypasses EDL reuse: one backoff base (1 day) after the last
  check for `suspected_*`, and the flat 30-day cadence for confirmed-dead/partial verdicts.
- **Withheld media no longer files `timeline-chapter-out-of-range`.** Its stale hosted object is out
  of every feed, so the chapter-range check skips it like the other duration checks (GH#795, #2990).
