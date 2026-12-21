- **Chaptered MP3s move to FLAME at 64 kbps (GH#3348).** Production sets
  `embedded_chapters_flame_enabled: true` and `embedded_chapters_mp3_kbps: 64` against the pinned
  Clang FLAME bundle (`FFMPEG_BUNDLE_VERSION=7.1.6-flame2`). The encoder and bitrate fold into
  `chapter_set_hash`, so every existing 96 kbps LAME MP3 becomes stale and is replaced under a
  new key; the old MP3 keeps serving until its replacement is uploaded. Replacement runs newest
  first at `embedded_chapters_per_run` (25 uploads per audio shard, 100 per 4-hourly run), and
  weekly `audio-gc` removes old LAME objects after the 21-day orphan quarantine. The hosted M4A
  recipe and `audio_spec_hash` are unchanged. The sync audit validates the stored encoder and
  bitrate.
