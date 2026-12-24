- **Fresh records in site builds.** A build with a cached state snapshot now re-downloads files
  whose bucket object changed. It had trusted an index that record updates do not refresh, so
  feeds and pages kept showing old records.
