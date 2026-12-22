- **External diarize pull worker (`review/76 §6.2`)**: Added `ExternalDiarizeWorker`
  (`citypods/compute/diarize_worker.py`) with `SherpaEngine` and `TpuEngine`
  (`scripts/tpu/diar_engine.py`), `diarize-engine` record lane isolation, `@diarize` lease
  namespace reaping in `reconcile_compute` and `compute reconcile --dry-run`, zero-HEAD-check
  adoption from `ep.diarization` in `NativeDiarizeStage`, and the `gcp-tpu` backend policy in
  `config/site_config.yml` (sharing the `$250` `gcp-credit-2026-12` cap with `gcp-batch`).
- **Diarize worker storage preflight**: a `transcript-diarize` worker now probes only R2 and the
  private B2 bucket (it never writes to public audio storage), and a refused Backblaze PUT, which
  botocore surfaces as `ConnectionClosedError`, is reported as a likely missing write permission.
- **Diarize worker prefetch**: `ExternalDiarizeWorker` fetches (and, for `TpuEngine`, PCM-decodes)
  the next few planned items on background threads while the current one is on the chip
  (`CITYPODS_DIARIZE_PREFETCH`, default 8, 0 disables, bounded by decoded memory,
  `CITYPODS_DIARIZE_PREFETCH_GB`, default 12). Speculative and lease-free: the claim loop, leases
  and commits are unchanged, adopted items are not fetched, and a failed prefetch falls back to an
  inline fetch. - **Diarize worker host/chip overlap (default on; set a switch to 0 to disable)**:
  out-of-order consumption of the prefetch window (`CITYPODS_DIARIZE_OUT_OF_ORDER`), background
  artifact upload (`CITYPODS_DIARIZE_ASYNC_UPLOAD`) and an overlapped host phase for the TPU engine
  (`CITYPODS_DIARIZE_OVERLAP_CLUSTER`, `TpuDiarizer.begin`/`finish`). Measured on a Spot v5e over 24
  audio-hours: 645x to 1,160x realtime wall (about 1,500x steady-state), outputs byte-identical.
  Records are queued only after the background work succeeds. See review/72 §14.4.
- **Deferred-work failure accounting and memory bound**: a failed background host phase or upload
  now releases the lease (`failed`) or abandons it (storage failure, retried later) and moves the
  item out of `completed` in the run summary; three consecutive storage failures abort the run
  (non-zero exit). Items in background work are capped by decoded bytes
  (`CITYPODS_DIARIZE_FINISH_GB`, default 6) as well as count, and count against the prefetch cap.
- **End-game ordering** (`CITYPODS_DIARIZE_ENDGAME_LONGEST_FIRST`, default on): once the remaining
  items all fit the prefetch window, the longest ready one runs first so the last item in flight is
  a short one. Measured gain 2-4 s per 12-item run, within noise; the end-of-run tail on that mix is
  the one 7 h recording's host phase (12-15 s). See review/72 §14.4.
