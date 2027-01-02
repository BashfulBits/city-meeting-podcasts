- **Drop unused report and feed-validation steps from `Search index`.** `search.yml` only uploads
  the search index payload and never publishes `docs/` or `docs/admin/`, yet it ran
  `Resource report` (~8m) and `Validate generated feeds` (~16m) on its discarded render before
  building the index (~2m). `deploy.yml` already runs both before publishing. Removing them trims
  ~24 minutes off each 4-hour run (~2.4 runner-hours/day) and shrinks the window for runner loss
  (both recent failures on 2027-01-01 and 2027-01-02 lost the runner at 52m).
