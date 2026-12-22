- **Slide-art repair path.** When the audio lane defers `art-unavailable` because a ready slides
  block's stored JPEG is missing, it records an `art_unavailable` marker keyed to the current
  slides block. The slides lane sees that request, prioritizes the episode, runs detection again
  and re-uploads the missing content-addressed JPEGs; the audio lane then retags the MP3 and clears
  the marker. A failed repair keeps the ready slides block and retries up to three times before it
  stops re-running detection.
- **Queued schedule fallback yield bug in the other Worker-triggered lanes.** The CodeRabbit issue
  fixed for `audio` also affected `chapter-agenda`, `chapter-locator`, `chapter-titles`, `judge`,
  `moments` and `tag`: a GitHub schedule run queued behind the Worker-dispatched run made that run
  yield early, after which the schedule guard saw a recent success and skipped the fallback too.
  All seven enriched producer lanes now ignore queued `schedule` runs in the yield check;
  `llm-deferred-sweep` and `decision-batch` have no graceful-yield check.
