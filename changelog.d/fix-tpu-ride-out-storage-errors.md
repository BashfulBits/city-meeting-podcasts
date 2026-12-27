### Fixed

- **Keep TPU VMs running through short storage outages.** A failed worker run is retried after 5,
  10 and 20 minutes before the VM stops, and three failed VMs now hold creation for 3 hours
  instead of 24.
