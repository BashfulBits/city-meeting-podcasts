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
