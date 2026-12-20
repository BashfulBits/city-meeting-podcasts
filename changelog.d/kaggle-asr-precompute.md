- **Kaggle kernel can prepare VAD and features ahead of the GPU (experimental, off by default).**
  `kaggle-dispatch --precompute` (canary input `precompute`) makes the kernel run Silero VAD, chunk
  collection and mel-feature extraction in its prefetch threads and hand the GPU worker the
  features, which it replays into the unchanged `BatchedInferencePipeline.transcribe`. The
  25-item canary showed that step was about 20% of GPU time with the GPU waiting. Output was
  byte-identical (words JSON and VTT) to the unsplit path on the production turbo model, with the
  language given and detected, on a meeting and a dead-air clip. The profile gains `prepare_s`.
  Decoded-audio memory is reserved at 2.8x while a recording is prepared and 0.8x after. Not
  enabled in scheduled runs until a canary A/B shows a net win on the 4 vCPUs. No recipe,
  artifact or pipeline-version change.
- **Kaggle kernel profile shows whether the GPU is really busy.** The `_run` profile and the
  canary job summary gain `resources`: per-GPU `nvidia-smi` utilization and peak memory (overall
  and while a worker held an item) and CPU busy share of the vCPUs, sampled once a second. Each
  item row also reports the time inside CTranslate2's `encode`, `generate`, `align` (a GPU decoder
  pass plus the DTW on the CPU) and `detect_language` calls across the whole `transcribe` call
  (setup and generate), so what is left of `setup_s + generate_s` is serial Python. Timing only;
  output is unchanged.

