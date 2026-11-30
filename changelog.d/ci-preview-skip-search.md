### Changed

- **PR preview no longer rebuilds the static search index.** `preview.yml` now renders with
  `--skip-search`, matching `deploy.yml` and `search.yml`, so a PR keeps the last complete index
  already present in the restored `docs/` instead of re-indexing the whole ~25k-episode catalog on
  every push. That inline build had grown to roughly 10 of the step's 14 minutes; the preview drops
  back to the ~3-minute render it used to be. Index changes are still covered by `search.yml`, which
  builds and checkpoints the index on its own schedule and hands it to `deploy.yml`.
