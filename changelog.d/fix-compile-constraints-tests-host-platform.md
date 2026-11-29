### Fixed

- **Compile-constraints behaviour tests no longer fail off Linux/amd64.** The linux/amd64 target
  gate added to `scripts/compile_constraints.sh` (GLiDE GPU runtime lock, #2846 series) exits before
  the timeout/retry logic, so `tests/test_ci_install_ffmpeg_libs.py`'s two
  `test_compile_constraints_*` cases failed on every macOS/arm64 developer machine while passing in
  CI. They now stub `uname` alongside the other external commands they already stub, so the tests
  stay host-independent instead of only green on the CI runner.
