- **Fort Worth public training routing; bundled recordings deferred (#3325).** Route the 2021
  public redistricting software training to the Public Info Meetings feed. The remedy flow now
  defers any label that names several separate bodies (`bundled_label_feeds`) instead of
  proposing it as a joint meeting, and the 2024-05-21 five-body recording is recorded `excluded`
  because it is five back-to-back meetings that cannot yet be split. Config and remedy
  validation only; no pipeline version change, and stored records or audio are unaffected.
