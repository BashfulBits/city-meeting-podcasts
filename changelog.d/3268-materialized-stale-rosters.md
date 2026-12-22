### Fixed

- Minutes text no longer diverts recent materialized episodes with an older roster parser
  version into the archive-only stored-text path. They stay in the normal loop, so unusable
  or changed-URL stored minutes are re-fetched or OCR'd instead of clearing the roster and
  votes and marking them `unverified`. Only episodes outside the materialize window use the
  stored-text-only reparse path (#3268).
