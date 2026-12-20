- **Kaggle kernel keeps both GPUs fed (review/73 §4.4).** Download and decode now run on their own
  threads (4 and 3, more than the 2 GPUs), ahead of the GPU processes, and the next free GPU takes
  whichever item finished decoding first instead of the next one in claim order, so a long
  recording no longer stalls the cards behind it. Decoded audio is streamed straight into tmpfs
  (about 350 MB peak per decode instead of 2.5x the recording), mapped without a copy by the GPU
  process, and capped by a decoded-audio budget (8 GiB by default) that is enforced while a file
  grows, with a re-decode to disk if a recording outgrows its estimate or tmpfs fills; the
  compressed download stays in memory unless it exceeds 128 MiB. Models load while the first files
  download. The `_run` summary and a `KAGGLE_PROFILE` log line now report per-GPU occupancy, time
  starved waiting on the CPU side, VAD/feature setup, generate and post-processing time per item.
  `kaggle-canary.yml` gains a `shuffle` input (and `kaggle-dispatch --shuffle`) for a random-order
  profiling batch and prints the profile into the job summary. `kaggle-dispatch` diagnostics moved
  to stderr so its stdout is only the JSON result. `transcribe()` also accepts an already decoded
  array. Receipt `wall_s` now covers GPU-side work only (download and decode are no longer inside
  it). No recipe, artifact or pipeline-version change; decoded samples are bit-identical to
  `decode_audio`.
