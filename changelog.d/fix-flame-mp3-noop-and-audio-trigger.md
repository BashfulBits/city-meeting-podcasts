- **FLAME MP3 slide-art no-op.** When the stored MP3 already matches the best plan available
  because a slide's art is still missing, the audio lane now returns its upload slot and defers
  as `art-unavailable` instead of setting a 24-hour failure and consuming one of
  `embedded_chapters_per_run`.
- **Worker cron trigger for `audio.yml`.** Added `audio` at :43 every four hours to
  `config/producer_triggers.yml` and wired `repository_dispatch` plus `producer_schedule_guard.sh`
  in `audio.yml`, so the Cloudflare Worker starts audio runs like the other crons.
