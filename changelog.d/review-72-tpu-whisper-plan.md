- **Spot TPU transcription evaluation plan.** `review/72` records the v5e/v6e Whisper benchmark
  against the Spot L4 path (cost per audio-hour, VAD overlap model, INT8 result), the four gaps
  that block production use, and a phased, gated evaluation plan. A new section records the
  JAX/TPU port of the diarization models (parity, device time, HBM and host-CPU needs, cost per
  1,000 audio-hours) and what is still unmeasured. Docs only; no code or production behaviour
  changes.
- **Diarization-only TPU path and sidecar design.** `review/72` §12 adds job kinds (`transcribe`,
  `diarize`, `both`), a private float16 embeddings and clustering-tree sidecar (re-cut a threshold
  in milliseconds instead of re-diarizing), a threshold policy, and a human-labeled gold-set gate.
  Adds prototype tooling under `scripts/tpu/` and `scripts/build_diar_gold.py`. No production
  behaviour changes.
- **TPU prototype results and revised plan.** `review/72` §11.6-§13 record the v5e measurements
  (diarization-only about 850x; Whisper greedy decode plus TPU word timing plus diarization 215x at
  4.52% gold WER), the sherpa-faithful diarization port and the TPU-precision finding, the gate
  status, costs, and a diarization-first revised plan. Docs and prototype tooling only.
- **Diarization engine artifact, sidecar and re-cut (review/73).** New backend-neutral modules:
  `citypods/diarize_cpu.py` (sherpa-faithful item selection, clustering, turn assembly and
  word-boundary snapping), `citypods/diarize_sidecar.py` (private float16 embeddings plus
  clustering-tree sidecar, `recut`, transcript join) and `citypods/diarize_engine.py` (engine
  artifact keyed on audio and recipe, never the transcript), plus `scripts/recluster_diarization.py`
  and the TPU prototype under `scripts/tpu/`. `DIARIZE_PIPELINE_VERSION` is bumped 3 -> 4, so the
  next diarize-stage run re-diarizes the Denton pilot once on the CPU path; nothing reads the new
  objects yet. Hold the merge until the TPU worker is ready or accept that one-time re-diarization.
- **Diarization on the existing work ledger (review/73 §6).** A private B2 bucket helper
  (`private_b2_from_env`, `PrivateB2Storage`: no public URL), `EngineStore`, and the diarize stage
  adopting stored engine artifacts, or writing its own, when `StageContext.private_storage` is set
  (off when unconfigured). `build_manifest` can emit `transcript-diarize` work items
  (`speakers.diarize_work_enabled`, default off), and `lease_source_key` gives that class its own
  lease namespace so it neither blocks nor is reaped by transcription leases. The class is not yet
  claimable: the worker handler is not built.
- **One TPU worker, three build steps (review/72 §14).** Records the decision that diarize-only,
  transcribe-only and transcribe+diarize are one `gcp-tpu` worker enabled step by step (models
  loaded once per session, serial chip work, overlapped fetch/decode/upload, same-episode pairing),
  and that TPU transcription needs its own write-capable key for the public audio bucket. Docs only.
- **Speculative decoding is conditional (review/72 §14.2a).** A step 2 profiling gate (encoder vs
  decoder vs host time, per-token time) decides whether a TPU-resident draft model is worth building.
  Docs only.
