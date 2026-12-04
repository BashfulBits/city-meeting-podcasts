### Fixed

- **Provider catalog rolling issue lifecycle and actionable checkboxes (#2554).** Marked already
  removed `not_entitled` routes as fulfilled in `fulfilled_choices`, stopped rendering checkboxes or
  holding issues open for `testing` candidates awaiting limit measurement, rotated open catalog
  issues after 14 days or 20 comments instead of reopening closed threads, and handed off full run
  state across runs via `provider-catalog-state-<run_id>` workflow artifacts.
