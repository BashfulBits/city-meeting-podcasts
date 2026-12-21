- **Served MP3 encoder/bitrate mix on `/admin/status`.** `embedded_chapters.status_counts` now
  reports `mp3_by_format` (for example `flame:64` and `lame:96`) over episodes serving a
  chaptered MP3, and the status page shows the mix beside the `on_mp3` count. Legacy records
  without stored `encoder`/`kbps` count as `lame:96`, matching their existing keys. This makes
  the FLAME 64 kbps rollout visible without scanning episode records.
