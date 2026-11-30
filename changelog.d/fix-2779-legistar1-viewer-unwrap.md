### Fixed

- Agenda/minutes extraction (#2779): a Google Docs viewer redirect from `<customer>.granicus.com`
  that wraps a PDF on the same customer's `<customer>.legistar1.com` file host is now unwrapped.
  Fort Worth agendas on `fortworthgov.legistar1.com` were stored as the empty viewer shell before.
  No other `legistar1.com` host, and not the city's own website, qualifies. Stage fetches also check
  the unwrapped URL against the city's host allowlist plus that one derived host. A throttled or
  empty viewer-shell response no longer stops the unwrap.
