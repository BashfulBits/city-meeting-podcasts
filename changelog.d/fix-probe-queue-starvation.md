### Fixed
- **Prevent judging probe starvation.** Mix judging probes at the front of each judge's packet
  queue instead of appending them to the tail, where backpressure and run caps truncated them on
  backlogged judges (`gemini/gemini-decision-1` and `openrouter/nvidia/nemotron-3.5-super-vl:free`).
  Skip `shadow_anchors` (Karpo only accepts `tag`/`moment` questions and would crash
  `KarpoBackend.build` on `decision` probes), skip probe-only packets so probes never consume a
  live-work slot, and record `probes_submitted:<model>` after successful submits so actual delivery
  is visible separately from planning-time `probes_asked:<role>`.
