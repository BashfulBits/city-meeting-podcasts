- **Judge audit memory and duplicates.** The weekly audit reads each stored record once, a source
  at a time. It had read every record once per feed (about 28 times over), which ran the runner out
  of memory on 2026-12-28 and could offer one claim twice.
