### Fixed

- A Karpo shadow packet whose recipe is blocked by its terminal-failure marker no longer uses up
  the run's shadow allowance. The judge skips it (up to 20 per model per run, counted as
  `shadow_blocked:<model>`) and sends the next packet, so the same blocked packets can no longer
  stall the shadow sample on every run (#2995).
