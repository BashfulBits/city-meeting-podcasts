- **Kaggle kernel keeps decoded audio in RAM and uses the real recording length.** Precompute
  (VAD and mel features in the prefetch threads) is now the default for batched decoding;
  `kaggle-dispatch --no-precompute` turns it off. The first precompute canary cut GPU seconds per
  audio-hour by 14%. The decoded-audio budget rises from 8 to 16 GiB, capped at 90% of free tmpfs
  and half of available RAM, and the kernel tries to remount `/dev/shm` larger first (the profile
  records the outcome). Compressed downloads that outgrow the in-memory spool (now 256 MiB) roll
  over into tmpfs, not `/tmp` on the disk. When the manifest has no `duration_s` (dispatch lacks
  it for some episodes) the kernel reads the container's length to size its memory reservation,
  and after decoding it uses the decoded length for the per-item watchdog, the receipt's
  `audio_s` and the profile; before, such items got a 15-minute watchdog, `audio_s: 0` and a
  256 MiB guess that long recordings outgrew and spilled to disk. The profile now reports disk
  read/write MiB and CPU iowait during the run, so a disk in the critical path shows up. No
  recipe, artifact or pipeline-version change.
