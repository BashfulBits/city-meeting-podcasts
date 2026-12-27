### Fixed

- **Count aliased Gemini Flash names against one quota.** Google serves `gemini-3.5-flash` from
  3.6 and `gemini-3.7-flash` from 3.8, so each pair shares 20 requests a day per key. The Worker
  kept separate counters and allowed 40. The 3.6 and 3.8 routes now serve both names of their pair,
  and the separate 3.5 and 3.7 route entries are gone.
