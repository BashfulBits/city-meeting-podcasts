### Fixed
- **Provider-catalog `/apply` no longer fails its own validation.** The fresh-lanes retirement test
  read the live state artifact whenever `GITHUB_REPOSITORY` was set, which is always true in the
  workflow, so `reconcile` was never reached. The test now clears that variable.
