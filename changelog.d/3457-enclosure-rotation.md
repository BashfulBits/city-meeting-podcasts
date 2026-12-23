### Added

- **Daily dead-enclosure rotation** (GH#3457). The audit probes 200 served audio links a day:
  every link that failed before, publisher links about weekly, then a slice of hosted files. A
  link is reported after failing on two runs, stays reported until it answers again or stops being
  served, and 403/429 answers are ignored. State is kept at
  `feed-health/enclosure_probes.json` in the storage bucket.

### Changed

- **One issue per failing source.** `dead-enclosure` now lists counts per status and a few examples.
  `--enclosures` adds each feed's newest three links to the same probes. The provider re-resolve
  step is gone: a fresh URL reaches the record before the second run confirms a failure.
- **Unevaluated checks stay open.** A run that did not probe enclosures no longer closes the
  `dead-enclosure` issue.
