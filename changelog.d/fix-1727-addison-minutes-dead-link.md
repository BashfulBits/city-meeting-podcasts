### Fixed

- **Permanent 404 minutes links no longer sit in `minutes-text-backoff` forever (#1727, #2804).**
  `MinutesTextStage` now records `minutes_text_dead_url` (in the existing `minutes_text` record
  block, additive) when a minutes URL answers HTTP 404/410 on its third consecutive 404/410 answer. While
  an episode still points at that URL the stage skips it and counts `minutes-link-dead` as a
  quality state instead of a deferral; a changed URL retries at once. No stage version bump, so
  nothing is re-fetched; UIDs, audio and existing records are untouched. This clears the
  ~971 Addison episodes whose derived `agenda_publish.cfm` minutes links 404.
