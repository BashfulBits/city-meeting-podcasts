### Fixed
- Turned the Karpo shadow canary off (`judging.shadow_anchors: {}`): the dispatch Worker's own
  `DECISION_BATCH_KARPO_LIVE_ENABLED` flag is off, so it rejected the shadow packets and failed the
  judge run. Re-enable after the Worker flag is set (#2995).
