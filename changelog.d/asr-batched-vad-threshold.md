### Fixed

- **GPU transcripts no longer drop stretches of clear speech.** The batched decode path (Modal,
  Beam, `gcp-batch`) used faster-whisper's default VAD, which removed whole passages in the first
  production transcripts (26 s, 42 s and a muffled 2 min 50 s video section across three
  meetings). It now runs VAD at threshold 0.3. Gold set: WER 4.86% -> 4.36%, omitted 3.01% ->
  2.70% (within noise), no extra text over ten dead-air clips, no Spanish window translated. The
  sequential CPU path is unchanged. Evidence in review/67 §5.12.

### Changed

- **`ASR_PIPELINE_VERSION` 4 -> 5.** Backfill: stored transcripts are **not** invalidated.
  Finished fresh-ASR transcripts from versions 3 and 4 are marked `refresh` and replaced only after
  workers have no untranscribed episode left to claim, newest meeting first, inside each backend's
  budget cap; the old transcript stays served until replaced.
  `defaults.asr_refresh_stale_transcripts: false` turns that off. Modal and Beam redeploy on
  merge. A `gcp-batch` image must be rebuilt to pick it up.
