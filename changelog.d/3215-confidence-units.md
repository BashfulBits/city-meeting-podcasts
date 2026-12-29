- **Low-confidence audio is scored in clips, not fixed minutes (GH#3215).** Words are now cut into
  units at pauses and where confidence changes level, for both the flag and the weekly review. The
  review offers a third "don't care" box and up to 20 clips. Earlier per-minute labels are no longer
  fitted, and the audit re-scores stored transcripts at its normal pace (sidecar reads only).
- **`/apply` on the low-confidence audio review accepts a trailing line break (GH#3215).**
  Such a comment was skipped without a reply.
