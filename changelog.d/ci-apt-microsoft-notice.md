- **Emit `microsoft-prod.list` disable message as a notice.** `scripts/ci/install_ffmpeg_libs.sh`
  disables the broken `packages.microsoft.com` apt source on every Ubuntu runner; that routine
  step produced a `warning` annotation on every green CI run (3/3 on 2027-01-01, the only warning
  annotation across 11 core workflows on 2027-01-02). Downgraded to `::notice::`.
