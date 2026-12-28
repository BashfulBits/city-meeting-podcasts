- **The dispatch Worker's periodic work is periodic again.** It kept timers in memory, which the
  Durable Object loses within seconds of going idle, so hourly and five-minute passes ran on every
  claim. Timers, cursors and the stats breakdown are now stored.
