- **Prune unlisted duplicate pairs and repair legacy minutes-roster statuses.** The
  `prune-duplicate-uids` workflow gains the opt-in `resolve_unlisted_dups` input
  (`--resolve-unlisted-dups`): when every UID of one recording is absent from the live listing,
  it keeps the record with the most retained work (ties: lowest UID) and carries the rest onto it.
  New `scripts/reparse_legacy_minutes_rosters.py` and the manual `reparse-legacy-minutes-rosters`
  workflow repair records with an explicit older `minutes_roster.status` from stored minutes text
  only: it re-parses when the current extraction is usable, otherwise clears stale roster and
  votes and marks `unverified@<version>`, and restamps the completion marker. Scoped merges keep
  remote's minutes blocks, artifact links, and `minutes_text` marker when remote has a newer roster
  parser version, so a stale audio snapshot cannot undo a repair. Both tools are dry-run by default
  and write under the per-source record write lock against a fresh remote snapshot. No pipeline
  version bump.
