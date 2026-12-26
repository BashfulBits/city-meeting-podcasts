### Fixed

- **Chat judges answer quote-choice questions again.** The judge request now sends one flat answer
  object, because Nemotron on NVIDIA never produced the fourth branch of the per-kind union and
  answered no `choose` item. One malformed answer no longer discards the rest of its packet.
