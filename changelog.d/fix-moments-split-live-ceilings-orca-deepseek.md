- **Moments split uses live Worker ceilings; DeepSeek V4 Flash moves to V4.1.** The moments
  planner now sizes packets from live Worker route limits, admission basis, and output
  filtering. OrcaRouter's free DeepSeek route now serves `deepseek/deepseek-v4.1-flash-1214-free`
  with measured 1,048,576 input / 384,000 output context and a 95,000 hard input ceiling.
  `deepseek/deepseek-v4-flash` and the old OrcaRouter and BeatAPI route selectors alias to
  `deepseek/deepseek-v4.1-flash`, and new moments dispatch to V4.1 while historical recipe
  identity stays unchanged.
