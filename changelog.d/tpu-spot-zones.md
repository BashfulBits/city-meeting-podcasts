### Changed

- **Expand and reprioritize TPU `v5litepod-1` Spot zones.** `DEFAULT_ZONES` in
  `scripts/compute/gcp_tpu.py` now lists all 12 US `v5litepod-1` zones (excluding non-US zones to
  avoid cross-continent transfer charges and latency to Backblaze B2 `us-west`). Untested zones
  closest to `us-west` come first, followed by untested US East zones, with `us-east1-c` and
  `us-west1-c` demoted to the bottom due to heavy Spot preemption observed on 2026-12-29/30.
