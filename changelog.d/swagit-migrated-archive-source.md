### Fixed

- **San Antonio's 2013–2017 recordings download again.** Swagit redirects them to a storage
  object that does not exist, so about 170 failed and would have been marked removed. They now
  come from Granicus's archive host, which the media proxy Worker may also relay.
