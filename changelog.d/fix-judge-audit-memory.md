- **Judge audit memory and duplicates.** The weekly audit now reads the archive one source at a
  time, and walks each source once instead of once per feed (about 28 times over). That ran the
  runner out of memory on 2026-12-28 and could offer one claim twice.
