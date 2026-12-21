- **FLAME MP3 encoder integration (pre-validation).** `constraints/ffmpeg.env` now pins the
  FLAME commit (`FLAME_COMMIT`), and `scripts/build_ffmpeg_static.sh` builds that libmp3lame
  statically and applies `scripts/patches/ffmpeg-libmp3lame-flame.patch`: the patch sizes
  ffmpeg's output buffer for FLAME's lookahead flush (the upstream issue #7 128+ kbps failure)
  and adds an opt-in `-flame` encoder option (default off). The chaptered-MP3 step gains
  `embedded_chapters_flame_enabled` (default false; production stays on stock LAME and the
  existing bundle pin), which passes `-flame 1` and gives FLAME MP3s their own content-addressed
  keys via `encoder` in the chapter-set hash, so pre-production tests cannot overwrite LAME
  objects. The FFmpeg build workflow also files/refreshes a GitHub issue when a bundle build
  fails, so failed FLAME builds stay visible in the issue tracker. No pipeline version or
  stored artifact is invalidated while the switch is off.
