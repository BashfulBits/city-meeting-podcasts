- **Provider membership scraping and ClerkBase plugin.** Providers can now return normalized
  current and historical board/commission rosters: Legistar Web API (`bodies` + `officerecords`),
  PrimeGov committee API, Granicus Boards & Commissions HTML, IQM2 board portals, Ballotpedia
  city council tables, and a membership-only ClerkBase/OnBoardGOV plugin.
- **Multi-source membership merge.** City entities can declare `membership_sources` to combine
  providers. Legistar City Council rosters now merge with Granicus board rosters for Austin and
  Denton. Ballotpedia supplements Dallas, Arlington and Fort Worth, whose Granicus/ClerkBase
  portals do not list City Council. Legacy `membership_provider` / `membership_source` remain
  supported and mirror the first source.
- **Canonical membership ledger and query API.** Provider scrapes and parsed agenda/minutes
  rosters write dated term and attendance claims to `<state_dir>/membership/<city>.json`
  through `citypods.membership`. `query_members` answers who sat on a body on a given date and
  merges names, titles and sources across providers and documents.
- **Concurrent-safe membership ledger and state sync.** Ledger writes take a per-city file lock
  and replace the file atomically. Durable state sync includes `membership/` in shard restores,
  and runs union remote and local claims under a per-city write lock before upload so concurrent
  producers do not lose claims.
- **Document roster parsing across city formats.** Agenda/minutes roster ingestion now reads
  Waco's `Name – Office` and Austin's title-first agenda cover rosters, IQM2 `Attendee Name ...
  Status` minutes tables (keeping the table status over later vote lines), Pflugerville's
  `not in attendance` and late-join prose, Travis County's vertical name/office/precinct agenda
  rosters and `Commissioner Precinct N Name` attendance lines, Denton's `ARRIVED LATE` members,
  and wrapped staff-title lines.
- **Ballotpedia last-resort fallback.** City entities with no configured membership source
  automatically check the derived Ballotpedia city page for a City Council roster. San Antonio
  also configures its Ballotpedia page explicitly.
