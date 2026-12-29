- **State syncs skip the speaker turn-evidence file.** The 3.1 GB ledger is now downloaded only by
  the diarize and speaker-identity lanes and speaker review, so other jobs stop spending time, disk
  and egress on it. The orphan sweep never deletes it for being absent locally.
