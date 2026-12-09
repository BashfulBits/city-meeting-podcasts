- **Concurrent record writes no longer erase each other.** Each source's record file is now
  fetched, merged and uploaded under a short per-source lock, including from the maintenance
  scripts, which now apply only the fields they changed. Transcripts and other results could
  previously be overwritten seconds after being saved. A push that would change nothing is
  skipped without locking or uploading, which also stops piling up identical stored versions.
