### Changed

- Karpo batch reconciliation now uses the Cloud Monitoring cost estimate as is, without the 1.15×
  safety multiplier. The billed `us-east4` GPU, delayed CPU and delayed memory rates matched the
  reconciliation constants on the 2026-12-03..05 billing export ($1.44 gross, $0.00 net after
  credits); the $8 monthly gross cap is the headroom (#2995).

### Documentation

- review/59, review/11, ARCHITECTURE and ROADMAP record the Karpo close-out: canaries passed,
  profiles measured, unattended `karpo-tick`, billing verified; the hosting comparison remains.
  The decision-batch runbook documents the reviewer-free `decision-batch-canary` environment.
