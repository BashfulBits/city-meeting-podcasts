### Fixed

- Agenda/minutes extraction (#2779): a Google Docs viewer redirect from `<customer>.granicus.com`
  that wraps a PDF on the same customer's `<customer>.legistar1.com` file host is now unwrapped.
  Fort Worth agendas on `fortworthgov.legistar1.com` were stored as the empty viewer shell before.
  No other `legistar1.com` host, and not the city's own website, qualifies. Stage fetches also check
  the unwrapped URL against the city's host allowlist plus that one derived host. A throttled or
  empty viewer-shell response no longer stops the unwrap.
- Minutes roster (#2779): `MINUTES_ROSTER_PARSER_VERSION` moves to 7. Backfill: already-stored
  minutes are re-parsed gradually from their stored `minutes-text` artifact (one object read each,
  no provider fetch or OCR). Episodes whose stored text is a viewer shell or empty, such as Fort
  Worth `MinutesViewer.php` links wrapping `fortworthgov.legistar1.com`, re-fetch the real document
  once.
