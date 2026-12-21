- **OrcaRouter concurrency 2 -> 4**: `config/provider_limits.yml` now gives the OrcaRouter provider
  and its three free routes four shared concurrent slots instead of two, so slow GLM 5.3 Flash
  calls can overlap. OrcaRouter publishes no concurrency limit; the shared 800 RPD pool and 10 RPM
  cap are unchanged.
