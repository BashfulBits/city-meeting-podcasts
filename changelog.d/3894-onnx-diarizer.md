### Added

- Diarization no longer depends on the Google TPU. A portable ONNX engine
  (`citypods/diarize_onnx.py`) writes the same private artifact, voiceprints and clustering tree as
  the TPU worker, and the new `ASR: diarize` workflow runs it on GitHub runners under the same
  leases. The pipeline version stays 4, so nothing already diarized is redone (GH#3894).
