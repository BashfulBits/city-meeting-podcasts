### Fixed
- **Locator replies with a long evidence label are kept.** `evidence_type` is a stored label nothing
  reads; one over 40 characters now is shortened instead of rejecting the whole reply (18 of 30
  invalid locator replies on 2026-12-27 and 28).
