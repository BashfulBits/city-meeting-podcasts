- **Bounded merge-push memory footprint on `ubuntu-24.04` runners (Refs #2859).** Fixed late-run
  runner drops where `push_records_merged()` overlapped live `pipeline` and `build_manifest`
  record caches on a 15.6 GiB host while holding 16 concurrent `remote`/`local`/`merged`
  episode dicts in RAM (`_MERGE_PUSH_MAX_WORKERS = 4`, explicit dict release + GC, and cache
  reclaim before finalize). Also skipped no-op record/calendar rewrites and dirty-journal marks
  when serialized contents on disk did not change.
