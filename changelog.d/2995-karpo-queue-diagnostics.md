### Added

- Karpo diagnostics (#2995): judge runs count failed submissions as
  `errored_submit:<model>:<reason>`, using the Worker's rejection reason when the error carries one,
  so a silently rejected shadow packet is visible in the run summary. A manual, bridge-token-only
  `POST /v2/decision-batches:inspect` returns one Karpo model's jobs grouped by state, claim mode
  and terminal reason, the oldest open rows, the stored counters and the current claim. It scans
  the jobs table once and returns no payloads, keys or policies.
