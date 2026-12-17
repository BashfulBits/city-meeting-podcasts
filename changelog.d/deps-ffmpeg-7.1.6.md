- **FFmpeg `7.1.6` bundle pin.** Bumped `constraints/ffmpeg.env` from FFmpeg `7.1.5` to `7.1.6`
  with the SHA256 of the newly vendored bundled archive
  (`deps/ffmpeg/7.1.6/ffmpeg-7.1.6-linux64-static-bundled.tar.xz`). The archive bundles its shared
  runtime libraries under `lib/` with an `$ORIGIN` RPATH; the installer verifies the new digest
  before extracting `bin/`, `lib/`, and license notices. This is an output-affecting patch bump
  with no pipeline-version change and no stored-artifact invalidation or backfill.
