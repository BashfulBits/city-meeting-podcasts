- **Fix queued lane health categories.** The health report now labels a queued lane as interactive
  only when its lowest priority is strictly `0`; a missing priority in older cached stats is shown
  as batch instead of falling through to interactive.
