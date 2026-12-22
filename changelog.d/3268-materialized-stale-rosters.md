### Fixed

- **Keep recent stale rosters in the normal minutes loop.** Recent materialized episodes with an
  older roster parser version now stay in the normal loop, so unusable or changed-URL stored
  minutes are re-fetched or OCR'd instead of clearing the roster and votes and marking them
  `unverified`. Only episodes outside the materialize window use the stored-text-only reparse
  path (#3268).
