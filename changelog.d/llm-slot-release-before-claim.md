### Fixed

- LLM dispatch: finished calls now release their slot before the next claim. Early slot release
  waits 55 s (was 60 s, which landed just after the next claim) and allows two partial commits per
  bundle, so single-call accounts such as BeatAPI and NVIDIA no longer run every other minute.
