- **December 2026 Karpo gross cap raised to $20.** Raises the one-time `2026-12` override in
  `KARPO_MONTHLY_CAP_OVERRIDES` from `$10` to `$20` gross (`20_000_000` microdollars; `$16.76`
  execution headroom after the `$3.24` ancillary reserve) so Karpo can clear the queued judge-eval
  moment jobs and live backlog after hitting `budget_hold`. `2027-01` and every other month keep
  the recurring `$8/month` gross cap. No pipeline-version bump or backfill.
