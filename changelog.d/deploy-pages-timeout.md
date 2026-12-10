- **Build & Deploy Pages timeout fix.** Raised `actions/deploy-pages` `timeout` from the
  10-minute default to 30 minutes (`1800000` ms) with `error_count: 20` and a 10-second
  post-upload metadata wait in `.github/workflows/deploy.yml`, preventing ~730 MB `syncing_files`
  deployments from aborting at 10 minutes.
