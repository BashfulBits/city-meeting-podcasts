- **Tests no longer pin measured route context limits.** Updated catalog, moments, judging, and
  Worker route tests to compare against configured/compiled route limits instead of fixed
  constants so provider-catalog calibration PRs (such as #3899 from #3772) do not fail when probes
  update those values.
