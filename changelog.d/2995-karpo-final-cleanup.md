### Fixed

- **Stuck chapter-agenda stop test made deterministic.** Its in-memory discards now take as long
  as real storage calls, so the worker can no longer run several ahead of the stop check.

### Removed

- **Unused decision-batch identities.** The `decision-producer` and `decision-builder` service
  accounts and the `DECISION_BATCH_PRODUCER_SA` variable; review/59 records the final state
  (#2995).

### Documentation

- **Karpo license and hosting record restored.** The pinned Karpo 9B/12B revisions are
  Apache-2.0, not a Community License; review/59 also regains the hosting and storage-class
  decisions that were committed after #3012 had merged and never reached main (#2995).
