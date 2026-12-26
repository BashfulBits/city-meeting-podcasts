- **Fewer TPU reloads.** Dispatcher VMs claim 128 recordings per run instead of 32, so state and
  model are reloaded less often. `gcp-tpu` `max_inflight` is 1000 to match.
