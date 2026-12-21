### Fixed

- **Remedy no longer refuses every finding from large sources (GH#3326).** The compact evidence
  budget rose from 12k to 40k tokens. Fort Worth's 52-feed catalog alone is ~13k tokens, so every
  unexpected-body finding there failed on its own as `single_finding_over_evidence_budget`, and
  the 12 one-label batches used up the whole pass. Findings now pack into shared batches. The
  remedy models admit ~218k input tokens.
- **Remedy passes run up to 24 classification batches by default (was 12).** The 30-minute
  classification deadline is still the time guard.
