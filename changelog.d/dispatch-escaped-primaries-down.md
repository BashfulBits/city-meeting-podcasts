- **A submitted job can no longer switch on its own backup models with an escaped key.** The
  dispatcher drops a producer's `primaries_down`, but looked for that text before parsing, so a
  JSON-escaped spelling of the key was stored and honoured. It now checks the parsed policy.
