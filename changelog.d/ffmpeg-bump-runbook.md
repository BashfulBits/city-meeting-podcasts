- **FFmpeg bump runbook and CI guard.** Documented the FFmpeg bump steps in the
  `build-ffmpeg.yml` header, `constraints/ffmpeg.env`, `ARCHITECTURE.md`, `review/22`, and the
  Renovate config: dispatch the Clang FLAME bundle build, then set `FFMPEG_BUNDLE_VERSION` and
  `FFMPEG_SHA256` alongside the Renovate `FFMPEG_VERSION` bump. `tests/test_workflows.py` keeps
  Renovate on the numeric version and checks the runbook and pin invariants.
