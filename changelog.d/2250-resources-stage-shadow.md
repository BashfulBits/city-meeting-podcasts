- **Review/64 PR 4: shadow `ResourcesStage` (GH#2250).** New `resources` record block
  (`links`, `recipe_hash`, `sidecar_key`; omitted when empty, so records are byte-identical while
  off), a flag-gated stage that finds statute cites in the transcript, verifies each URL with
  `verify()` and writes a content-addressed ledger sidecar `resources/<recipe>.json` (kept in the
  GC live set). It renders nothing and is only registered when `resource_links.enabled` is true
  (default false); no recipe-hash or pipeline-version change for any existing stage.
