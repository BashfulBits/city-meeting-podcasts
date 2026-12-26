- **Reviewed city-logo refresh.** New `scripts/refresh_city_logos.py` uses the benchmark's
  winning fallback chain (official-site crawl → site metadata → domain logo CDN), writes
  proposals for review, and re-runs the chain when an approved or override source URL starts
  serving a different image. Small found logos (<400 px) automatically search for a larger
  visually similar copy (same-site candidates, URL size variants, official-domain image
  search). Each proposal keeps one image option per method (with source URL, size, and aspect
  ratio); `approve --option <number|method>` picks the reviewed one. Approved images are saved
  under `citypods/assets/logos/` with their source URLs and hashes in `manifest.json`;
  operator overrides in `config/city_logos.yml` live in `citypods/assets/logos/overrides/`,
  take precedence before any legacy seal is changed, and are not overwritten by approvals.
  Existing committed seals are untouched.
- **Logo review sub-issues and cover previews.** Proposals now render normal and duotone
  cover previews per option. The normal banner uses detected logo colors; the duotone preview
  maps the logo to the city's brand colors (`City.colors`) instead of a muted palette derived
  from the logo. Light logos get a brand-color tile so they stay visible. The banner always
  shows the city name and removes the repeated city name from the feed title. `publish`
  uploads previews plus `proposal.json` to B2 and creates/updates a `city-logo` sub-issue
  linked to the matching add-city issue. `refresh --publish` requires at least one selected
  `--city`. The `City logo reviews` workflow publishes a dispatched city and, when a review
  issue closes, applies its checked boxes from the stored proposal and opens an approval PR.
  Approval records the `duotone` choice in the logo manifest for cover rendering. SVG renders
  reject external resource references, manifest icons resolve against the manifest URL, and
  color changes are not mistaken for re-encoding.
- **Monthly catalog logo check and review cleanup.** The `City logo reviews` workflow now runs
  monthly with `refresh --city all --publish`, and its manual dispatch accepts a comma-separated
  city list or `all`. Unchanged open proposals store a content `digest` in the issue marker and
  skip B2 uploads and issue edits; only new or changed proposals upload. Publishing closes older
  duplicate open review issues and removes their `needs:logo-review` label. Approval PRs now
  embed normal and duotone cover previews rendered from the approved logo, and the workflow
  removes `needs:logo-review` after opening the PR. Duotone palettes keep at least 2:1 contrast
  between shadow and highlight colors, checked across all catalog cities. The workflow dispatch
  also accepts an `issue_number` to retry apply on a closed review issue; if the retry still
  fails, it comments the error output and reopens the issue.
