### Fixed

- **Retry refused budget claims.** A dispatcher VM retries a refused first budget claim before it
  stops, so one lost ledger write no longer ends the VM and delays the next one by six hours.
