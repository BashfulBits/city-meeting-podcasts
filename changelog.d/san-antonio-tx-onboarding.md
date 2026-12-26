- **San Antonio, TX feeds and PrimeGov companion.** Added 27 San Antonio SWAGIT feeds (City
  Council, Council committees, boards and commissions, and public-input/public-briefing
  families) with the PrimeGov `onemeeting` auxiliary source for agendas and minutes. English
  feeds exclude Spanish and ASL copies; alternate-language feeds are noted in the roadmap with
  San Antonio as a first candidate target.
- **Swagit legacy v3 archive parsing.** `SwagitProvider` now parses the legacy
  `v3.swagit.com` table layout (date after `<br/>` in the title cell) in addition to the current
  `nowrap` date-cell layout, and preserves `?year=` list URLs through `?page=` pagination.
- **OneMeeting Swagit video links.** PrimeGov `swagitId` values of the form `videos/<id>` are
  retained as `AgendaRecord.video_guid` so auxiliary agenda links join the matching Swagit
  episode by provider identity. `video_url` stays unset, so agenda-only rows do not create
  duplicate episodes.
