- **Every retried audio failure is reported.** `deferred-audio` counts all of them, not a fixed
  list of codes, and names the codes. `timeline-cache`, `corrupt-segment` and other failures were
  previously unreported.
