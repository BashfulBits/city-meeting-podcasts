### Fixed
- **Provider-catalog `/apply` logs why its validation tests failed.** The public comment names only
  failing test IDs, so a CI-only failure could not be diagnosed. The last 150 lines of the pytest
  output now go to the workflow log (not the comment).
