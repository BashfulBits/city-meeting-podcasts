- `deferred-audio` now counts every retried audio failure, not a fixed list of codes, and names the
  codes. `timeline-cache`, `corrupt-segment` and other failures were previously unreported.
