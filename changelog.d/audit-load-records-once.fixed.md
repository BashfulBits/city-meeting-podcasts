- **The daily audit parses each record store once.** Feeds that share a source now reuse
  the parsed records; re-parsing them for every feed was most of the run time.
