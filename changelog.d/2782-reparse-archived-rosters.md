- **Re-parse archived minutes rosters left on an older parser version (GH#2782).**
  `MinutesTextStage` now treats an `minutes_roster_status` with an explicit older
  `@<version>` as dirty and re-parses archived episodes outside `_materialize_set` from the
  stored `minutes-text` artifact (only when its `source_url` matches the current minutes URL),
  with no provider fetch or OCR, after the materialized set and within the same wall-clock
  budget. Rows whose stored extraction is missing or not reusable have their stale member/vote
  lists cleared, are marked `unverified@<current>` and counted as
  `minutes-archive-text-unavailable` instead of retrying forever. `check_roster_quality`
  ignores statuses with an explicit older parser version and `unverified` statuses; legacy
  statuses without `@` are still checked. The Fort Worth 2009-07-14 record
  (`uid=39d6ddbdee5a3f77`, `parsed@4`) now parses its eight present members with parser v8
  instead of reporting a disjoint roster.
