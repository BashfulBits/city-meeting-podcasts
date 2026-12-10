- **GH#3054 stale & duplicate UID pruning.** Added `scripts/prune_duplicate_uids.py` and
  the `prune-duplicate-uids.yml` manual workflow (dry-run by default; `--apply` under
  `record_write_lock` from `main`) to remove mismatched-video duplicates and orphaned
  pre-#3064 duplicate-GUID records where a single live counterpart exists.
