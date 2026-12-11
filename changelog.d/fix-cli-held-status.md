- **CLI build summary `held` status.** Handled `CityResult.status == "held"` in
  `citypods/cli.py` (`_run_build`) instead of raising `KeyError: 'held'` during `render`.
