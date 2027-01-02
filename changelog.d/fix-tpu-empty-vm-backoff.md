- **TPU dispatch: fewer near-empty VMs.** After a VM drains having completed fewer than 20
  recordings, the dispatcher waits 24 hours, not 6, before starting another of that class.
