### Fixed
- **Allow auxiliary document hosts.** Include `aux_provider` hosts (and exact configured
  `aux_source` hostnames for providers without a static allowlist such as `onemeeting` or
  `civicengage`) in `_document_allowed_hosts`, stopping allowlist rejections of auxiliary
  agenda/minutes documents (508 `pflugerville.legistar.com` and 46 `wacotexas.primegov.com`
  failures in Audio run 53249789873).
