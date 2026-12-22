- **FLAME MP3 slide-art no-op.** When the stored MP3 already matches the best plan available
  because a slide's art is still missing, the audio lane now returns its upload slot and defers
  as `art-unavailable` instead of setting a 24-hour failure and consuming one of
  `embedded_chapters_per_run`.
- **Worker cron trigger for `audio.yml`.** Added `audio` at :43 every four hours to
  `config/producer_triggers.yml` and wired `repository_dispatch` plus `producer_schedule_guard.sh`
  in `audio.yml`, so the Cloudflare Worker starts audio runs like the other crons. The audio lane
  ignores a queued schedule fallback when deciding to yield, and the guard window is 230 minutes,
  so a long dispatched run is not cut short and then skipped.
- **FLAME rollout cap raised to 200 per shard.** `embedded_chapters_per_run` moves from 50 to
  200 uploads per audio shard (up to 800 per run); measured 50/shard shard time was 42 minutes on
  the slowest shard, so 200/shard is expected to finish near 168 minutes, inside the 204-minute
  stop budget and the 4-hour trigger interval.
