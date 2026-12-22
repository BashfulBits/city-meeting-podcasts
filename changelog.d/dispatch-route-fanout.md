### Changed

- **Fast routes take several jobs per dispatch tick.** A route may set `max_jobs_per_bundle`
  (1-6) in `config/provider_limits.yml`; its jobs run concurrently at the coordinator's planned
  spacing. Flash Lite routes use 3, OrcaRouter GLM 2. The six-call limit per tick is unchanged.
