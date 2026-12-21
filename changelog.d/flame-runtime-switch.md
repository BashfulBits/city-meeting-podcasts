- **Chaptered-MP3 encoder and bitrate switch (off by default).** `citypods/embedded_chapters.py`
  now records `encoder` (`lame` or `flame`) and `kbps` in `embedded_audio`, and folds a
  non-default encoder or bitrate into `chapter_set_hash` so FLAME and resized MP3s get their own
  keys; default LAME at 96 kbps keeps the existing payload and every existing key stays valid.
  `embedded_chapters_flame_enabled` (default false) passes FLAME's `-flame 1` flag, and
  `embedded_chapters_mp3_kbps` (default 96) sets the MP3 bitrate separately from
  `audio_max_kbps`, so the hosted M4A recipe and `audio_spec_hash` do not change. A changed
  encoder or bitrate re-encodes from the M4A, keeps the old MP3 serving until the new one is
  uploaded, and leaves the old object for `audio-gc`; the sync audit validates the stored
  encoder and bitrate. Both values are wired from `config/site_config.yml` into the audio stage
  and its dirtiness check.
