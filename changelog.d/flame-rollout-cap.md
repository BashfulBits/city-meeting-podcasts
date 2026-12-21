- **Chaptered-MP3 rollout cap raised to 50 per audio shard.** After measured 4-hourly audio
  runs showed the per-shard cap, not the stop window, limited the FLAME 64 kbps re-encode
  backlog, `embedded_chapters_per_run` moves from 25 to 50 uploads per shard (up to 200 per
  run). The decision, timing data, and the later 100-per-shard check are in review/62 §15.1.
