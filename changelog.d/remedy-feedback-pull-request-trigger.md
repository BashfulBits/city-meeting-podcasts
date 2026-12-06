- **Remedy feedback runs again on PR close (fix).** GitHub began refusing `pull_request_target` on
  public repositories by default (~2026-12-02), so every PR close made `remedy-feedback.yml` fail
  with `startup_failure` and no decision event was recorded live. The workflow now triggers on
  `pull_request` (`closed`, `reopened`); the job guard (same-repo head, `github-actions[bot]`
  author, remedy marker, human sender) and the `main`-only checkout are unchanged, and
  `signal_from_event` accepts both event names. Remedy PRs opened before this change keep no
  `pull_request` trigger and are recovered by the daily reconciliation. Design note: `review/51`.
