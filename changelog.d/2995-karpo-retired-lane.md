### Fixed

- The Worker's hourly retired-lane-model sweep no longer fails queued Karpo decision-batch jobs
  (admission already exempts them from the `judge:anchor` lane's model list). It had failed every
  Karpo shadow job queued since 2026-12-07, before `karpo-tick` could claim it. A Karpo claim that
  finds no queued job also resets the stale queued count in `/v2/stats` (#2995).
