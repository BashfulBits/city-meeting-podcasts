### Changed

- **GPU workers (Modal, Beam, GCP) decode batched, without the names list.** About 2.6x faster at
  equal accuracy on the gold set (4.86% vs 4.75% WER). With names, batched decoding skipped speech,
  so it gets no prompt. Its captions are
  re-split from word timings into sentence-length cues. CPU workers stay sequential with hotwords.
  Set by
  `compute_backends.<name>.tasks.transcript-asr.batch_size`.

### Added

- **`gcp-batch` backend for the one-off GCP credit.** Cloud Batch Spot L4, $250 lifetime ledger
  budget (an
  estimate-based stop, not a billing cap; watch billing), with
  `scripts/compute/gcp_batch.py` to set up, build and submit it. Nothing is submitted without
  `--yes`.
