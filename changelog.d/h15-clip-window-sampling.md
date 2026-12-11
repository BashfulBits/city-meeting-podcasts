- **H15 samples one clip window instead of the whole meeting.** Each sample's provider-align and
  ASR-challenger candidates are now generated from a single ffmpeg-cut `[clip_start, clip_end]`
  window (widened to whole provider sections) rather than aligning/transcribing the entire episode,
  and candidate word times are remapped onto the served timeline via `time_offset`. The evaluator
  only ever *scored* that window, so whole-episode work spent minutes of CPU per sample on audio no
  metric read and pushed most samples past the 600-second per-sample budget: a 10-sample dispatch
  produced one reviewable issue. `build_sample_manifest` also round-robins across `source_key`
  over a
  recent tail four times the batch width, so one busy feed can no longer fill a whole review batch
  with its own meetings. Review tooling only — no `ASR_PIPELINE_VERSION` or batching change.
