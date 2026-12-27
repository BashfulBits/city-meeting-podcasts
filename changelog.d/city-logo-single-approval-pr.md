- **City logo approvals collect in one PR**: closing several `city-logo` review issues no
  longer opens separate PRs that conflict on `citypods/assets/logos/manifest.json`. The apply
  workflow adds each approval to the shared `feat/city-logo-approvals` branch, creates or
  updates its single open PR, and keeps logo entries already merged on `main`. The PR lists
  every pending or changed approval with its review link and chosen normal/duotone covers.
  Apply runs share one concurrency group, so they never push the branch at the same time.
