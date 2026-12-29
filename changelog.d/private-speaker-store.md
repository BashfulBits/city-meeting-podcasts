### Changed

- **Speaker data moves to the private bucket.** Voiceprints, voice profiles and the review
  ledger now go through `citypods/speaker_store.py`, never `state/` in the public bucket.
  Meetings are stored one per object, so a run loads only the meetings it works on. Requires the
  `B2_PRIVATE_*` repository secrets and one run of `migrate-speaker-store.yml`.
- **Diarize lane reads TPU engine artifacts.** It is now given the private bucket, so
  artifacts stored there are adopted.
