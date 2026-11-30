### Fixed

- **Static search index build no longer spends most of its time re-doing the same work.** Four
  costs in `citypods/search.py`/`chapters.py` compounded per record.
  `episode_served_chapters()` computed the full `timeline_digest` of every episode's EDL just to
  ask "is this the identity timeline?" — a `dataclasses.asdict` plus JSON encode over every
  segment, per record. `_city_for_record` re-parsed every candidate feed's body selectors on every
  call. Each record's cache hash was computed twice (current and pre-migration base-URL variants).
  And every source ended with a full gen-2 `gc.collect()`.
  Now the identity check is a cheap predicate (`timeline.is_identity_timeline`, exactly the
  `timeline_digest(...) == ""` test), owning feeds are resolved once per `(body, provider GUID)`
  per source, the legacy hash is computed only when a record's current hash misses, and the
  per-source collection is limited to generations 0-1. Shards also gzip at level 6 instead of 9
  (~2x faster for ~1% larger output).
  Measured on a catalog-sized synthetic corpus (6,367 records / 42 sources, 600-segment EDLs): a
  cold index build dropped from 59.5 s to 25.2 s and a one-shard rebuild from 14.9 s to 13.3 s,
  with peak RSS unchanged (~3.5 GB). Cache identity is unchanged: shard hashes, per-record hashes
  and written shard bytes are byte-identical to the previous code, so no stored index is
  invalidated and no backfill is required.
