- **Aggregate feeds no longer reuse a canonical meeting's UID for a different recording (#3054).**
  Per-listing same-day sequencing could give an aggregate-only video the UID of a dedicated feed's
  meeting, so one record overwrote the other, the recording was never published, and its repeated
  re-encodes of the shared meeting's audio could be left unreferenced and reclaimed. The
  aggregate-only recording now gets its own UID.
- **Reclaim watchdog skips rewritten objects (#3054).** A deleted key that storage shows the
  pipeline has since written again no longer raises a data-loss alert. A failed existence check
  still alerts.
