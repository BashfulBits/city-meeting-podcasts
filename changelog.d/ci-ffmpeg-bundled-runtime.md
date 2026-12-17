- **CI: FFmpeg runtime libraries now ship inside the pinned B2 archive.** The self-built archive
  bundles its shared-library closure under `lib/` with `$ORIGIN` RPATH plus license notices, so
  host jobs no longer apt-install FFmpeg runtime libraries, and new codec dependencies are carried
  automatically by `scripts/build_ffmpeg_static.sh`. `constraints/ffmpeg.env` is the single
  version/SHA pin (loaded by `scripts/ci/ffmpeg_pin.sh`), and every apt package used by FFmpeg
  builds, the Audio runner image, and OCR steps is pinned in `constraints/ubuntu-noble-apt.txt`
  and enforced by `scripts/ci/apt_pinned.sh`. Renovate tracks the FFmpeg version and apt pins.
  OCR installs keep the shared hardened `scripts/ci/install_ffmpeg_libs.sh`. No pipeline version
  changes.
