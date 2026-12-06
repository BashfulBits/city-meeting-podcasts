### Added
- Karpo shadow canary (#2995): `judging.shadow_anchors` in `config/site_config.yml` sends up to 2
  first-tier "supported" tag packets per judge run to each of `karpo-9b-fp8` and `karpo-12b-fp8`
  through the real judge, Worker bridge and `karpo-tick` path. Shadow answers are recorded under the
  Karpo model's own identity and never join `judge:anchor` models, so calibration, display and
  escalation are unchanged.
