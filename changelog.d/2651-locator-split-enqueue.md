### Added
- Chapter locator split, enqueue step (default off, `CITYPODS_LOCATOR_SPLIT`): with the switch on,
  a packet above the route cap is planned into time-window parts and each part is submitted as its
  own locator job (own recipe hash, producer slot per new part, time order, never re-sent once
  queued or complete), and the split plan is recorded on the episode as `locator_split`. Completed
  parts are not merged yet. With the switch off the over-cap hold is unchanged; no routing-version
  bump and unsplit recipes are unchanged (Refs #2651).
