- **ASR audit installs its own pinned ffmpeg.** Scheduled ASR audit runs failed with
  `FileNotFoundError: 'ffmpeg'` (23-29 per run) after `ubuntu-latest` stopped shipping
  ffmpeg, because the repair step re-decodes looped spans through a bare `ffmpeg` on PATH.
  The workflow now runs on `ubuntu-24.04`, installs the checksum-pinned static ffmpeg bundle
  used by `asr.yml`, puts it on `PATH`, and the `Check ffmpeg` step fails loudly if it is
  missing. The ledger is unchanged; the errored transcripts are retried on the next run.
