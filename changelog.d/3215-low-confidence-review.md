- **Weekly review calibrates the unintelligible-audio threshold (GH#3215).** One rolling issue a
  week (`asr-low-confidence-review.yml`) offers up to 12 flagged and near-miss stretches with a
  listen link, "should hide" / "should keep" boxes and an editable "Hide only" range. `/apply`
  (or the next weekly run) records the ticks as per-minute labels, and a PR changing
  `max_mean_p` in the new `config/asr_low_confidence.yml` opens only once at least 40 labels give
  a confident, better threshold. Details in review/67 §5.14.
