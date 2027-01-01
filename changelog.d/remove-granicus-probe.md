- **Remove unused `granicus-probe.yml` workflow.** Removed `.github/workflows/granicus-probe.yml`
  (last run 2026-09-15) and its polling entry in `contracts.yml`, keeping the standalone scripts
  under `scripts/probe_granicus_*.py` and git history. No pipeline-version bump or backfill.
