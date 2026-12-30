### Fixed

- **CI install flakes.** A timed-out `apt-get update` is retried once without the Azure mirror, and
  a failed Renovate validator install is retried once.
