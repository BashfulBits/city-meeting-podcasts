- **Review/64 PR 3: resource-link verification gate (GH#2250).** New `citypods/resource_verify.py`:
  `verify()` over an injected single-hop fetcher re-validates every redirect hop (https, public
  IPs, host allowlist), requires a final 200 with an HTML or PDF content type, rejects soft-404s
  that lack the cited section number, and treats network errors as deferred, not failed. Includes
  the ok/recheck/dead lifecycle and the 30-day re-verify rule. Offline tests only; unused.
