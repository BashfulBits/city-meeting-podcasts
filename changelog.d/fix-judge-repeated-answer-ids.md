### Fixed

- **Judging: keep answers from a looping reply.** A judge reply that repeats question ids no longer
  fails as a whole. Identical repeats count once, ids answered two ways are asked again, and the
  rest are recorded.
