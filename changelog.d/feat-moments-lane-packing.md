# Moments fit-smallest packing, tokenizer-first learned limits, no-reopen trackers

- **Moments fit-smallest packing.** The moments lane now sizes each packet to the
  smallest fitting main-route tested limit (opt-in via
  `CITYPODS_MOMENTS_FIT_SMALLEST=1`); backup routes stay fallback-only and are never
  packing targets. Oversize moments packets above every main-route cap are held as
  `over_input_cap` instead of submitting a doomed job, with a hierarchical
  chapter-split helper ready for the follow-up path.
- **Tokenizer-first learned input limits.** Counted model tokens compare directly
  against route ceilings with the chars/4 ratio only as fallback, and oversize
  reports snapshot the live ceiling context (learned caps, route generations,
  counted-vs-estimated basis) alongside static caps so static-fit-no-live-fit is
  visible. Only no-fit-everywhere failures file trackers; a job accepted on any
  route is ordinary dispatch, not a failure.
- **No-reopen oversize trackers.** An open tracker suppresses duplicates, and new
  events after closure file a dated follow-up tracker instead of reopening.
- **Review findings (CodeRabbit CLI, 2026-12-11).** The oversize report now reuses
  the recovery context's admission-time tokenizer counts (messages plus the
  structured contract and tools) instead of recounting messages alone, so
  `fitting_routes`/`static_fit` describe the request the Worker actually refused.
  Moments recipe identity is input-derived, never catalog-derived: fit-smallest
  selection still drives dispatch, but a catalog cap decrease can no longer strand
  a completed result behind the oversize hold under a new hash. And the
  fit-smallest hold no longer defers packets the tokenizer-first backend would
  admit -- a counted fit on any main route (messages plus the extraction
  contract, mirroring the dispatch payload) reprieves the packet to normal
  admission; the Worker still refuses what truly does not fit.
