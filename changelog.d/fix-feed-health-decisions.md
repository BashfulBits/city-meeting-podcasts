### Fixed

- **Recorded body decisions are honoured.** Feed health no longer reports `unexpected-body` for
  recordings published on or before a `not_pursued`, `excluded` or `archive_only` decision in
  `config/remedy_dispositions.yml`. Newer recordings under the same label are still reported.
- **Doubled one-word labels.** A one-word provider label that used to be stored doubled is no
  longer reported as new.
- **Scoped audits keep catalog totals.** A `--city` or `--issue` audit no longer files or
  overwrites the `deferred-audio` and `dead-audio` counts from the sources it looked at.
