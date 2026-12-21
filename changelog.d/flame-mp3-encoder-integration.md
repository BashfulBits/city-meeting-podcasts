- **FLAME MP3 encoder build (pre-validation).** `constraints/ffmpeg.env` now pins the FLAME
  commit (`FLAME_COMMIT`), and `scripts/build_ffmpeg_static.sh` builds that libmp3lame statically
  and applies `scripts/patches/ffmpeg-libmp3lame-flame.patch`: the patch sizes ffmpeg's output
  buffer for FLAME's lookahead flush (the upstream issue #7 128+ kbps failure) and adds an opt-in
  `-flame` encoder option (default off). FLAME is built with Clang (`FLAME_CC=clang`, from the
  pinned `clang` apt package) so its portable x86_64 vector quantizer is selected instead of the
  scalar fallback; the build checks `quantize.c` macros and fails if `FQ_NEON` is not active. The
  FFmpeg build workflow also files/refreshes a GitHub issue when a bundle build fails, so failed
  FLAME builds stay visible in the issue tracker. Production stays on stock LAME and the existing
  bundle pin (`FFMPEG_VERSION=7.1.6`); no pipeline version or stored artifact changes.
