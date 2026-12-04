- **The terminal-suppression snapshot is routed to the CAS backend, so it actually works.** PR #2984
  wrote and read `work-suppression/<pipeline-version>/bucket-<n>.json` but never registered the
  prefix in `COORDINATION_PREFIXES`, so `RoutingStorage` sent it to B2 — which has no CAS surface.
  Every add and clear failed soft (`backend 'b2' is not cas_capable; get_bytes unavailable`), which
  made the feature inert in production: an operator requeue on 2026-12-04 reopened 529 leases and
  reported `clear_failed: 609` while nothing was ever suppressed. The prefix is now a coordination
  prefix, declared ephemeral/derivable with the rest (a lost bucket costs one refused probe per item
  it held, and that refusal re-suppresses it). Unit tests had handed the ledger a CAS fake directly,
  so a new test asserts the *production* router mapping for a real bucket key rather than trusting
  the constant.
