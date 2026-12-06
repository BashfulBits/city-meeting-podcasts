- **Karpo FP8 Run:ai streaming (`citypods.judging.karpo_stream`, #2995):** Added an optional
  `derived_fp8` manifest path that streams pre-quantized FP8 shards via `runai-model-streamer`
  with GCS generation/size preflight and per-tensor SHA-256 verification before GPU copy, and
  pinned `runai-model-streamer` / `runai-model-streamer-gcs` in the `decision-gpu` lane.
