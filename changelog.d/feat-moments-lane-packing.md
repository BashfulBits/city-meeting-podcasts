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
