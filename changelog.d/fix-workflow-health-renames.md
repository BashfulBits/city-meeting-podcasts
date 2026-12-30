### Fixed

- **Workflow health follows renamed workflows.** Rows are grouped by workflow file, so a rename no
  longer leaves a row "active" under the old name. Failures on deleted branches are excluded, and
  recovered rows are listed apart from the ones still failing.
