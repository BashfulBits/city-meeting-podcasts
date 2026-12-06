### Changed

- Karpo batch reconciliation now uses the Cloud Monitoring cost estimate as is, without the 1.15×
  safety multiplier. The billed `us-east4` GPU, delayed CPU and delayed memory rates matched the
  reconciliation constants on the 2026-12-03..05 billing export ($1.44 gross, $0.00 net after
  credits); the $8 monthly gross cap is the headroom (#2995).

### Documentation

- review/59, review/11, ARCHITECTURE and ROADMAP record the Karpo close-out: canaries passed,
  profiles measured, unattended `karpo-tick`, billing verified; the hosting comparison remains.
  The decision-batch runbook documents the reviewer-free `decision-batch-canary` environment.
- review/59 records the hosting decision (keep regional GCS streaming; Hugging Face needs Cloud NAT,
  GHCR-baked weights cost more), the storage-class analysis (Autoclass is the only class option
  that is never worse), the approved model-bucket cleanup, and a license correction: the pinned
  Karpo 9B/12B revisions are Apache-2.0, not a Community License.
