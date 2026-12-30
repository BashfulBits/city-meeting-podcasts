### Changed

- **Diarization version 4, tuned on human labels (review/76 §3).** The clustering threshold drops
  from 1.05 to 0.9: on 31 labeled clips, speech credited to the wrong speaker fell from 13.5% to
  5.0%. `speakers.diarize_work_enabled` is on, so every hosted episode in every city is queued for
  the `gcp-tpu` worker, which stores voiceprints and clustering trees in the private bucket only.
- **The diarize stage no longer computes.** With `speakers.stage_compute_enabled: false` it only
  publishes what a pull worker stored, because `sherpa-onnx` cannot write the re-cut sidecar.
  Already-published speaker turns stay until their version 4 artifact exists.
