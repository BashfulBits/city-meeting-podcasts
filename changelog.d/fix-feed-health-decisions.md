### Fixed

- Feed health no longer reports `unexpected-body` for recordings published on or before a recorded
  `not_pursued`, `excluded` or `archive_only` decision (`config/remedy_dispositions.yml`). Newer
  recordings under the same label are still reported.
- A one-word provider label that used to be stored doubled is no longer reported as new.
- A `--city` or `--issue` audit no longer overwrites the catalog-wide `deferred-audio` and
  `dead-audio` counts with the counts of the sources it looked at.
