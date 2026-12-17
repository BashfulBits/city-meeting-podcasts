- **GCP Batch GPU passthrough.** The `gcp-batch` container now gets the NVIDIA devices and driver
  libraries, so the worker sees the L4. The first pilot found no CUDA device and stopped.
