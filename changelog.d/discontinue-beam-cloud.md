- **Beam Cloud decommissioned.** Beam discontinued its free tier, so the active Beam ASR pull
  worker deployment was stopped and its scheduled execution is inactive. The path-scoped
  `beam-deploy.yml` workflow and the `compute_backends.beam` configuration block were removed.
  Modal external ASR dispatch and GitHub Actions workers are unchanged.
