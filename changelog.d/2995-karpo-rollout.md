- **Karpo Run:ai FP8 rollout & cleanup (#2995):** Removed ~130 GiB of unused GCS model copies,
  deployed the Run:ai-enabled `karpo-review59` image and `derived_fp8` manifests to both
  `us-east4` Karpo L4 jobs, verified per-tensor SHA-256 loading on both models, and enabled
  `DECISION_BATCH_KARPO_LIVE_ENABLED`.
