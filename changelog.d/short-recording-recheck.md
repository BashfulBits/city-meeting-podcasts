### Fixed

- **Short hosted recordings can be rechecked (GH#851).** A Granicus copy holding 50-90% of the
  declared length is now size-verified, so the silence planner can compare it with the declared
  length (before, only copies under 50% were). The new **Flag short recordings** workflow asks the
  next Audio runs to re-read already-hosted episodes. Two confirmations add the "appears incomplete"
  notice; the episode stays published. No pipeline version bump: stored episodes change only when
  flagged, but any newly planned Granicus episode under 90% is now checked this way.
