- **FFmpeg bundle pin moves to the Clang FLAME build (`7.1.6-flame2`).** `constraints/ffmpeg.env`
  adds `FFMPEG_BUNDLE_VERSION=7.1.6-flame2` (Renovate keeps tracking the numeric
  `FFMPEG_VERSION=7.1.6`) and pins the new `FFMPEG_SHA256`; `scripts/ci/ffmpeg_pin.sh` derives
  `FFMPEG_URL` from `FFMPEG_BUNDLE_VERSION`, falling back to `FFMPEG_VERSION` when it is unset.
  The bundle includes FLAME built with Clang, but `-flame` defaults to off, so output stays stock
  LAME until `embedded_chapters_flame_enabled` is turned on.
