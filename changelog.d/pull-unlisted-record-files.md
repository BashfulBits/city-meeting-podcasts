- **A new city's records are restored.** State restores now include record files the bucket holds
  but the manifest does not list. Only whole-file pushes update the manifest, so San Antonio's
  records were invisible to the audit and to audio cleanup, and no feed-health issue could close.
  No stored data change. The audit now names any source whose records it could not restore.
