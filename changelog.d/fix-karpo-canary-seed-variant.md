### Fixed
- Karpo canaries can run again after an image rebuild: `karpo-canary` takes an optional
  `--variant` label (workflow input `karpo_variant`) that gives the same pinned fixtures fresh job
  ids. Without it the ids are unchanged, so a finished canary still replays as a no-op. Needs the
  `llm-dispatch-v2` Worker deployed before use; no backfill or pipeline-version change.
