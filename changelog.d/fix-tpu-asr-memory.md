- **TPU transcription no longer runs out of memory.** The decoder is compiled during warm-up and the
  memory that frees is returned; a worker about to exhaust its VM is stopped instead of freezing it.
