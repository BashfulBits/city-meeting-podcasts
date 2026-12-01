### Fixed

- Reference-only chapter title candidates no longer stop mid-phrase: wrapped agenda entries are
  joined, long ones shorten at a clause or word boundary, and a literal `\u0026` is decoded.
- Recorded maintainer labels for the new title rule: 35 of 60 complete, 0 wrong items; deterministic
  titles are closed out in favor of the LLM title lane.
