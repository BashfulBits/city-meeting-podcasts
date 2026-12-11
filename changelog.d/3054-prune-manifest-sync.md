- **GH#3054 prune manifest sync.** Updated `scripts/prune_duplicate_uids.py` and
  `.github/workflows/prune-duplicate-uids.yml` (via `statesync.publish_manifest_entries` and
  `--sync-manifest`) so `catalog/manifest.json` is refreshed via CAS after pruning, ensuring
  `Build & Deploy`'s `build-state-` cache restores the pruned `episodes.json` files from B2.
