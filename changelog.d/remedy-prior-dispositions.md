- **Remedy proposal flow honors prior maintainer dispositions.** Add
  `config/remedy_dispositions.yml` and `citypods/remedy_dispositions.py` to record
  source-scoped decisions for unexpected provider labels. The classifier skips labels whose
  latest decision is `excluded`, `not_pursued` or `archive_only`; proposal validation rejects
  them; the evidence bundle and PR body show the prior decision and date. This is tooling
  only and does not change feed configuration or stored records.
