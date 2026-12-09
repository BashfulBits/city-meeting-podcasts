- **Concurrent record writes no longer erase each other.** Each source's record file is now
  fetched, merged and uploaded under a short per-source lock, including from the maintenance
  scripts, which now apply only the fields they changed. Transcripts and other results could
  previously be overwritten seconds after being saved.
