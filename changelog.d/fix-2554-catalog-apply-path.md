### Fixed
- Provider catalog (#2554): the daily health check no longer erases a candidate's automatic-try
  counter (every model read "try 2 of 4" forever and never spent its budget); a 429 after a
  verified input admission is retried once, not seven times (~45 min/day of identical ~500k-token
  probes that starved other candidates); such a lower bound moves on to the output axis instead of
  re-searching input; Gemini usage totals that only add unitemised thought tokens no longer make a
  correct input admission "inconclusive".
