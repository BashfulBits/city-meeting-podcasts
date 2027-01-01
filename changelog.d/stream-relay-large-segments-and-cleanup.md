- **Stream relay handles high-bitrate segments, cleans up aborted prefetches, and names the failing
  endpoint.** Replaced the per-segment 2 MiB assumption with a 60 MiB batch cap (under the 64 MiB
  session response limit) and automatic batch halving when a high-bitrate response still hits the
  limit (fixing `sanantonio_74520d94-090c-4f16-b684-30809b6f8a5a.mp4` at 5.7 Mbps). Error messages
  now name `chunklist` or `segments?from=N&count=M`. The Worker proxy now cancels remaining
  prefetched response bodies on failure and registers `pump()` with `ctx.waitUntil`. No
  `AUDIO_HANDLING_REVISION` bump; affected recordings pick this up on their next retry.
