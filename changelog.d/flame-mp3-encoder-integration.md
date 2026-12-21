- **FLAME MP3 encoder integration (pre-validation).** `constraints/ffmpeg.env` now pins the
  FLAME commit (`FLAME_COMMIT`), and `scripts/build_ffmpeg_static.sh` builds that libmp3lame
  statically and applies `scripts/patches/ffmpeg-libmp3lame-flame.patch`: the patch sizes
  ffmpeg's output buffer for FLAME's lookahead flush (the upstream issue #7 128+ kbps failure)
  and adds an opt-in `-flame` encoder option (default off). The chaptered-MP3 step gains
  `embedded_chapters_flame_enabled` (default false; production stays on stock LAME and the
  existing bundle pin), which passes `-flame 1` and gives FLAME MP3s their own content-addressed
  keys via `encoder` in the chapter-set hash, so pre-production tests cannot overwrite LAME
  objects. FLAME is built with Clang (`FLAME_CC=clang`) so its portable x86_64 vector
  quantizer is selected instead of the scalar fallback; the build checks `quantize.c` macros
  and fails if `FQ_NEON` is not active. The FFmpeg build workflow also files/refreshes a GitHub
  issue when a bundle build fails, so failed FLAME builds stay visible in the issue tracker. No
  pipeline version or stored artifact is invalidated while the switch is off.
