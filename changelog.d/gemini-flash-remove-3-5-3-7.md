- **Retire Gemini 3.5 Flash and 3.7 Flash from the provider catalog and lanes.** Only 3.6 Flash,
  3.8 Flash, Helium and 4 Hydrogen remain active (20 requests/day per key each). Removed the
  `also_serves` pool entries on the 3.6/3.8 routes and the `model_routing` overflow map; removed
  3.5/3.7 from `interactive-classify`, `r6-moments`, city discovery, tokenizers and families.
  Declared aliases redirect old queued/deferred selections to 3.6/3.8 so they drain.
