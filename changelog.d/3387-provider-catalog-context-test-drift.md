- **Provider catalog context test drift.** LLM policy, scheduler, and tag-capacity tests now
  derive route limits, fit boundaries, and batch targets from `config/provider_limits.yml` and the
  compiled catalog instead of pinning old probe values. Catalog publication validation runs those
  consumer tests, so context-cap calibration PRs stay green when route ceilings move.
