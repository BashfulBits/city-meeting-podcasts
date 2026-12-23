- **TPU transcription worker (review/72 §14 step 2)**: `gcp-tpu` can run
  `transcript-asr` with greedy Whisper large-v3-turbo, writing the same VTT and word sidecar as the
  other lanes under the same recipe hash. It reuses the external worker's claims and record commit,
  shares the lease-free prefetch with the diarize worker, and needs a separate public-bucket write
  key. It stays off until listed under `compute_backends.gcp-tpu.tasks` (§15 cutover).
  A Spot v5e run measured 4.52% gold-set WER and about 310x realtime.
