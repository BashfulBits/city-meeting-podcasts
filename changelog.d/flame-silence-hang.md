### Fixed

- **FLAME no longer hangs on very quiet audio.** The FFmpeg bundle is now `7.1.6-flame3`, with
  FLAME built from our fork's fix (marcoarment/flame#9). One 15-hour recording made the encoder
  run until the 3-hour limit; it now encodes with the same `-flame 1` settings.
