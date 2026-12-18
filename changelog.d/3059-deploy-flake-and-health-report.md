- **Workflow health report noise and deploy retries.** The health report now groups failures by
  workflow and branch, excludes merged/closed pull request branches, marks rows recovered after a
  later success, and marks runs past the job-lookup cap as unchecked. `Build & Deploy` uses the
  real 10-minute `deploy-pages` timeout ceiling and a fourth attempt; `Deploy Beam Worker` retries
  four times with longer backoff for apt mirror outages.
